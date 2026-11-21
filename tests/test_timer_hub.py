"""The one-off timers through the hub's RPC: timer.set, timer.cancel, the events and the pushes."""

import datetime as dt
import os
import time
import unittest

from helpers import Clock, FakeStove, box_unreachable, make_config, temp_db

from stovemaster.api import CLOCK_NOT_SET, Client, Hub
from stovemaster.scheduler import Scheduler, validate_entry

SAT = dt.datetime(2026, 11, 21, 21, 0)          # a Saturday, 21:00


def ts(day_offset, hhmm):
    h, m = map(int, hhmm.split(":"))
    return dt.datetime.combine(SAT.date() + dt.timedelta(days=day_offset), dt.time(h, m)).timestamp()


class Recorder:
    """A Client whose messages are collected."""

    def __init__(self, via="lan", who="192.168.1.20"):
        self.got = []
        self.client = Client(via, who, self.got.append, ip=who)

    def events(self, name):
        return [m["d"] for m in self.got if m.get("ev") == name]


class TimerBase(unittest.TestCase):
    def setUp(self):
        self.db = temp_db()
        self.cfg = make_config(scheduler_off_grace_minutes="120", scheduler_start_wait_minutes="30")
        self.stove = FakeStove()
        self.clock = Clock(SAT)
        self.sched = Scheduler(self.db, self.stove, self.cfg, clock=self.clock)
        self.hub = Hub(self.cfg, self.db, self.stove, self.sched)
        self.pushes = []
        self.hub.notify = lambda category, title, body, tag=None: self.pushes.append((category, title, body, tag))
        self.rec = Recorder()
        self.hub.attach(self.rec.client)

    def call(self, method, params=None, client=None):
        reply = self.hub.handle(client or self.rec.client, {"id": 1, "m": method, "p": params or {}})
        if "e" in reply:
            return reply["code"], reply["e"]
        return 200, reply["r"]

    def tick(self, when):
        self.clock.now = when
        self.sched.tick(when)

    def slot(self, name, start, end, **kw):
        entry = dict({"name": name, "days": [5, 6], "start": start, "end": end, "power": 3, "fan": 7,
                      "setpoint": 21.0}, **kw)
        return self.db.schedule_save(validate_entry(entry), by="test")


class TimerRpc(TimerBase):
    def test_set_and_cancel_at_home_online_and_by_api(self):
        status, body = self.call("timer.set", {"action": "off", "in": 120})
        self.assertEqual(status, 200, body)
        t = body["timers_set"][0]
        self.assertEqual((t["action"], t["at"], t["time"], t["when"], t["by"], t["via"], t["phase"]),
                         ("off", int(ts(0, "23:00")), "23:00", "at 23:00", "192.168.1.20", "lan", "waiting"))
        self.assertEqual(body["timers_replaced"], [])
        self.assertEqual([x["id"] for x in body["scheduler"]["timers"]], [t["id"]])
        ev = self.db.events(1)[0]
        self.assertEqual((ev["action"], ev["detail"], ev["actor"], ev["via"]),
                         ("timer set", "off at 23:00", "192.168.1.20", "lan"))
        # every open app sees it at once: the status and the schedule
        self.assertEqual(self.rec.events("status")[-1]["scheduler"]["timers"][0]["id"], t["id"])
        self.assertEqual(self.rec.events("schedule")[-1]["info"]["timers"][0]["id"], t["id"])
        self.assertEqual(self.call("schedule.get")[1]["info"]["timers"][0]["time"], "23:00")
        self.assertEqual(self.call("status.get")[1]["scheduler"]["timers"][0]["time"], "23:00")

        remote = Recorder("remote", "ana").client
        status, body = self.call("timer.set", {"action": "on", "at": "06:30", "setpoint": 22}, client=remote)
        self.assertEqual(status, 200, body)
        t = body["timers_set"][0]
        self.assertEqual((t["when"], t["setpoint"], t["by"], t["via"]), ("tomorrow at 06:30", 22.0, "ana", "remote"))
        ev = self.db.events(1)[0]
        self.assertEqual((ev["action"], ev["detail"], ev["actor"], ev["via"]),
                         ("timer set", "on tomorrow at 06:30, 22 °C", "ana", "remote"))

        api = Client("api", "API (192.168.1.30)", lambda m: None, ip="192.168.1.30")
        status, body = self.call("timer.cancel", {"action": "off"}, client=api)
        self.assertEqual(status, 200, body)
        self.assertEqual([x["action"] for x in body["timers_cancelled"]], ["off"])
        self.assertEqual([x["action"] for x in body["scheduler"]["timers"]], ["on"])
        ev = self.db.events(1)[0]
        self.assertEqual((ev["action"], ev["detail"], ev["actor"], ev["via"]),
                         ("timer cancelled", "off at 23:00", "API (192.168.1.30)", "api"))
        status, body = self.call("timer.cancel", {"id": t["id"]})
        self.assertEqual(([x["id"] for x in body["timers_cancelled"]], body["scheduler"]["timers"]), ([t["id"]], []))
        self.assertEqual(self.rec.events("status")[-1]["scheduler"]["timers"], [])
        self.assertEqual(self.stove.commands, [])                  # nothing is switched now

    def test_bad_values_are_400(self):
        bad = [{"action": "maybe", "in": 10}, {"in": 10}, {"action": "on"}, {"action": "on", "in": 10, "at": "06:30"},
               {"action": "on", "in": True}, {"action": "on", "in": 0}, {"action": "on", "in": 1441},
               {"action": "on", "in": 1.5}, {"action": "on", "in": "10"}, {"action": "on", "at": "25:00"},
               {"action": "on", "at": 6}, {"action": "on", "at": "6"}, {"action": "on", "at": "tomorrow"},
               {"action": "on", "at": "2026-13-01T06:30"}, {"action": "on", "in": 10, "setpoint": 80},
               {"action": "on", "in": 10, "power": 9}, {"action": "off", "in": 10, "setpoint": 21},
               {"action": "on", "in": 10, "for": 0}, {"action": "on", "in": 10, "for": 1441},
               {"action": "on", "in": 10, "for": True}, {"action": "on", "at": "2026-11-28T20:00", "for": 120},
               {"action": "on", "at": "2026-11-21T20:00"}, {"action": "on", "at": "2026-11-29T06:30"}]
        for p in bad:
            self.assertEqual(self.call("timer.set", p)[0], 400, p)
        self.assertEqual(self.call("timer.set", {"action": "on", "in": 10, "for": 1441})[1],
                         "for must be a whole number of minutes, 1 to 1440")
        self.assertEqual(self.call("timer.set", {"action": "on", "at": "6"})[1], "at must be HH:MM or YYYY-MM-DDTHH:MM")
        self.assertEqual(self.call("timer.set", {"action": "on", "at": "2026-11-28T20:00", "for": 120})[1],
                         "A timer can be at most 7 days ahead.")
        for p in ({"id": True}, {"id": "3"}, {"id": 1.0}, {"action": "x"}):
            self.assertEqual(self.call("timer.cancel", p)[0], 400, p)
        self.assertEqual(self.sched.timers, [])                    # nothing was set by any of them
        self.assertEqual(self.db.events(), [])
        # an on and an off timer at the same minute
        self.call("timer.set", {"action": "off", "at": "23:00"})
        status, error = self.call("timer.set", {"action": "on", "in": 120})
        self.assertEqual((status, error), (400, "There is already a timer that switches the stove off at 23:00."))

    def test_check_only_checks(self):
        self.assertEqual(self.call("timer.set", {"action": "off", "in": 30, "check": True}), (200, {}))
        for check in (1, "true", "yes", 0):                      # never a real timer for these
            self.assertEqual(self.call("timer.set", {"action": "off", "in": 30, "check": check}),
                             (400, "check must be true or false"), check)
        self.assertEqual(self.sched.timers, [])
        self.assertEqual(self.db.events(), [])
        self.assertEqual(self.call("timer.set", {"action": "off", "in": 30, "check": False})[0], 200)
        self.assertEqual(len(self.sched.timers), 1)

    def test_at_takes_hh_mm_and_a_date(self):
        status, body = self.call("timer.set", {"action": "off", "at": "21:00"})   # now: the next one is tomorrow
        self.assertEqual(body["timers_set"][0]["at"], int(ts(1, "21:00")))
        status, body = self.call("timer.set", {"action": "on", "at": "2026-11-23T06:30", "power": 4, "fan": 7})
        t = body["timers_set"][0]
        self.assertEqual((t["at"], t["when"], t["power"], t["fan"], t["fan_text"]),
                         (int(ts(2, "06:30")), "on Mon at 06:30", 4, 7, "Auto"))
        self.assertEqual(self.db.events(1)[0]["detail"], "on Mon at 06:30, power 4, fan Auto")

    def test_activity_never_says_on_on(self):
        # "on Tue at 06:30", as the app's timerWhen; an off timer keeps its "on": "off on Tue at 06:30"
        self.call("timer.set", {"action": "on", "at": "2026-11-24T06:30", "setpoint": 22})
        self.call("timer.set", {"action": "off", "at": "2026-11-24T08:30"})
        self.assertEqual([e["detail"] for e in self.db.events(2)], ["off on Tue at 08:30", "on Tue at 06:30, 22 °C"])
        self.call("timer.set", {"action": "on", "at": "2026-11-28T21:00"})
        self.assertEqual(self.db.events(1)[0]["detail"], "on Sat 28 Nov at 21:00, instead of Tue 06:30")
        self.call("timer.cancel", {"action": "all"})
        self.assertEqual(sorted(e["detail"] for e in self.db.events(2) if e["action"] == "timer cancelled"),
                         ["off on Tue at 08:30", "on Sat 28 Nov at 21:00"])
        # today and tomorrow as before
        self.call("timer.set", {"action": "on", "at": "23:00"})
        self.call("timer.set", {"action": "off", "at": "06:30"})
        self.assertEqual([e["detail"] for e in self.db.events(2)], ["off tomorrow at 06:30", "on at 23:00"])
        self.call("timer.cancel", {"action": "on"})
        ev = self.db.events(1)[0]
        self.assertEqual((ev["action"], ev["detail"]), ("timer cancelled", "on at 23:00"))

    def test_clock_not_set_is_409(self):
        self.call("timer.set", {"action": "off", "in": 30})
        self.sched.clock_ok = False
        self.assertEqual(self.call("timer.set", {"action": "on", "in": 30}), (409, CLOCK_NOT_SET))
        self.assertEqual(self.call("timer.set", {"action": "maybe"})[0], 400)
        status, body = self.call("timer.cancel")                      # cancelling still works
        self.assertEqual((status, len(body["timers_cancelled"])), (200, 1))

    def test_cancel_is_idempotent(self):
        status, body = self.call("timer.set", {"action": "off", "in": 30})
        tid = body["timers_set"][0]["id"]
        self.assertEqual(len(self.call("timer.cancel", {"id": tid})[1]["timers_cancelled"]), 1)
        events = len(self.db.events())
        for p in ({"id": tid}, {"id": 999}, {"action": "on"}, {"action": "all"}, {}):
            status, body = self.call("timer.cancel", p)
            self.assertEqual((status, body["timers_cancelled"]), (200, []), p)
            self.assertIn("scheduler", body)
        self.assertEqual(len(self.db.events()), events)                # no Activity entry for nothing

    def test_cancel_by_kind_and_all(self):
        self.call("timer.set", {"action": "off", "in": 30})
        self.call("timer.set", {"action": "on", "at": "06:30"})
        self.assertEqual([t["action"] for t in self.call("timer.cancel", {"action": "on"})[1]["timers_cancelled"]],
                         ["on"])
        self.call("timer.set", {"action": "on", "at": "06:30"})
        status, body = self.call("timer.cancel", {"action": "all"})
        self.assertEqual(sorted(t["action"] for t in body["timers_cancelled"]), ["off", "on"])
        self.assertEqual([e["action"] for e in self.db.events(2)], ["timer cancelled", "timer cancelled"])

    def test_for_sets_the_pair(self):
        status, body = self.call("timer.set", {"action": "on", "at": "06:30", "for": 120, "setpoint": 22.5})
        self.assertEqual(status, 200, body)
        self.assertEqual([(t["action"], t["when"], t["setpoint"]) for t in body["timers_set"]],
                         [("on", "tomorrow at 06:30", 22.5), ("off", "tomorrow at 08:30", None)])
        self.assertEqual([e["detail"] for e in self.db.events(2)],
                         ["off tomorrow at 08:30", "on tomorrow at 06:30, 22.5 °C"])
        self.assertEqual(body["timers_set"][0]["note"], "")             # the off timer ends it
        # "off for an hour": an on timer only (the switch-off now is a stove.action of its own)
        status, body = self.call("timer.set", {"action": "off", "in": 1, "for": 60})
        self.assertEqual([(t["action"], t["time"]) for t in body["timers_set"]], [("off", "21:01"), ("on", "22:01")])
        self.assertEqual([t["action"] for t in body["timers_replaced"]], ["off", "on"])
        self.assertEqual(self.stove.commands, [])

    def test_replace_reports_instead(self):
        self.call("timer.set", {"action": "off", "at": "23:00"})
        status, body = self.call("timer.set", {"action": "off", "in": 150})
        self.assertEqual((body["timers_set"][0]["time"], body["timers_replaced"][0]["time"]), ("23:30", "23:00"))
        self.assertEqual(self.db.events(1)[0]["detail"], "off at 23:30, instead of 23:00")
        self.assertEqual([t["time"] for t in body["scheduler"]["timers"]], ["23:30"])
        # the same request again changes nothing and writes nothing
        events = len(self.db.events())
        status, body = self.call("timer.set", {"action": "off", "at": "23:30"})
        self.assertEqual((status, body["timers_set"][0]["time"], body["timers_replaced"]), (200, "23:30", []))
        self.assertEqual(len(self.db.events()), events)
        # new settings at the same minute: replaced, without "instead of"
        self.call("timer.set", {"action": "on", "at": "06:30"})
        status, body = self.call("timer.set", {"action": "on", "at": "06:30", "setpoint": 23})
        self.assertEqual(len(body["timers_replaced"]), 1)
        self.assertEqual(self.db.events(1)[0]["detail"], "on tomorrow at 06:30, 23 °C")

    def test_the_status_has_the_timers_when_the_box_is_down(self):
        self.call("timer.set", {"action": "off", "in": 60})
        self.stove.fail = box_unreachable()
        status, body = self.call("status.get")
        self.assertIn("timed out", body["error"])
        self.assertEqual([t["time"] for t in body["scheduler"]["timers"]], ["22:00"])
        self.hub._last_status = None                               # no reading yet: the set still answers
        status, body = self.call("timer.set", {"action": "on", "at": "06:30"})
        self.assertEqual(status, 200, body)
        self.assertEqual(len(body["scheduler"]["timers"]), 2)

    def test_notes(self):
        status, body = self.call("timer.set", {"action": "on", "at": "06:30"})
        self.assertEqual(body["timers_set"][0]["note"], "It keeps burning until you turn it off.")
        self.slot("Morning", "07:00", "08:00")
        status, body = self.call("timer.set", {"action": "on", "at": "06:30", "setpoint": 22})
        self.assertEqual(body["timers_set"][0]["note"], "The schedule switches it off tomorrow at 08:00.")
        self.slot("Night", "23:30", "23:59")
        status, body = self.call("timer.set", {"action": "off", "at": "23:00"})
        self.assertEqual(body["timers_set"][0]["note"], "Slot 'Night' switches it on again at 23:30.")

    def test_schedule_uses_the_hubs_clock(self):
        self.assertEqual(self.call("schedule.get")[1]["hub_time"], "Sat 21:00")


@unittest.skipUnless(hasattr(time, "tzset") and os.path.exists("/usr/share/zoneinfo/Europe/Berlin"),
                     "needs time.tzset and the Europe/Berlin zone")
class HubClockOffsets(unittest.TestCase):
    """schedule.get tells the web app the hub's UTC offset and its changes, for the timer hints on the
    nights the clocks change."""
    def setUp(self):
        self.old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "Europe/Berlin"
        time.tzset()

    def tearDown(self):
        if self.old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self.old_tz
        time.tzset()

    def schedule(self, now):
        db, stove = temp_db(), FakeStove()
        sched = Scheduler(db, stove, make_config(), clock=Clock(now))
        return Hub(make_config(), db, stove, sched).schedule()

    def test_the_offsets(self):
        back = dt.datetime(2026, 10, 24, 21, 36)              # 03:00 summer time -> 02:00 that night
        s = self.schedule(back)
        self.assertEqual((s["hub_ts"], s["utc_offset"]), (back.timestamp(), 120))
        self.assertEqual(s["utc_changes"], [[int(dt.datetime(2026, 10, 25, 1, 0, tzinfo=dt.timezone.utc).timestamp()), 60]])
        s = self.schedule(dt.datetime(2027, 3, 27, 21, 0))       # 02:00 -> 03:00 that night
        self.assertEqual((s["utc_offset"], s["utc_changes"]),
                         (60, [[int(dt.datetime(2027, 3, 28, 1, 0, tzinfo=dt.timezone.utc).timestamp()), 120]]))
        s = self.schedule(dt.datetime(2026, 11, 21, 21, 0))      # no change in the next 8 days
        self.assertEqual((s["utc_offset"], s["utc_changes"]), (60, []))


class TimerFires(TimerBase):
    """The scheduler runs the timer; the hub tells the apps and the phones."""

    def test_a_firing_pushes_schedule_and_updates_every_screen(self):
        self.stove.state["STATUS"] = 6                             # burning
        self.call("timer.set", {"action": "off", "in": 1})
        statuses, schedules = len(self.rec.events("status")), len(self.rec.events("schedule"))
        self.tick(SAT + dt.timedelta(minutes=1))
        self.assertEqual(self.stove.commands, [("off", None)])
        self.assertEqual(len(self.pushes), 1)
        category, title, body, tag = self.pushes[0]
        self.assertEqual((category, title, tag), ("schedule", "Timer: stove off", "timer"))
        self.assertIn("Off timer of Sat 21:01 (set by 192.168.1.20 at home)", body)
        self.assertEqual(self.sched.timers, [])
        # on_change: the screens learn at once that the timer is gone
        self.assertGreater(len(self.rec.events("status")), statuses)
        self.assertGreater(len(self.rec.events("schedule")), schedules)
        self.assertEqual(self.rec.events("status")[-1]["scheduler"]["timers"], [])
        self.assertEqual(self.rec.events("activity")[-1]["action"], "timer off")

    def test_an_on_timer_pushes_once_it_burns(self):
        self.call("timer.set", {"action": "on", "in": 1, "setpoint": 22})
        self.tick(SAT + dt.timedelta(minutes=1))
        self.assertEqual(self.stove.commands, [("on", None), ("setpoint", 22.0)])
        self.assertEqual(self.pushes, [])                          # not before the stove confirms it
        self.tick(SAT + dt.timedelta(minutes=2))
        self.assertEqual([(p[0], p[1], p[3]) for p in self.pushes], [("schedule", "Timer: stove on", "timer")])

    def test_already_off_does_not_push(self):
        self.call("timer.set", {"action": "off", "in": 1})
        self.tick(SAT + dt.timedelta(minutes=1))
        self.assertEqual((self.stove.commands, self.pushes), ([], []))
        self.assertEqual(self.db.events(1)[0]["action"], "timer")
        self.assertEqual(self.sched.timers, [])

    def test_a_failure_pushes_problems(self):
        self.call("timer.set", {"action": "on", "in": 1})
        self.stove.fail = box_unreachable()
        self.tick(SAT + dt.timedelta(minutes=1))
        self.assertEqual(self.pushes, [])                          # it retries first
        self.tick(SAT + dt.timedelta(minutes=33))
        self.assertEqual([(p[0], p[1], p[3]) for p in self.pushes],
                         [("problems", "Stove timer: the stove could not be switched on", "schedule-problem")])
        self.assertEqual(self.sched.timers, [])
        self.assertEqual(self.rec.events("status")[-1]["scheduler"]["timers"], [])

    def test_a_command_by_hand_after_its_time_cancels_it(self):
        self.stove.state["STATUS"] = 10                            # cooling down: the on timer waits
        self.call("timer.set", {"action": "on", "in": 1})
        self.tick(SAT + dt.timedelta(minutes=1))
        self.assertEqual(len(self.sched.timers), 1)
        self.clock.now = SAT + dt.timedelta(minutes=2)
        self.call("stove.action", {"action": "off"})
        self.tick(SAT + dt.timedelta(minutes=2, seconds=5))
        self.assertEqual(self.sched.timers, [])
        self.assertEqual(self.stove.commands, [("off", None)])     # only the one by hand
        self.assertEqual(self.rec.events("status")[-1]["scheduler"]["timers"], [])


if __name__ == "__main__":
    unittest.main()
