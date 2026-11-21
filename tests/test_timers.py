import datetime as dt
import os
import threading
import time
import unittest

from helpers import Clock, FakeStove, at, box_unreachable, make_config, temp_db

from stovemaster import timespec
from stovemaster.scheduler import (TICK_SECONDS, TIMER_ID_KEY, TIMERS_KEY, Scheduler, chain_end,
                                   relight_after, settings_text, validate_entry)


def slot(db, name, days, start, end, power=3, fan=7, setpoint=21.0, enabled=True):
    entry = validate_entry({"name": name, "days": days, "start": start, "end": end, "power": power,
                            "fan": fan, "setpoint": setpoint, "enabled": enabled})
    return db.schedule_save(entry, by="test")


def minutes(when, n, seconds=0):
    return when + dt.timedelta(minutes=n, seconds=seconds)


class HookStove(FakeStove):
    """A FakeStove that runs a function once, in the middle of the next status read."""

    def __init__(self, status=0):
        super().__init__(status)
        self.on_read = None

    def read_status(self):
        hook, self.on_read = self.on_read, None
        if hook:
            hook()
        return super().read_status()


class LostAnswerStove(HookStove):
    """A box whose answer to a command can get lost: the command reaches the stove, then the call times
    out (lose: the command names). on_command runs once, just before the next command (a change made
    while the command is in flight)."""

    def __init__(self, status=0):
        super().__init__(status)
        self.lose = set()
        self.on_command = None

    def command(self, name, value=None, refresh=True):
        hook, self.on_command = self.on_command, None
        if hook:
            hook()
        out = super().command(name, value, refresh)
        if name in self.lose:
            self.lose.discard(name)
            raise box_unreachable()
        return out


class SlowStove(FakeStove):
    """A FakeStove whose status read blocks until the test releases it (a box that is slow to answer)."""

    def __init__(self, status=0):
        super().__init__(status)
        self.entered = threading.Event()
        self.release = threading.Event()

    def read_status(self):
        self.entered.set()
        self.release.wait(10)
        return super().read_status()


class TimerBase(unittest.TestCase):
    def setUp(self):
        self.db = temp_db()
        self.stove = HookStove(status=0)
        self.notes = []
        self.clock = Clock(at(0, "05:00"))
        self.cfg = make_config(scheduler_off_grace_minutes="120", scheduler_start_wait_minutes="30")
        self.sched = self.new_scheduler()

    def new_scheduler(self, cfg=None):
        return Scheduler(self.db, self.stove, cfg or self.cfg, notify=lambda s, b: self.notes.append(s),
                         clock=self.clock)

    def tick(self, when):
        self.clock.now = when
        self.sched.tick(when)

    def cmds(self):
        out, self.stove.commands = self.stove.commands, []
        return out

    def timer(self, action, when, settings=None, now=None, by="Ana", via="remote"):
        """Set a timer for `when` (naive local time) as Ana from the website; returns the record."""
        if now is not None:
            self.clock.now = now
        rec, _, _ = self.sched.set_timer(action, when.timestamp(), settings, by=by, via=via, now=self.clock.now)
        return rec

    def timer_events(self):
        """(action, detail, ok) of the timer engine's Activity entries, oldest first."""
        return [(e["action"], e["detail"], e["ok"]) for e in reversed(self.db.events(200)) if e["actor"] == "timer"]

    def details(self):
        return [e["detail"] for e in self.db.events(200)]

    def public(self, now=None):
        return self.sched.info(now or self.clock.now)["timers"]


class TimerFiring(TimerBase):
    def test_off_in_two_hours_fires_once_and_survives_a_restart(self):
        self.stove.state["STATUS"] = 6
        rec = self.timer("off", at(0, "21:00") + dt.timedelta(hours=2), now=at(0, "21:00"))
        self.tick(at(0, "21:30"))
        self.assertEqual(self.cmds(), [])
        self.sched = self.new_scheduler()                   # the hub restarts
        self.assertEqual([t["id"] for t in self.sched.timers], [rec["id"]])
        self.tick(minutes(at(0, "22:59"), 0, 59))
        self.assertEqual(self.cmds(), [])
        self.tick(at(0, "23:00"))
        self.assertEqual(self.cmds(), [("off", None)])
        e = self.db.events(1)[0]
        self.assertEqual((e["actor"], e["via"], e["action"], e["detail"], e["ok"]),
                         ("timer", "scheduler", "timer off", "Off timer of Mon 23:00 (set by Ana online): switched off", 1))
        self.assertEqual(self.sched.timers, [])
        self.assertEqual(self.db.get_setting(TIMERS_KEY), [])
        self.tick(at(0, "23:01"))
        self.tick(at(0, "23:30"))
        self.assertEqual(self.cmds(), [])

    def test_on_at_with_temperature_waits_for_cooling_and_confirms(self):
        self.stove.state["STATUS"] = 10                     # fire stop: still cooling down
        self.timer("on", at(1, "06:30"), {"setpoint": 22}, now=at(0, "21:00"), by="API (192.168.1.30)", via="api")
        label = "On timer of Tue 06:30 (set by API (192.168.1.30))"
        self.tick(at(1, "06:30"))
        self.tick(minutes(at(1, "06:30"), 0, 30))           # the retry is not due yet
        self.tick(at(1, "06:31"))
        self.assertEqual(self.cmds(), [])
        self.assertEqual(self.timer_events(), [("timer", f"{label}: waiting for the stove (Fire stop) - will retry", 1)])
        self.assertEqual(self.public()[0]["phase"], "running")
        self.stove.state["STATUS"] = 0
        self.tick(at(1, "06:32"))
        self.assertEqual(self.cmds(), [("on", None), ("setpoint", 22.0)])
        self.assertNotIn("timer on", [a for a, _, _ in self.timer_events()])   # only once it really burns
        self.tick(at(1, "06:33"))
        self.assertEqual(self.cmds(), [])
        self.assertEqual(self.timer_events()[-1], ("timer on", f"{label}: switched on, 22 °C", 1))
        self.assertEqual(self.sched.timers, [])

    def test_on_only_sends_the_settings_that_differ(self):
        self.stove.state.update(STATUS=6, SETP=22.0, PWR=3, F2L=7)
        self.timer("on", at(0, "06:00"), {"setpoint": 22, "power": 4}, now=at(0, "05:00"))
        self.tick(at(0, "06:00"))
        self.assertEqual(self.cmds(), [("power", 4)])
        self.assertEqual(self.timer_events()[-1],
                         ("timer", "On timer of Mon 06:00 (set by Ana online): stove already running, power 4, 22 °C", 1))

    def test_on_gives_up_after_start_wait(self):
        self.stove.fail = box_unreachable()
        self.timer("on", at(0, "06:00"), now=at(0, "05:00"))
        for minute in range(0, 40):
            self.tick(minutes(at(0, "06:00"), minute, 5))
        self.assertEqual(self.notes, ["Stove timer: the stove could not be switched on"])
        self.assertEqual(self.sched.timers, [])
        self.assertEqual(self.timer_events()[-1],
                         ("timer", "On timer of Mon 06:00 (set by Ana online): gave up switching the stove on after "
                                   "30 min (cannot read the stove status (fake-box: 'GET ALLS' failed: timed out))", 0))
        retries = [d for _, d, _ in self.timer_events() if d.endswith("- will retry")]
        self.assertEqual(len(retries), 1)                   # each distinct problem is logged once

    def test_ignored_on_is_resent_three_times_then_reported(self):
        self.stove.on_turns = 0                             # ON is accepted but nothing happens
        self.timer("on", at(0, "06:00"), now=at(0, "05:00"))
        for minute in range(6):
            self.tick(minutes(at(0, "06:00"), minute, 1))
        self.assertEqual([c for c in self.cmds() if c[0] == "on"], [("on", None)] * 3)
        self.assertEqual(self.notes, ["Stove timer: the stove did not start"])
        self.assertEqual(self.timer_events()[-1],
                         ("timer", "On timer of Mon 06:00 (set by Ana online): the stove did not start after 3 ON "
                                   "commands (it still reports OFF)", 0))
        self.assertEqual(self.sched.timers, [])

    def test_alarm_waits_five_minutes(self):
        self.stove.state["STATUS"] = 253
        self.timer("on", at(0, "06:00"), now=at(0, "05:00"))
        self.tick(at(0, "06:00"))
        self.assertEqual(self.sched.timers[0]["next_try"], minutes(at(0, "06:00"), 5).timestamp())
        self.assertIn("ALARM", self.public()[0]["error"])
        self.stove.state["STATUS"] = 0
        self.tick(at(0, "06:04"))
        self.assertEqual(self.cmds(), [])
        self.tick(at(0, "06:05"))
        self.assertEqual(self.cmds(), [("on", None)])

    def test_stove_switched_off_on_its_panel_after_the_timer_lit_it(self):
        self.timer("on", at(0, "06:00"), now=at(0, "05:00"))
        self.tick(at(0, "06:00"))
        self.assertEqual(self.cmds(), [("on", None)])
        self.stove.state["STATUS"] = 10                     # someone pressed off on the stove
        self.tick(at(0, "06:01"))
        self.assertEqual(self.timer_events()[-1],
                         ("timer", "On timer of Mon 06:00 (set by Ana online): the stove was switched off again after "
                                   "the timer lit it - leaving it off", 1))
        self.assertEqual(self.sched.timers, [])
        self.stove.state["STATUS"] = 0
        self.tick(at(0, "06:30"))
        self.assertEqual(self.cmds(), [])

    def test_off_again_long_after_the_on_is_left_off(self):
        self.stove.on_turns = 0
        self.timer("on", at(0, "06:00"), now=at(0, "05:00"))
        self.tick(at(0, "06:00"))
        self.stove.fail = box_unreachable()
        for minute in range(1, 11):
            self.tick(at(0, f"06:{minute:02d}"))
        self.stove.fail = None
        self.tick(at(0, "06:11"))                           # 11 min after the ON and still off
        self.assertEqual([c[0] for c in self.cmds()], ["on"])
        self.assertEqual(self.timer_events()[-1][1], "On timer of Mon 06:00 (set by Ana online): the stove is off "
                                                     "again after the timer switched it on - leaving it off")
        self.assertEqual(self.sched.timers, [])

    def test_off_retries_when_the_box_does_not_answer_then_notifies(self):
        self.stove.state["STATUS"] = 6
        self.stove.fail = box_unreachable()
        self.timer("off", at(0, "22:00"), now=at(0, "21:00"))
        self.tick(at(0, "22:00"))
        t = self.sched.timers[0]
        self.assertEqual((t["phase"], t["attempts"], t["next_try"]), ("running", 1, at(0, "22:01").timestamp()))
        self.tick(minutes(at(0, "22:00"), 0, 30))           # not due yet
        self.assertEqual(self.sched.timers[0]["attempts"], 1)
        for minute in range(1, 121):                        # max(off_grace 120 min, 30 min)
            self.tick(minutes(at(0, "22:00"), minute))
        self.assertEqual(self.notes, [])
        self.assertEqual(self.sched.timers[0]["attempts"], 121)
        self.tick(minutes(at(0, "22:00"), 121))
        self.assertEqual(self.notes, ["Stove timer: could not switch the stove off"])
        self.assertEqual(self.sched.timers, [])
        events = self.timer_events()
        self.assertEqual(len([d for _, d, _ in events if d.endswith("- will retry")]), 1)
        self.assertEqual(events[-1], ("timer", "Off timer of Mon 22:00 (set by Ana online): the stove could not be "
                                               "switched off (cannot read the stove status (fake-box: 'GET ALLS' "
                                               "failed: timed out))", 0))

    def test_off_retry_window_is_at_least_30_minutes(self):
        self.sched = self.new_scheduler(make_config(scheduler_off_grace_minutes="0"))
        self.stove.state["STATUS"] = 6
        self.stove.fail_once = {"off"}
        self.timer("off", at(0, "22:00"), now=at(0, "21:00"))
        self.tick(at(0, "22:00"))                           # OFF times out
        self.assertEqual(self.cmds(), [])
        self.tick(at(0, "22:01"))
        self.assertEqual(self.cmds(), [("off", None)])
        self.assertEqual(self.notes, [])

    def test_off_in_alarm_is_not_sent(self):
        self.stove.state["STATUS"] = 253
        self.timer("off", at(0, "22:00"), now=at(0, "21:00"))
        self.tick(at(0, "22:00"))
        self.assertEqual(self.cmds(), [])
        self.assertEqual(self.timer_events(), [("timer", "Off timer of Mon 22:00 (set by Ana online): stove reports "
                                                         "ALARM: no pellets, not switching off", 0)])
        self.assertEqual(self.sched.timers, [])

    def test_already_off_is_done(self):
        for status in (0, 12):
            self.stove.state["STATUS"] = status
            self.timer("off", at(0, "22:00"), now=at(0, "21:00"))
            self.tick(at(0, "22:00"))
            self.assertEqual(self.cmds(), [])
            self.assertEqual(self.timer_events()[-1],
                             ("timer", "Off timer of Mon 22:00 (set by Ana online): stove already off", 1))
            self.assertEqual(self.sched.timers, [])
        self.assertNotIn("timer off", [a for a, _, _ in self.timer_events()])

    def test_a_timer_that_is_trying_carries_on_after_a_restart(self):
        self.stove.state["STATUS"] = 12
        self.timer("on", at(0, "06:00"), {"power": 4}, now=at(0, "05:00"))
        self.tick(at(0, "06:00"))
        self.sched = self.new_scheduler()
        t = self.sched.timers[0]
        self.assertEqual((t["phase"], t["since"]), ("running", at(0, "06:00").timestamp()))
        self.stove.state["STATUS"] = 0
        self.tick(at(0, "06:20"))                           # its time had come before the restart: not missed
        self.assertEqual(self.cmds(), [("on", None), ("power", 4)])

    def test_a_timer_still_trying_when_the_hub_went_down_does_not_act_hours_later(self):
        self.stove.state["STATUS"] = 10                     # fire stop: the on timer waits
        self.timer("on", at(0, "06:00"), now=at(0, "05:00"))
        self.tick(at(0, "06:00"))
        self.sched = self.new_scheduler()                   # the hub was down from 06:05 to 12:00
        self.stove.state["STATUS"] = 0
        self.tick(at(0, "12:00"))
        self.assertEqual(self.cmds(), [])
        self.assertEqual(self.sched.timers, [])
        self.assertEqual(self.notes, ["Stove timer: the stove could not be switched on"])
        self.assertEqual(self.timer_events()[-1], ("timer", "On timer of Mon 06:00 (set by Ana online): gave up switching "
                                                            "the stove on after 30 min (waiting for the stove (Fire stop))", 0))
        self.stove.state["STATUS"] = 6
        self.stove.fail = box_unreachable()                 # the off timer retries a box that does not answer
        self.timer("off", at(0, "23:00"), now=at(0, "22:00"))
        self.tick(at(0, "23:00"))
        self.stove.fail = None
        self.sched = self.new_scheduler()                   # back the next morning, lit by hand meanwhile
        self.tick(at(1, "10:00"))
        self.assertEqual(self.cmds(), [])
        self.assertEqual(self.sched.timers, [])
        self.assertEqual(self.notes[-1], "Stove timer: could not switch the stove off")
        self.assertEqual(self.timer_events()[-1][1], "Off timer of Mon 23:00 (set by Ana online): the stove could not be "
                                                     "switched off (cannot read the stove status (fake-box: 'GET ALLS' "
                                                     "failed: timed out))")

    def test_after_an_outage_an_on_timer_does_not_change_the_settings_of_a_burning_stove(self):
        # waiting for the stove when the hub went down; lit by hand at 19 °C, power 2 meanwhile
        self.stove.state["STATUS"] = 10
        self.timer("on", at(0, "06:00"), {"setpoint": 22, "power": 5}, now=at(0, "05:00"))
        self.tick(at(0, "06:00"))
        self.sched = self.new_scheduler()                   # the hub was down from 06:00 to 12:00
        self.stove.state.update(STATUS=6, SETP=19.0, PWR=2)
        self.tick(at(0, "12:00"))
        self.assertEqual(self.cmds(), [])
        self.assertEqual(self.sched.timers, [])
        self.assertEqual(self.timer_events()[-1], ("timer", "On timer of Mon 06:00 (set by Ana online): stove already "
                                                            "running - too late to change its settings", 1))
        # it sent ON, and the hub went down before the check; turned down by hand meanwhile
        self.stove.state.update(STATUS=0, SETP=20.0, PWR=3)
        self.timer("on", at(1, "06:00"), {"setpoint": 22, "power": 5}, now=at(1, "05:00"))
        self.tick(at(1, "06:00"))
        self.assertEqual(self.cmds(), [("on", None), ("setpoint", 22.0), ("power", 5)])
        self.sched = self.new_scheduler()                   # down from 06:00:30 to 12:00
        self.stove.state.update(SETP=19.0, PWR=2)
        self.tick(at(1, "12:00"))
        self.assertEqual(self.cmds(), [])
        self.assertEqual(self.sched.timers, [])
        self.assertEqual(self.timer_events()[-1], ("timer", "On timer of Tue 06:00 (set by Ana online): the stove is "
                                                            "running - too late to change its settings", 1))   # no push
        self.assertEqual(self.notes, [])
        # within its time the settings still go out (the check a minute after the ON)
        self.stove.state.update(STATUS=0, SETP=20.0, PWR=3)
        self.stove.on_turns = 0
        self.timer("on", at(2, "06:00"), {"setpoint": 22}, now=at(2, "05:00"))
        self.tick(at(2, "06:00"))
        self.stove.state.update(STATUS=6, SETP=20.0)          # lit, and the box lost the setpoint
        self.cmds()
        self.tick(at(2, "06:01"))
        self.assertEqual(self.cmds(), [("setpoint", 22.0)])

    def test_runs_while_the_schedule_is_paused(self):
        slot(self.db, "s", ["Mon"], "06:00", "23:00")
        self.sched.set_enabled(False)
        self.stove.state["STATUS"] = 6
        self.timer("off", at(0, "22:00"), now=at(0, "21:00"))
        self.tick(at(0, "22:00"))
        self.assertEqual(self.cmds(), [("off", None)])
        self.stove.state["STATUS"] = 0
        self.timer("on", at(0, "22:30"), now=at(0, "22:01"))
        self.tick(at(0, "22:30"))
        self.assertEqual(self.cmds(), [("on", None)])

    def test_next_wait(self):
        self.clock.now = at(0, "21:00")
        self.assertEqual(self.sched._next_wait(), TICK_SECONDS)
        self.timer("off", at(0, "21:01"))
        self.assertEqual(self.sched._next_wait(), TICK_SECONDS)            # capped
        self.clock.now = minutes(at(0, "21:00"), 0, 50)
        self.assertAlmostEqual(self.sched._next_wait(), 10.5)
        self.clock.now = at(0, "21:01")
        self.assertAlmostEqual(self.sched._next_wait(), 0.5)               # about 0.5 s past the due time
        self.clock.now = at(0, "21:01").replace(microsecond=300000)
        self.assertAlmostEqual(self.sched._next_wait(), 0.5)
        self.clock.now = minutes(at(0, "21:02"), 0, 1)
        self.assertEqual(self.sched._next_wait(), TICK_SECONDS)            # long past: not a busy loop
        self.stove.fail = box_unreachable()
        self.tick(at(0, "21:01"))                                          # retry at 21:02
        self.clock.now = minutes(at(0, "21:01"), 0, 45)
        self.assertAlmostEqual(self.sched._next_wait(), 15.5)

    def test_on_change_is_called_when_a_tick_changed_the_timers(self):
        calls = []
        self.sched.on_change = lambda: calls.append([t["id"] for t in self.sched.timers])
        self.stove.state["STATUS"] = 6
        self.tick(at(0, "21:00"))
        self.timer("off", at(0, "22:00"), now=at(0, "21:00"))
        self.tick(at(0, "21:30"))
        self.assertEqual(calls, [])                          # set_timer itself does not call it
        self.tick(at(0, "22:00"))
        self.assertEqual(calls, [[]])
        self.stove.state["STATUS"] = 0
        self.timer("on", at(0, "22:30"), now=at(0, "22:01"))

        def boom():
            raise RuntimeError("hub went away")
        self.sched.on_change = boom
        self.tick(at(0, "22:30"))                            # a failing hook does not break the tick
        self.assertEqual(self.cmds()[-1], ("on", None))
        self.assertEqual(self.sched.timers[0]["on_sent"], True)


class MissedTimers(TimerBase):
    def test_missed_while_the_hub_was_down(self):
        self.timer("on", at(0, "06:00"), now=at(0, "05:00"))
        self.sched = self.new_scheduler()                   # the hub was down at 06:00
        self.tick(at(0, "06:31"))
        self.assertEqual(self.cmds(), [])
        self.assertEqual(self.notes, ["Stove timer: missed"])
        self.assertEqual(self.sched.timers, [])
        self.assertEqual(self.timer_events(), [("timer", "On timer of Mon 06:00 (set by Ana online): missed, the hub was "
                                                         "not running then (31 min late) - stove left as it is", 0)])
        self.timer("on", at(0, "07:00"), now=at(0, "06:40"))
        self.tick(at(0, "07:30"))                           # 30 min late: still lit
        self.assertEqual(self.cmds(), [("on", None)])
        self.stove.state["STATUS"] = 6
        self.timer("off", at(0, "20:00"), now=at(0, "19:00"))
        self.tick(at(0, "21:30"))                           # 90 min late, off_grace is 120
        self.assertEqual(self.cmds(), [("off", None)])
        self.stove.state["STATUS"] = 6
        self.timer("off", at(0, "22:00"), now=at(0, "21:45"))
        self.tick(at(1, "00:30"))                           # 2.5 h late
        self.assertEqual(self.cmds(), [])
        self.assertEqual(self.notes, ["Stove timer: missed", "Stove timer: missed"])

    def test_missed_has_a_five_minute_floor(self):
        self.sched = self.new_scheduler(make_config(scheduler_off_grace_minutes="0",
                                                    scheduler_start_wait_minutes="1"))
        self.stove.state["STATUS"] = 6
        self.timer("off", at(0, "22:00"), now=at(0, "21:00"))
        self.tick(minutes(at(0, "22:00"), 0, 30))
        self.assertEqual(self.cmds(), [("off", None)])
        self.stove.state["STATUS"] = 0
        self.timer("on", at(0, "23:00"), now=at(0, "22:30"))
        self.tick(at(0, "23:04"))
        self.assertEqual(self.cmds(), [("on", None)])
        self.timer("off", at(0, "23:30"), now=at(0, "23:05"))
        self.tick(at(0, "23:36"))
        self.assertEqual(self.cmds(), [])
        self.assertEqual(self.notes, ["Stove timer: missed"])

    def test_nothing_fires_before_the_clock_is_set(self):
        asked = threading.Event()

        def not_synced():
            asked.set()
            return False
        self.stove.state["STATUS"] = 6
        self.timer("off", at(0, "06:00"), now=at(0, "05:00"))
        self.clock.now = at(0, "06:01")
        self.sched = Scheduler(self.db, self.stove, make_config(scheduler_wait_for_time_sync="yes"),
                               clock=self.clock, clock_synced=not_synced)
        self.assertFalse(self.sched.clock_ok)
        self.sched.start()
        try:
            self.assertTrue(asked.wait(5))                  # the thread waits for NTP before its first tick
            self.assertEqual(self.sched.timers[0]["phase"], "waiting")
            self.assertEqual(self.stove.commands, [])
        finally:
            self.sched.stop()
            self.sched._thread.join(5)
        self.assertEqual(self.stove.commands, [])


class TimersAndSlots(TimerBase):
    def test_off_timer_at_a_slot_start_keeps_the_slot_dark(self):
        slot(self.db, "s", ["Mon"], "06:00", "08:00")
        self.timer("off", at(0, "06:00"), now=at(0, "05:00"))
        self.tick(at(0, "06:00"))
        self.assertEqual(self.cmds(), [])
        self.assertEqual(self.sched.state["phase"], "overridden")
        self.assertEqual(self.timer_events(), [
            ("timer", "Off timer of Mon 06:00 (set by Ana online): slot 's' will not start the stove", 1),
            ("timer", "Off timer of Mon 06:00 (set by Ana online): stove already off", 1)])
        for when in ("06:01", "06:02", "07:30", "08:00", "08:01"):
            self.tick(at(0, when))
        self.assertEqual(self.cmds(), [])
        self.assertIn("Slot 's' ended: stove already off", self.details())

    def test_off_timer_while_the_slot_verifies_its_on(self):
        self.stove.on_turns = 0                             # the stove does not react to the ON (yet)
        slot(self.db, "s", ["Mon"], "18:00", "22:00")
        self.timer("off", at(0, "18:05"), now=at(0, "17:00"))
        self.tick(at(0, "18:00"))
        self.assertEqual(self.cmds()[0], ("on", None))
        self.stove.fail = box_unreachable()                 # the box does not answer for a few minutes
        for minute in range(1, 5):
            self.tick(minutes(at(0, "18:00"), minute))
        self.stove.fail = None
        self.tick(at(0, "18:05"))                           # the slot would re-send ON now
        self.assertEqual(self.sched.state["phase"], "overridden")
        for minute in range(6, 12):
            self.tick(minutes(at(0, "18:00"), minute))
        self.assertEqual(self.cmds(), [])

    def test_off_timer_inside_a_slot(self):
        slot(self.db, "s", ["Mon"], "06:00", "08:00")
        self.tick(at(0, "06:00"))
        self.tick(at(0, "06:01"))                           # lit and confirmed
        self.cmds()
        self.timer("off", at(0, "07:00"), now=at(0, "06:30"))
        self.tick(at(0, "07:00"))
        self.assertEqual(self.cmds(), [("off", None)])
        self.stove.state["STATUS"] = 0                      # cooled down
        for minute in range(1, 60, 7):
            self.tick(minutes(at(0, "07:00"), minute))
        self.tick(at(0, "08:00"))
        self.assertEqual(self.cmds(), [])                   # no relight in that occurrence
        self.assertIn("Slot 's' ended: stove already off", self.details())

    def test_off_timer_at_the_slot_end_minute_switches_off_itself(self):
        slot(self.db, "s", ["Mon"], "06:00", "08:00")
        self.tick(at(0, "06:00"))
        self.tick(at(0, "06:01"))                           # lit and confirmed
        self.cmds()
        self.timer("off", at(0, "08:00"), now=at(0, "07:00"))
        self.assertEqual(self.public()[0]["note"], "")      # not "the schedule already switches it off"
        self.tick(at(0, "08:00"))
        self.assertEqual(self.cmds(), [("off", None)])      # one OFF, from the timer
        self.assertIsNone(self.sched.state["off"])
        self.assertEqual(self.timer_events()[-1], ("timer off", "Off timer of Mon 08:00 (set by Ana online): switched off", 1))

    def test_a_back_to_back_slot_relights_after_an_off_timer(self):
        slot(self.db, "Evening", ["Mon"], "17:00", "22:00")
        slot(self.db, "Night", ["Mon"], "22:00", "23:30", power=2)
        self.tick(at(0, "17:00"))
        self.tick(at(0, "17:01"))
        self.cmds()
        self.timer("off", at(0, "21:00"), now=at(0, "20:00"))
        self.assertEqual(self.public()[0]["note"], "Slot 'Night' switches it on again at 22:00.")
        self.tick(at(0, "21:00"))
        self.assertEqual(self.cmds(), [("off", None)])
        self.stove.state["STATUS"] = 0
        self.tick(at(0, "22:00"))
        self.assertEqual(self.cmds()[0], ("on", None))

    def test_on_timer_at_a_slot_start_sends_one_on_and_its_temperature_wins(self):
        slot(self.db, "Morning", ["Mon"], "06:00", "08:00", power=4, fan=2, setpoint=21)
        self.timer("on", at(0, "06:00"), {"setpoint": 22.5}, now=at(0, "05:00"))
        self.tick(at(0, "06:00"))
        self.assertEqual(self.cmds(), [("on", None), ("setpoint", 22.5), ("power", 4), ("fan", 2)])
        self.assertEqual(self.sched.state["phase"], "done")
        self.assertIn(("timer", "On timer of Mon 06:00 (set by Ana online): it also lights the stove for slot "
                                "'Morning'", 1), self.timer_events())
        self.tick(at(0, "06:01"))
        self.assertEqual(self.cmds(), [])
        self.assertEqual(self.timer_events()[-1], ("timer on", "On timer of Mon 06:00 (set by Ana online): switched on, "
                                                               "power 4, fan 2, 22.5 °C", 1))
        self.tick(at(0, "08:00"))
        self.assertEqual(self.cmds(), [("off", None)])     # the slot still switches it off at its end

    def test_on_timer_while_the_slot_verifies_its_on_does_not_send_it_twice(self):
        slot(self.db, "Morning", ["Mon"], "06:00", "08:00", power=4, fan=2, setpoint=21)
        self.timer("on", at(0, "06:01"), {"setpoint": 23}, now=at(0, "05:00"))
        self.tick(at(0, "06:00"))                           # the slot sends ON
        self.assertEqual(self.cmds(), [("on", None), ("setpoint", 21.0), ("power", 4), ("fan", 2)])
        self.tick(at(0, "06:01"))
        self.assertEqual(self.cmds(), [("setpoint", 23.0)])
        self.assertEqual(self.sched.state["phase"], "done")
        self.assertEqual(self.timer_events()[-1][0], "timer on")

    def test_on_timer_at_a_slot_end_cancels_the_switch_off(self):
        self.stove.state["STATUS"] = 6
        slot(self.db, "s", ["Mon"], "18:00", "22:00", setpoint=21)
        self.tick(at(0, "18:00"))
        self.cmds()
        self.timer("on", at(0, "22:00"), {"setpoint": 23}, now=at(0, "21:00"))
        self.tick(at(0, "22:00"))
        self.assertIsNone(self.sched.state["off"])
        self.assertEqual(self.cmds(), [("setpoint", 23.0)])
        self.assertEqual(self.timer_events(), [
            ("timer", "On timer of Mon 22:00 (set by Ana online): not switching off for slot 's'", 1),
            ("timer", "On timer of Mon 22:00 (set by Ana online): stove already running, 23 °C", 1)])
        self.tick(at(0, "22:01"))
        self.tick(at(0, "22:30"))
        self.assertEqual(self.cmds(), [])

    def test_on_timer_cancels_a_slot_switch_off_that_is_retrying(self):
        slot(self.db, "s", ["Mon"], "06:00", "08:00")
        self.tick(at(0, "06:00"))
        self.tick(at(0, "06:01"))
        self.cmds()
        self.stove.fail = box_unreachable()
        self.tick(at(0, "08:00"))                           # OFF fails: retried
        self.assertIsNotNone(self.sched.state["off"])
        self.stove.fail = None
        self.timer("on", at(0, "08:05"), now=at(0, "08:00"))
        self.tick(at(0, "08:05"))
        self.assertIsNone(self.sched.state["off"])
        self.assertEqual(self.cmds(), [])

    def test_off_timer_after_the_slot_end_does_not_extend_the_slot(self):
        slot(self.db, "s", ["Mon"], "17:00", "22:00")
        self.tick(at(0, "17:00"))
        self.tick(at(0, "17:01"))
        self.cmds()
        self.timer("off", at(0, "23:30"), now=at(0, "21:00"))
        self.assertEqual(self.public()[0]["note"], "The schedule already switches it off at 22:00, before the timer.")
        self.tick(at(0, "22:00"))
        self.assertEqual(self.cmds(), [("off", None)])
        self.tick(at(0, "23:30"))
        self.assertEqual(self.cmds(), [])
        self.assertEqual(self.timer_events()[-1],
                         ("timer", "Off timer of Mon 23:30 (set by Ana online): stove already off", 1))

    def test_a_slot_start_taken_by_a_timer_that_is_cancelled_goes_back_to_the_slot(self):
        slot(self.db, "Morning", ["Mon"], "06:00", "08:00", setpoint=21)
        self.stove.state["STATUS"] = 10                     # the on timer waits for the stove
        self.timer("on", at(0, "06:00"), now=at(0, "05:00"))
        self.tick(at(0, "06:00"))
        self.assertEqual(self.sched.state["phase"], "done")
        self.clock.now = at(0, "06:05")
        self.sched.cancel_timers()
        self.stove.state["STATUS"] = 0
        self.tick(at(0, "06:06"))
        self.assertEqual(self.cmds(), [("on", None), ("setpoint", 21.0)])   # the slot lights it, as without the timer
        # an off timer that retries a box that does not answer, cancelled at 06:02 the next week
        self.tick(at(0, "08:00"))
        self.tick(at(7, "05:00"))
        self.stove.state.update(STATUS=0, SETP=20.0)
        self.cmds()
        self.stove.fail = box_unreachable()
        self.timer("off", at(7, "06:00"), now=at(7, "05:00"))
        self.tick(at(7, "06:00"))
        self.tick(at(7, "06:01"))
        self.assertEqual(self.sched.state["phase"], "overridden")
        self.clock.now = at(7, "06:02")
        self.sched.cancel_timers()
        self.stove.fail = None
        self.tick(at(7, "06:02"))
        self.assertEqual(self.cmds(), [("on", None), ("setpoint", 21.0)])

    def test_a_slot_start_taken_by_a_timer_stays_dark_after_an_off_by_hand(self):
        slot(self.db, "Morning", ["Mon"], "06:00", "08:00")
        self.stove.state["STATUS"] = 10
        self.timer("on", at(0, "06:00"), now=at(0, "05:00"))
        self.tick(at(0, "06:00"))
        self.clock.now = at(0, "06:05")
        self.sched.notify_manual("off")                     # the timer is cancelled and the slot stays off
        self.stove.state["STATUS"] = 0
        for minute in range(5, 12):
            self.tick(minutes(at(0, "06:00"), minute, 10))
        self.assertEqual(self.cmds(), [])
        self.assertEqual(self.sched.timers, [])
        self.assertEqual(self.sched.state["phase"], "overridden")
        self.assertIn("Stove switched off by hand - slot 'Morning' will not start it", self.details())

    def test_a_timer_that_finished_keeps_the_slot_start(self):
        slot(self.db, "Morning", ["Mon"], "06:00", "08:00")
        self.stove.state["STATUS"] = 6
        self.timer("on", at(0, "06:00"), now=at(0, "05:00"))
        self.tick(at(0, "06:00"))                           # already running: done at once
        self.assertEqual(self.cmds(), [("setpoint", 21.0)])
        self.stove.state["STATUS"] = 0                      # switched off on its panel
        for minute in range(1, 10):
            self.tick(minutes(at(0, "06:00"), minute))
        self.assertEqual(self.cmds(), [])
        self.assertEqual(self.sched.state["phase"], "done")

    def test_a_timer_cancelled_during_its_status_read_gives_the_slot_start_back(self):
        slot(self.db, "Morning", ["Mon"], "06:00", "08:00", setpoint=21)
        self.stove.state["STATUS"] = 10                     # the on timer waits for the stove
        self.timer("on", at(0, "06:00"), now=at(0, "05:00"))
        self.tick(at(0, "06:00"))
        self.assertEqual(self.sched.state["phase"], "done")
        self.stove.state["STATUS"] = 0
        self.stove.on_read = self.sched.cancel_timers       # Cancel tapped while the timer reads the box
        self.tick(at(0, "06:01"))
        self.assertEqual(self.sched.timers, [])
        self.assertEqual(self.cmds(), [("on", None), ("setpoint", 21.0)])   # the slot lights it, as without it
        # replaced by an on timer for later, during the read: the same
        self.tick(at(0, "06:02"))
        self.tick(at(0, "08:00"))
        self.stove.state.update(STATUS=10, SETP=20.0)
        self.cmds()
        self.timer("on", at(7, "06:00"), now=at(7, "05:00"))
        self.tick(at(7, "06:00"))
        self.stove.state["STATUS"] = 0
        self.stove.on_read = lambda: self.timer("on", at(7, "07:00"), now=at(7, "06:01"))
        self.tick(at(7, "06:01"))
        self.assertEqual(self.cmds(), [("on", None), ("setpoint", 21.0)])
        self.assertEqual([t["due_ts"] for t in self.sched.timers], [at(7, "07:00").timestamp()])
        # an off timer that took the start while the box did not answer, cancelled during its read
        self.sched.cancel_timers()
        self.tick(at(7, "06:02"))
        self.tick(at(7, "08:00"))
        self.stove.state.update(STATUS=0, SETP=20.0)
        self.cmds()
        self.timer("off", at(14, "06:00"), now=at(14, "05:00"))
        self.stove.fail = box_unreachable()
        self.tick(at(14, "06:00"))
        self.assertEqual(self.sched.state["phase"], "overridden")
        self.stove.fail = None
        self.stove.on_read = self.sched.cancel_timers
        self.tick(at(14, "06:01"))
        self.assertEqual(self.cmds(), [("on", None), ("setpoint", 21.0)])

    def test_a_slot_switch_off_taken_by_a_timer_that_is_cancelled_goes_back_to_the_slot(self):
        slot(self.db, "Evening", ["Mon"], "18:00", "22:00")
        self.tick(at(0, "18:00"))
        self.tick(at(0, "18:01"))                           # lit and confirmed
        self.cmds()
        self.timer("on", at(0, "22:00"), now=at(0, "21:00"))
        self.stove.fail = box_unreachable()                 # the box stops answering
        self.tick(at(0, "21:58"))
        self.tick(at(0, "22:00"))                           # the slot ends, the on timer takes its switch-off
        self.assertIsNone(self.sched.state["off"])
        self.clock.now = at(0, "22:05")
        self.sched.cancel_timers()
        self.tick(at(0, "22:05"))
        self.stove.fail = None
        self.tick(at(0, "22:20"))
        self.assertEqual(self.cmds(), [("off", None)])      # switched off, as without the timer
        self.assertIn("Slot 'Evening' ended: switched off", self.details())
        # an off timer after the end, cancelled while the box does not answer: the same
        self.stove.state["STATUS"] = 0
        self.tick(at(7, "18:00"))
        self.tick(at(7, "18:01"))
        self.cmds()
        self.timer("off", at(7, "22:10"), now=at(7, "21:00"))
        self.stove.fail = box_unreachable()
        for when in ("21:58", "22:00", "22:05", "22:10"):
            self.tick(at(7, when))
        self.clock.now = at(7, "22:15")
        self.sched.cancel_timers()
        self.tick(at(7, "22:15"))
        self.stove.fail = None
        self.tick(at(7, "22:20"))
        self.assertEqual(self.cmds(), [("off", None)])
        # an on timer that is done keeps the switch-off cancelled
        self.stove.state["STATUS"] = 0
        self.tick(at(14, "18:00"))
        self.tick(at(14, "18:01"))
        self.cmds()
        self.timer("on", at(14, "22:00"), now=at(14, "21:00"))
        self.stove.fail = box_unreachable()
        self.tick(at(14, "22:00"))
        self.stove.fail = None
        self.tick(at(14, "22:01"))                          # stove already running: done
        self.assertEqual(self.sched.timers, [])
        for when in ("22:02", "22:20", "23:00"):
            self.tick(at(14, when))
        self.assertEqual(self.cmds(), [])
        self.assertIsNone(self.sched.state["off"])

    def test_an_on_timer_that_sent_its_on_keeps_the_slot_switch_off_cancelled(self):
        # cancelled, or replaced, in its check minute: the slot must not switch off the stove it just lit
        slot(self.db, "Evening", ["Mon"], "18:00", "22:00")
        for week, change in ((0, "cancel"), (7, "replace")):
            self.tick(at(week, "18:00"))
            self.stove.state["STATUS"] = 0                  # switched off on its panel meanwhile
            self.timer("on", at(week, "22:00"), {"setpoint": 23}, now=at(week, "21:00"))
            self.tick(at(week, "22:00"))
            self.cmds()
            self.clock.now = minutes(at(week, "22:00"), 0, 30)
            if change == "cancel":
                self.sched.cancel_timers()
            else:
                self.timer("on", at(week, "22:30"))
            for when in (minutes(at(week, "22:00"), 0, 40), at(week, "22:01"), at(week, "22:31")):
                self.tick(when)
            self.assertNotIn(("off", None), self.cmds(), change)
            self.assertIsNone(self.sched.state.get("off_held"))
        # the box stops answering after the ON, the stuck timer is deleted at 22:05: the same
        self.tick(at(14, "18:00"))
        self.stove.state["STATUS"] = 0
        self.cmds()
        self.timer("on", at(14, "22:00"), now=at(14, "21:00"))
        self.tick(at(14, "22:00"))
        self.assertEqual(self.cmds(), [("on", None)])
        self.stove.fail = box_unreachable()
        self.tick(at(14, "22:01"))
        self.clock.now = at(14, "22:05")
        self.sched.cancel_timers()
        self.tick(at(14, "22:05"))
        self.stove.fail = None
        self.tick(at(14, "22:10"))
        self.assertNotIn(("off", None), self.cmds())

    def test_an_on_whose_answer_was_lost_has_acted_too(self):
        # the ON lit the stove, but the box's answer timed out: a cancel or a move then must not give the
        # slot's switch-off back either (it would switch off the stove the timer just lit)
        self.stove = LostAnswerStove(0)
        self.sched = self.new_scheduler()
        slot(self.db, "Evening", ["Mon"], "18:00", "22:00")
        for week, change in ((0, "cancel"), (7, "replace")):
            self.tick(at(week, "18:00"))
            self.cmds()
            self.stove.state["STATUS"] = 0                  # switched off on its panel meanwhile
            self.timer("on", at(week, "22:00"), {"setpoint": 23}, now=at(week, "21:00"))
            self.stove.lose = {"on"}
            self.tick(at(week, "22:00"))
            self.assertEqual((self.cmds(), self.stove.state["STATUS"]), ([("on", None)], 6))
            self.assertIn("stove command failed", self.public()[0]["error"])
            self.assertIsNone(self.sched.state.get("off_held"))
            self.clock.now = minutes(at(week, "22:00"), 0, 30)
            if change == "cancel":
                self.sched.cancel_timers()
            else:
                self.timer("on", at(week, "22:30"))
            for when in (minutes(at(week, "22:00"), 0, 40), at(week, "22:01"), at(week, "22:31")):
                self.tick(when)
            self.assertNotIn(("off", None), self.cmds(), change)
            self.assertNotIn("Slot 'Evening' ended: switched off", self.details(), change)

    def test_a_slot_start_given_back_after_a_lost_answer_waits_a_minute(self):
        # the timer that took the slot start is moved while its ON is in flight, and the box's answer is
        # lost: the slot gets its start back, but reads the stove only a minute later (no second ON at once)
        self.stove = LostAnswerStove(0)
        self.stove.on_turns = 0                             # (the ignition shows only later)
        self.sched = self.new_scheduler()
        slot(self.db, "Morning", ["Mon"], "07:00", "09:00")
        self.timer("on", at(0, "07:00"), {"setpoint": 23}, now=at(0, "06:50"))
        self.stove.lose = {"on"}
        self.stove.on_command = lambda: self.sched.set_timer("on", at(0, "07:30").timestamp(), by="Ana", via="remote",
                                                             now=at(0, "07:00"))
        self.tick(minutes(at(0, "07:00"), 0, 5))
        self.assertEqual(self.cmds(), [("on", None)])
        self.assertEqual(self.sched.state["phase"], "pending")
        self.stove.state["STATUS"] = 3                      # lighting
        self.tick(at(0, "07:01"))
        self.assertEqual(self.cmds(), [])                    # still waiting a minute
        self.tick(minutes(at(0, "07:01"), 0, 10))
        self.assertNotIn(("on", None), self.cmds())          # it sees the ignition: no second ON

    def test_a_pause_drops_a_slot_switch_off_a_timer_holds(self):
        # as a pending switch-off: a resume and a cancel later do not bring it back
        slot(self.db, "Evening", ["Mon"], "18:00", "22:00")
        self.tick(at(0, "18:00"))
        self.tick(at(0, "18:01"))
        self.cmds()
        self.timer("on", at(0, "22:00"), {"setpoint": 23}, now=at(0, "21:00"))
        self.stove.fail = box_unreachable()
        self.tick(at(0, "22:00"))                           # the on timer holds the switch-off
        self.sched.set_enabled(False)
        self.tick(at(0, "22:01"))
        self.sched.set_enabled(True)
        self.tick(at(0, "22:02"))
        self.sched.cancel_timers()
        self.stove.fail = None
        self.tick(at(0, "22:03"))
        self.assertEqual(self.cmds(), [])
        self.assertNotIn("Slot 'Evening' ended: switched off", self.details())

    def test_a_slot_start_given_back_after_the_timer_s_on_sees_a_stop_on_the_panel(self):
        slot(self.db, "Morning", ["Mon"], "07:00", "09:00", setpoint=21)
        self.timer("on", at(0, "07:00"), {"setpoint": 23}, now=at(0, "06:00"))
        self.tick(at(0, "07:00"))
        self.assertEqual(self.cmds(), [("on", None), ("setpoint", 23.0)])
        self.stove.state["STATUS"] = 10                     # stopped on its panel
        self.clock.now = minutes(at(0, "07:00"), 0, 40)
        self.sched.cancel_timers()
        for minute in range(1, 20):
            if minute == 15:
                self.stove.state["STATUS"] = 0              # cooled down
            self.tick(minutes(at(0, "07:00"), minute))
        self.assertEqual(self.cmds(), [])                   # not lit again, as when the timer stays
        self.assertEqual(self.sched.state["phase"], "overridden")

    def test_an_on_timer_that_takes_over_a_slot_check_sends_its_own_settings_after_a_short_outage(self):
        slot(self.db, "Morning", ["Mon"], "07:00", "09:00", setpoint=21)
        self.timer("on", at(0, "07:05"), {"setpoint": 25}, now=at(0, "06:00"))
        self.tick(minutes(at(0, "07:00"), 0, 5))            # the slot sends ON
        self.cmds()
        self.stove.fail = box_unreachable()
        for minute in range(1, 12):                         # the timer takes the check over at 07:05
            self.tick(minutes(at(0, "07:00"), minute, 5))
        self.stove.fail = None
        self.tick(minutes(at(0, "07:12"), 0, 5))            # 7 min after its own time: not too late
        self.assertEqual(self.cmds(), [("setpoint", 25.0)])
        self.assertEqual(self.timer_events()[-1][0], "timer on")

    def test_on_timer_while_the_slot_waits_for_its_on_to_show_does_not_send_it_again(self):
        slot(self.db, "Morning", ["Mon"], "06:00", "08:00", setpoint=21)
        self.stove.on_turns = 0                             # the box reports the ignition a little late
        self.timer("on", at(0, "06:05"), now=at(0, "05:00"))
        self.tick(minutes(at(0, "06:04"), 0, 50))           # the slot sends ON
        self.assertEqual(self.cmds(), [("on", None), ("setpoint", 21.0)])
        self.tick(at(0, "06:05"))                           # the timer waits for the slot's check
        self.assertEqual(self.cmds(), [])
        self.stove.state["STATUS"] = 6
        self.tick(minutes(at(0, "06:05"), 0, 50))
        self.assertEqual(self.cmds(), [])
        self.assertEqual(self.timer_events()[-1][0], "timer on")
        self.assertEqual(self.sched.timers, [])

    def test_a_slot_start_given_back_waits_for_the_timer_s_on_to_show(self):
        slot(self.db, "Morning", ["Mon"], "06:00", "08:00", setpoint=21)
        self.stove.on_turns = 0                             # the box reports the ignition a little late
        self.timer("on", at(0, "06:00"), now=at(0, "05:00"))
        self.tick(at(0, "06:00"))                           # the timer sends ON for the slot too
        self.assertEqual(self.cmds(), [("on", None), ("setpoint", 21.0)])
        self.clock.now = minutes(at(0, "06:00"), 0, 30)
        self.sched.cancel_timers()
        self.tick(minutes(at(0, "06:00"), 0, 40))           # the slot has its start back, but waits
        self.assertEqual(self.cmds(), [])
        self.stove.state["STATUS"] = 6
        self.tick(at(0, "06:01"))
        self.assertEqual(self.cmds(), [])
        self.assertEqual(self.sched.state["phase"], "done")

    def test_a_timer_command_holds_the_slot_attempt_for_a_minute(self):
        self.stove.state["STATUS"] = 12
        self.stove.on_turns = 0                             # the box still reports OFF right after the ON
        self.timer("on", at(0, "05:58"), now=at(0, "05:00"))
        self.tick(at(0, "05:58"))
        self.tick(at(0, "05:59"))                           # still cooling down
        slot(self.db, "s", ["Mon"], "06:00", "08:00")
        self.stove.state["STATUS"] = 0
        self.tick(at(0, "06:00"))                           # the timer's retry and the slot start at once
        self.assertEqual(self.cmds(), [("on", None)])       # one ON, not two
        self.assertEqual(self.sched.state["next_try"], at(0, "06:01").timestamp())


class ManualCommands(TimerBase):
    def test_manual_command_after_its_time_stops_the_retries(self):
        self.stove.state["STATUS"] = 12
        self.timer("on", at(0, "06:30"), now=at(0, "05:00"))
        self.tick(at(0, "06:30"))
        self.assertEqual(self.cmds(), [])
        self.clock.now = at(0, "06:32")
        self.sched.notify_manual("off")
        self.stove.state["STATUS"] = 0
        self.tick(minutes(at(0, "06:32"), 0, 10))
        self.assertEqual(self.sched.timers, [])
        e = self.db.events(1)[0]
        self.assertEqual((e["actor"], e["via"], e["action"], e["detail"]),
                         ("timer", "scheduler", "manual",
                          "Stove switched off by hand - on timer of Mon 06:30 (set by Ana online) cancelled"))
        for minute in range(33, 40):
            self.tick(at(0, f"06:{minute}"))
        self.assertEqual(self.cmds(), [])

    def test_manual_command_at_its_minute_cancels_it(self):
        self.stove.state["STATUS"] = 6
        self.timer("off", at(0, "22:00"), now=at(0, "21:00"))
        self.clock.now = at(0, "22:00")
        self.sched.notify_manual("on")
        self.tick(at(0, "22:00"))
        self.assertEqual(self.cmds(), [])
        self.assertEqual(self.sched.timers, [])

    def test_manual_command_before_its_time_keeps_it(self):
        self.timer("on", at(1, "06:30"), now=at(0, "20:00"))
        self.clock.now = at(0, "21:00")
        self.sched.notify_manual("on")                      # lit by hand tonight
        self.tick(minutes(at(0, "21:00"), 0, 5))
        self.assertEqual(len(self.sched.timers), 1)
        self.assertEqual(self.timer_events(), [])
        self.stove.state["STATUS"] = 6
        self.tick(at(1, "06:30"))
        self.assertEqual(self.timer_events()[-1],
                         ("timer", "On timer of Tue 06:30 (set by Ana online): stove already running", 1))

    def test_manual_command_during_the_status_read_wins(self):
        self.stove.state["STATUS"] = 6
        self.timer("off", at(0, "22:00"), now=at(0, "21:00"))
        self.clock.now = at(0, "22:00")

        def by_hand():
            self.clock.now = minutes(at(0, "22:00"), 0, 1)
            self.sched.notify_manual("on")
        self.stove.on_read = by_hand
        self.tick(at(0, "22:00"))
        self.assertEqual(self.cmds(), [])
        self.assertEqual(self.sched.timers, [])
        self.assertEqual(self.db.events(1)[0]["action"], "manual")


class TwoTimers(TimerBase):
    def test_a_later_timer_of_the_other_kind_stops_an_earlier_one_that_is_still_trying(self):
        self.stove.state["STATUS"] = 12                     # cooling down for a long time
        self.timer("on", at(0, "06:00"), now=at(0, "05:00"))
        self.timer("off", at(0, "06:10"), now=at(0, "05:00"))
        for minute in range(10):
            self.tick(minutes(at(0, "06:00"), minute))
        self.assertEqual(self.cmds(), [])
        self.tick(at(0, "06:10"))
        self.assertEqual(self.sched.timers, [])
        self.assertEqual(self.timer_events()[-2:], [
            ("timer", "On timer of Mon 06:00 (set by Ana online): cancelled, off timer of Mon 06:10 (set by Ana "
                      "online) comes after it", 1),
            ("timer", "Off timer of Mon 06:10 (set by Ana online): stove already off", 1)])
        self.stove.state["STATUS"] = 0
        self.tick(at(0, "06:11"))
        self.tick(at(0, "06:20"))
        self.assertEqual(self.cmds(), [])                   # not lit after the off timer

    def test_after_a_restart_only_the_later_of_two_due_timers_acts(self):
        self.stove.state["STATUS"] = 6
        self.timer("off", at(0, "06:00"), now=at(0, "05:00"))
        self.timer("on", at(0, "06:03"), now=at(0, "05:00"))
        self.sched = self.new_scheduler()
        self.tick(at(0, "06:04"))
        self.assertEqual(self.cmds(), [])                   # no OFF and then ON
        self.assertEqual(self.sched.timers, [])
        self.assertEqual(self.timer_events()[-1],
                         ("timer", "On timer of Mon 06:03 (set by Ana online): stove already running", 1))

    def test_a_later_timer_that_is_missed_still_stops_the_earlier_one(self):
        self.sched = self.new_scheduler(make_config(scheduler_off_grace_minutes="0"))
        self.timer("on", at(0, "22:50"), now=at(0, "22:00"))
        self.timer("off", at(0, "23:00"), now=at(0, "22:00"))
        self.sched = self.new_scheduler(make_config(scheduler_off_grace_minutes="0"))
        self.tick(at(0, "23:10"))                           # the off timer is missed, the on timer would still fire
        self.assertEqual(self.cmds(), [])
        self.assertEqual(self.sched.timers, [])
        self.assertEqual(self.timer_events(), [
            ("timer", "On timer of Mon 22:50 (set by Ana online): cancelled, off timer of Mon 23:00 (set by Ana "
                      "online) comes after it", 1),
            ("timer", "Off timer of Mon 23:00 (set by Ana online): missed, the hub was not running then (10 min late) "
                      "- stove left as it is", 0)])
        self.stove.state["STATUS"] = 6                      # the same with the defaults: the on timer is missed
        self.timer("off", at(1, "22:50"), now=at(1, "22:00"))
        self.timer("on", at(1, "23:00"), now=at(1, "22:00"))
        self.sched = self.new_scheduler()
        self.tick(at(1, "23:40"))
        self.assertEqual(self.cmds(), [])
        self.assertEqual(self.sched.timers, [])


class SetAndCancel(TimerBase):
    def test_one_per_kind_replaces_resend_is_a_no_op_and_ids_are_not_reused(self):
        now = at(0, "21:00")
        self.clock.now = now
        s = self.sched
        a, old, same = s.set_timer("off", at(0, "23:00").timestamp() + 20, None, by="Ana", via="remote", now=now)
        self.assertEqual((a["id"], a["due_ts"], a["settings"], a["phase"], old, same),
                         (1, at(0, "23:00").timestamp(), {}, "waiting", None, False))
        b, old, same = s.set_timer("off", at(0, "23:30").timestamp(), {"setpoint": None}, by="Ana", via="remote",
                                   now=now)
        self.assertEqual((b["id"], old["id"], same), (2, 1, False))
        c, old, same = s.set_timer("off", at(0, "23:30").timestamp(), None, by="Bob", via="lan", now=now)
        self.assertEqual((c["id"], c["by"], old, same), (2, "Ana", None, True))
        self.assertEqual([t["id"] for t in s.timers], [2])
        with self.assertRaises(ValueError) as cm:
            s.set_timer("on", at(0, "23:30").timestamp(), now=now)
        self.assertEqual(str(cm.exception), "There is already a timer that switches the stove off at 23:30.")
        on1 = s.set_timer("on", at(1, "06:30").timestamp(), {"setpoint": 22}, now=now)[0]
        on2, old, same = s.set_timer("on", at(1, "06:30").timestamp(), {"setpoint": 22.5}, now=now)
        self.assertEqual((on1["id"], on2["id"], old["id"], same), (3, 4, 3, False))
        self.assertTrue(s.set_timer("on", at(1, "06:30").timestamp(), {"setpoint": "22.5"}, now=now)[2])
        self.assertEqual([(t["action"], t["id"]) for t in s.timers], [("off", 2), ("on", 4)])
        self.assertEqual(self.db.get_setting(TIMERS_KEY), s.timers)
        self.assertEqual([t["id"] for t in s.cancel_timers()], [2, 4])
        self.assertEqual(s.cancel_timers(), [])
        self.assertEqual(s.set_timer("off", at(0, "23:00").timestamp(), now=now)[0]["id"], 5)
        self.assertEqual(self.db.get_setting(TIMER_ID_KEY), 5)

    def test_a_running_timer_is_replaced_by_the_same_request(self):
        self.stove.fail = box_unreachable()
        self.stove.state["STATUS"] = 6
        rec = self.timer("off", at(0, "22:00"), now=at(0, "21:00"))
        self.tick(at(0, "22:00"))
        new, old, same = self.sched.set_timer("off", at(0, "22:00").timestamp() + 60, now=minutes(at(0, "22:00"), 0, 10))
        self.assertEqual((old["id"], old["phase"], same), (rec["id"], "running", False))
        self.assertEqual(self.sched.timers[0]["phase"], "waiting")

    def test_refused(self):
        now = at(0, "21:00")
        later = at(0, "23:00").timestamp()
        cases = [
            (("x", later, None), "action must be on or off"),
            (("on", later, {"temp": 22}), "unknown setting 'temp'"),
            (("off", later, {"setpoint": 22}), "A timer that switches the stove off takes no temperature, power or fan."),
            (("on", later, {"setpoint": 80}), "setpoint must be between 5 and 40 °C"),
            (("on", later, {"power": 9}), "power must be a whole number 1..5"),
            (("on", later, {"fan": "x"}), "fan must be a number"),
            (("on", now.timestamp(), None), "That time has passed."),
            (("on", now.timestamp() + 20, None), "That time has passed."),
            (("on", now.timestamp() - 3600, None), "That time has passed."),
            (("on", now.timestamp() + 7 * 86400 + 120, None), "A timer can be at most 7 days ahead."),
        ]
        for args, message in cases:
            with self.assertRaises(ValueError, msg=args) as cm:
                self.sched.set_timer(*args, now=now)
            self.assertEqual(str(cm.exception), message)
        self.assertEqual(self.sched.timers, [])
        self.assertEqual(self.db.get_setting(TIMER_ID_KEY), None)
        self.sched.set_timer("on", now.timestamp() + 7 * 86400 + 60, now=now)   # 7 days and a minute: fine
        self.sched.set_timer("off", now.timestamp() + 7 * 86400, {"setpoint": None, "fan": None}, now=now)

    def test_cancel_by_id_and_by_action(self):
        self.clock.now = at(0, "21:00")
        on = self.timer("on", at(1, "06:30"))
        off = self.timer("off", at(0, "23:00"))
        self.assertEqual(self.sched.cancel_timers(timer_id=12345), [])
        self.assertEqual(self.sched.cancel_timers(timer_id="x"), [])
        self.assertEqual([t["id"] for t in self.sched.cancel_timers(action="on")], [on["id"]])
        self.assertEqual(self.sched.cancel_timers(action="on"), [])
        self.assertEqual([t["id"] for t in self.sched.cancel_timers(off["id"])], [off["id"]])
        self.assertEqual(self.sched.timers, [])
        self.assertEqual(self.db.get_setting(TIMERS_KEY), [])

    def test_a_cancel_during_the_box_call_wins(self):
        self.stove.state["STATUS"] = 6
        self.timer("off", at(0, "22:00"), now=at(0, "21:00"))
        self.stove.on_read = self.sched.cancel_timers
        self.tick(at(0, "22:00"))
        self.assertEqual(self.cmds(), [])
        self.assertEqual(self.sched.timers, [])
        # an on timer that is retrying: the result of the attempt does not bring it back
        self.stove.state["STATUS"] = 12
        self.timer("on", at(0, "23:00"), now=at(0, "22:30"))
        self.tick(at(0, "23:00"))
        self.stove.on_read = self.sched.cancel_timers
        self.tick(at(0, "23:01"))
        self.assertEqual(self.sched.timers, [])
        self.stove.state["STATUS"] = 0
        self.tick(at(0, "23:02"))
        self.assertEqual(self.cmds(), [])

    def test_a_timer_replaced_during_the_box_call_stays_replaced(self):
        self.stove.state["STATUS"] = 6
        self.timer("off", at(0, "22:00"), now=at(0, "21:00"))
        self.stove.on_read = lambda: self.timer("off", at(0, "23:00"), now=at(0, "22:00"))
        self.tick(at(0, "22:00"))
        self.assertEqual(self.cmds(), [])
        self.assertEqual([(t["due_ts"], t["phase"]) for t in self.sched.timers],
                         [(at(0, "23:00").timestamp(), "waiting")])

    def test_setting_a_timer_does_not_wait_for_a_slow_box(self):
        self.stove = SlowStove(status=6)
        self.sched = self.new_scheduler()
        self.timer("off", at(0, "22:00"), now=at(0, "21:00"))
        self.clock.now = at(0, "22:00")
        worker = threading.Thread(target=self.sched.tick, args=(at(0, "22:00"),))
        worker.start()
        try:
            self.assertTrue(self.stove.entered.wait(5))
            self.assertFalse(self.sched.lock.acquire(blocking=False))   # the tick holds it during the box call
            start = time.monotonic()
            rec, _, _ = self.sched.set_timer("on", at(1, "06:30").timestamp(), {"setpoint": 22}, by="Ana",
                                             via="lan", now=at(0, "22:00"))
            public = self.sched.info(at(0, "22:00"))["timers"]
            self.assertEqual(self.sched.cancel_timers(timer_id=999), [])
            elapsed = time.monotonic() - start
        finally:
            self.stove.release.set()
            worker.join(5)
        self.assertLess(elapsed, 1.0)
        self.assertEqual([t["action"] for t in public], ["off", "on"])
        self.assertEqual(self.stove.commands, [("off", None)])
        self.assertEqual([t["id"] for t in self.sched.timers], [rec["id"]])

    def test_stored_values_that_are_not_timers_are_ignored(self):
        self.db.set_setting(TIMERS_KEY, {"not": "a list"})
        self.assertEqual(self.new_scheduler().timers, [])
        good = {"id": 9, "action": "off", "due_ts": at(0, "22:00").timestamp(), "settings": {}, "phase": "waiting"}
        self.db.set_setting(TIMERS_KEY, [1, "x", {"id": 1, "action": "on"}, {"id": 2, "action": "boil", "due_ts": 1.0},
                                         {"id": 3, "action": "off", "due_ts": True},
                                         {"action": "off", "due_ts": 1.0}, good])
        self.sched = self.new_scheduler()
        self.assertEqual(self.sched.timers, [good])
        self.stove.state["STATUS"] = 6
        self.tick(at(0, "22:00"))                           # a record without the optional fields still fires
        self.assertEqual(self.cmds(), [("off", None)])

    def test_stored_timers_with_damaged_fields_do_not_stop_the_scheduler(self):
        due = at(0, "22:00").timestamp()
        self.db.set_setting(TIMERS_KEY, [
            {"id": 1, "action": "on", "due_ts": due, "settings": [22], "next_try": None, "attempts": "x", "via": [1],
             "since": "x", "on_at": "x", "on_tries": None, "on_sent": "yes", "phase": "boil", "set_ts": 1e300,
             "by": None, "error": 3, "logged": None},
            {"id": 2, "action": "off", "due_ts": 1e300},
            {"id": 3, "action": "off", "due_ts": at(0, "23:00").timestamp(), "settings": {"setpoint": 99, "fan": 7}}])
        self.sched = self.new_scheduler()
        self.clock.now = at(0, "21:00")
        self.assertEqual(self.sched._next_wait(), TICK_SECONDS)
        self.assertEqual([(t["id"], t["setpoint"], t["fan"], t["via"], t["phase"]) for t in self.public()],
                         [(1, None, None, "", "waiting"), (3, None, 7, "", "waiting")])
        self.stove.state["STATUS"] = 0
        self.tick(at(0, "22:00"))
        self.assertEqual(self.cmds(), [("on", None)])

    def test_the_scheduler_thread_survives_a_failing_wait(self):
        self.sched.tick = lambda now=None: None
        self.sched._next_wait = lambda: 1 / 0
        waits = []

        def wait(timeout):
            waits.append(timeout)
            self.sched._stop.set()
        self.sched._wake.wait = wait
        self.sched._run()                                   # logs the error and goes on
        self.assertEqual(waits, [TICK_SECONDS])


class PublicShape(TimerBase):
    def test_public_record(self):
        self.timer("on", at(1, "06:30"), {"setpoint": 22, "power": 3, "fan": 7}, now=at(0, "21:02"))
        rec = self.timer("off", at(0, "23:00"), now=at(0, "21:02"), by="192.168.1.20", via="lan")
        info = self.sched.info(at(0, "21:05"))
        self.assertEqual(info["timers"], [
            {"id": rec["id"], "action": "off", "at": int(at(0, "23:00").timestamp()), "at_iso": "2026-10-05T23:00",
             "day": "Mon", "time": "23:00", "when": "at 23:00", "setpoint": None, "power": None, "fan": None,
             "fan_text": None, "by": "192.168.1.20", "via": "lan", "set_at": "Mon 21:02", "phase": "waiting",
             "error": "", "note": ""},
            {"id": 1, "action": "on", "at": int(at(1, "06:30").timestamp()), "at_iso": "2026-10-06T06:30",
             "day": "Tue", "time": "06:30", "when": "tomorrow at 06:30", "setpoint": 22.0, "power": 3, "fan": 7,
             "fan_text": "Auto", "by": "Ana", "via": "remote", "set_at": "Mon 21:02", "phase": "waiting",
             "error": "", "note": "It keeps burning until you turn it off."}])
        self.assertEqual(self.sched.timers_public(at(0, "21:05")), info["timers"])
        self.assertEqual(self.sched.timer_public(self.sched.timers[0], at(0, "21:05")), info["timers"][0])
        self.assertEqual(Scheduler._timer_label(self.sched.timers[0]),
                         "Off timer of Mon 23:00 (set by 192.168.1.20 at home)")

    def test_settings_text(self):
        self.assertEqual(settings_text({"setpoint": 22.0, "power": 3, "fan": 7}), "power 3, fan Auto, 22 °C")
        self.assertEqual(settings_text({"setpoint": 22.5}), "22.5 °C")
        self.assertEqual(settings_text({}), "")


class Notes(TimerBase):
    def note(self, action, when, now, enabled=True):
        self.sched.cancel_timers()
        self.timer(action, when, now=now)
        return self.sched.timers_public(now, enabled=enabled)[0]["note"]

    def test_on_timer(self):
        now = at(0, "21:00")
        self.assertEqual(self.note("on", at(1, "05:30"), now), "It keeps burning until you turn it off.")
        slot(self.db, "Morning", list(range(7)), "06:00", "08:00")
        self.assertEqual(self.note("on", at(1, "05:30"), now), "The schedule switches it off tomorrow at 08:00.")
        self.assertEqual(self.note("on", at(1, "07:00"), now), "The schedule switches it off tomorrow at 08:00.")
        self.assertEqual(self.note("on", at(1, "05:30"), now, enabled=False), "It keeps burning until you turn it off.")
        slot(self.db, "Day", list(range(7)), "08:00", "12:00")      # back to back: the chain ends at 12:00
        self.assertEqual(self.note("on", at(1, "07:00"), now), "The schedule switches it off tomorrow at 12:00.")
        self.timer("off", at(1, "07:30"), now=now)                    # the off timer says when it ends
        on = [t for t in self.sched.timers_public(now) if t["action"] == "on"][0]
        self.assertEqual(on["note"], "")

    def test_on_timer_far_from_a_slot(self):
        slot(self.db, "Evening", ["Mon"], "17:00", "22:00")
        self.assertEqual(self.note("on", at(1, "06:30"), at(0, "23:00")), "It keeps burning until you turn it off.")
        self.assertEqual(self.note("on", at(0, "06:30"), at(0, "05:00")), "The schedule switches it off at 22:00.")

    def test_off_timer(self):
        now = at(0, "20:00")
        self.assertEqual(self.note("off", at(0, "21:00"), now), "")
        slot(self.db, "Night", ["Mon"], "23:30", "23:59")
        self.assertEqual(self.note("off", at(0, "21:00"), now), "Slot 'Night' switches it on again at 23:30.")
        self.assertEqual(self.note("off", at(0, "20:00") + dt.timedelta(minutes=1), at(0, "19:00")), "")  # > 3 h
        self.assertEqual(self.note("off", at(0, "21:00"), now, enabled=False), "")
        slot(self.db, "Evening", ["Mon"], "17:00", "20:30")
        self.assertEqual(self.note("off", at(0, "21:00"), now),
                         "The schedule already switches it off at 20:30, before the timer.")
        # at the slot's own end minute the timer switches it off (it drops the slot's switch-off)
        self.assertEqual(self.note("off", at(0, "20:30"), now), "Slot 'Night' switches it on again at 23:30.")

    def test_overlapping_slot_that_resumes(self):
        slot(self.db, "Day", ["Mon"], "06:00", "20:00", power=2)
        slot(self.db, "Boost", ["Mon"], "07:00", "08:00", power=5)
        self.assertEqual(self.note("off", at(0, "07:30"), at(0, "07:10")), "Slot 'Day' switches it on again at 08:00.")

    def test_helpers(self):
        slot(self.db, "a", ["Mon"], "06:00", "08:00")
        slot(self.db, "b", ["Mon"], "08:00", "10:00")
        entries = self.db.schedule_entries()
        self.assertEqual(chain_end(entries, at(0, "07:00"), at(1, "00:00")), at(0, "10:00"))
        self.assertIsNone(chain_end(entries, at(0, "07:00"), at(0, "09:00")))
        self.assertIsNone(chain_end(entries, at(0, "05:00"), at(1, "00:00")))
        occ, when = relight_after(entries, at(0, "05:00"), at(0, "09:00"))
        self.assertEqual((occ.name, when), ("a", at(0, "06:00")))
        occ, when = relight_after(entries, at(0, "07:00"), at(0, "09:00"))
        self.assertEqual((occ.name, when), ("b", at(0, "08:00")))
        self.assertIsNone(relight_after(entries, at(0, "08:30"), at(0, "12:00")))


@unittest.skipUnless(hasattr(time, "tzset") and os.path.exists("/usr/share/zoneinfo/Europe/Berlin"),
                     "needs time.tzset and the Europe/Berlin zone")
class DaylightSaving(TimerBase):
    def setUp(self):
        self.old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "Europe/Berlin"
        time.tzset()
        super().setUp()

    def tearDown(self):
        if self.old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self.old_tz
        time.tzset()

    def test_in_two_hours_is_two_real_hours(self):
        now = dt.datetime(2026, 10, 25, 1, 30)       # 03:00 summer time -> 02:00 winter time that night
        self.clock.now = now
        rec, _, _ = self.sched.set_timer("off", now.timestamp() + 7200, now=now)
        self.assertEqual(rec["due_ts"] - now.timestamp(), 7200)
        pub = self.sched.timers_public(now)[0]
        self.assertEqual((pub["time"], pub["when"]), ("02:30", "at 02:30"))
        self.stove.state["STATUS"] = 6
        self.tick(dt.datetime(2026, 10, 25, 2, 30))   # the first 02:30 (summer time): an hour early
        self.assertEqual(self.cmds(), [])
        self.tick(dt.datetime.fromtimestamp(rec["due_ts"]))
        self.assertEqual(self.cmds(), [("off", None)])

    def test_at_in_the_spring_gap_is_the_hour_after(self):
        now = dt.datetime(2027, 3, 28, 1, 0)         # 02:00 -> 03:00 that night
        self.clock.now = now
        for due in (timespec.next_at(2, 30, now), dt.datetime(2027, 3, 28, 2, 30)):
            self.sched.cancel_timers()
            rec, _, _ = self.sched.set_timer("on", due.timestamp(), now=now)
            self.assertEqual(rec["due_ts"] - now.timestamp(), 5400)
            pub = self.sched.timers_public(now)[0]
            self.assertEqual((pub["time"], pub["when"], pub["at_iso"]), ("03:30", "at 03:30", "2027-03-28T03:30"))
            self.assertEqual(Scheduler._timer_label(rec), "On timer of Sun 03:30 (set by unknown)")


if __name__ == "__main__":
    unittest.main()
