"""The local API: /api/state and /api/control?token=... (Siri Shortcuts, scripts)."""

import datetime as dt
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

from helpers import Clock, FakeStove, make_config, temp_db

from stovemaster import lan, urlapi
from stovemaster.api import CLOCK_NOT_SET, Client, Hub
from stovemaster.scheduler import Scheduler, validate_entry

NOW = dt.datetime(2026, 11, 21, 21, 0)          # a Saturday, 21:00


def ts(day_offset, hhmm):
    h, m = map(int, hhmm.split(":"))
    return dt.datetime.combine(NOW.date() + dt.timedelta(days=day_offset), dt.time(h, m)).timestamp()


def pub(action, hhmm, day=0, **kw):
    """A timer as the hub answers it (the fields the sentences use)."""
    return dict({"id": 1, "action": action, "at": int(ts(day, hhmm)), "phase": "waiting", "error": "", "note": "",
                 "setpoint": None, "power": None, "fan": None}, **kw)


class Parsing(unittest.TestCase):
    def test_commands_in_a_safe_order(self):
        self.assertEqual(urlapi.parse_commands({"state": "on", "temp": "23,5", "fan": "auto", "level": "4"}),
                         [("setpoint", "23.5"), ("power", "4"), ("fan", 7), ("on", None)])
        self.assertEqual(urlapi.parse_commands({"power": "OFF"}), [("off", None)])
        self.assertEqual(urlapi.parse_commands({"power": "2"}), [("power", "2")])
        self.assertEqual(urlapi.parse_commands({"setpoint": "21", "key": "x", "format": "text"}), [("setpoint", "21")])

    def test_mistakes_are_explained(self):
        for params in ({}, {"key": "x"}, {"state": "maybe"}, {"tmp": "22"}):
            with self.assertRaises(urlapi.APIError):
                urlapi.parse_commands(params)

    def test_sentences(self):
        probes = {"room": "T1"}
        self.assertEqual(urlapi.describe_state({"phase": "off", "temps": {"T1": 19.5}, "setpoint": 21.0}, probes),
                         "The stove is off. Room 19.5 degrees, target 21.")
        self.assertIn("level 3, fan auto", urlapi.describe_state(
            {"phase": "running", "status_text": "BURNING", "power": 3, "fan": 7, "temps": {}}, probes, "Kamin"))
        self.assertEqual(urlapi.describe_done([("setpoint", "22.5"), ("on", None)]),
                         "OK, target 22.5 degrees, switching on.")

    def test_timer_params(self):
        cases = [
            ({"state": "off", "in": "2h"}, [("timer", {"action": "off", "in": 120})]),
            ({"power": "on", "in": "1h30", "token": "x", "format": "text"}, [("timer", {"action": "on", "in": 90})]),
            ({"state": "on", "at": "06:30", "temp": "22"},
             [("timer", {"action": "on", "at": "2026-11-22T06:30", "setpoint": "22"})]),
            ({"state": "on", "at": "6:30 PM", "level": "3", "fan": "auto"},
             [("timer", {"action": "on", "at": "2026-11-22T18:30", "power": "3", "fan": 7})]),
            ({"state": "on", "at": "2026-11-23T06:30"}, [("timer", {"action": "on", "at": "2026-11-23T06:30"})]),
            ({"state": "on", "for": "2h"}, [("on", None), ("timer", {"action": "off", "in": 120})]),
            ({"state": "on", "temp": "22", "for": "90"},
             [("setpoint", "22"), ("on", None), ("timer", {"action": "off", "in": 90})]),
            ({"state": "off", "for": "1h"}, [("off", None), ("timer", {"action": "on", "in": 60})]),
            ({"state": "on", "at": "06:30", "for": "2h"},
             [("timer", {"action": "on", "at": "2026-11-22T06:30", "for": 120})]),
            ({"state": "on", "in": "30", "for": "2h", "temp": "21,5"},
             [("timer", {"action": "on", "in": 30, "setpoint": "21.5", "for": 120})]),
            ({"cancel": "off"}, [("cancel", "off")]),
            ({"cancel": "ON"}, [("cancel", "on")]),
            ({"cancel": "all"}, [("cancel", "all")]),
            ({"cancel": "timers"}, [("cancel", "all")]),
            ({"cancel": "1"}, [("cancel", "all")]),
            ({"cancel": "all", "state": "off", "in": "30"}, [("cancel", "all"), ("timer", {"action": "off", "in": 30})]),
            ({"cancel": "on", "state": "on", "temp": "22"}, [("cancel", "on"), ("setpoint", "22"), ("on", None)]),
            ({"state": "off", "temp": "22"}, [("setpoint", "22"), ("off", None)]),        # as it always was
        ]
        for params, commands in cases:
            self.assertEqual(urlapi.parse_commands(params, NOW), commands, params)
        utc = dt.datetime(2026, 11, 22, 5, 30, tzinfo=dt.timezone.utc).astimezone().replace(tzinfo=None)
        self.assertEqual(urlapi.parse_commands({"state": "on", "at": "2026-11-22T05:30Z"}, NOW),
                         [("timer", {"action": "on", "at": utc.strftime("%Y-%m-%dT%H:%M")})])

    def test_timer_mistakes_are_explained(self):
        cases = [
            ({"state": "off", "in": ""}, "in is empty: give a duration such as 90 (minutes), 2h or 1h30"),
            ({"state": "on", "at": " "}, "at is empty: give a time such as 06:30"),
            ({"state": "on", "for": ""}, "for is empty: give a duration such as 2h"),
            ({"cancel": ""}, "cancel is empty: give on, off or all"),
            ({"cancel": "maybe"}, "cancel must be on, off or all"),
            ({"state": "maybe", "in": "2h"}, "state must be on or off"),
            ({"in": "2h"}, "in, at and for need state=on or state=off"),
            ({"temp": "22", "for": "2h"}, "in, at and for need state=on or state=off"),
            ({"state": "on", "in": "2h", "at": "06:30"}, "use in or at, not both"),
            ({"state": "off", "in": "2h", "temp": "22"},
             "temp, level and fan go with state=on, not with a timer that switches off"),
            ({"state": "off", "for": "2h", "fan": "3"},
             "temp, level and fan go with state=on, not with a timer that switches off"),
            ({"state": "off", "in": "1.5"}, "in must be whole minutes (90) or hours with h (1.5h)"),
            ({"state": "off", "in": "soon"}, "in must be a duration like 90 (minutes), 2h, 1h30 or 1:30"),
            ({"state": "off", "in": "1441"}, "in must be 1 minute to 24 hours"),
            ({"state": "on", "for": "0"}, "for must be 1 minute to 24 hours"),
            ({"state": "on", "at": "2026-11-21T20:00"}, "at: that time has passed"),
            ({"state": "on", "at": "2026-12-01T06:30"}, "at: a timer can be at most 7 days ahead"),
            ({"state": "on", "at": "25:00"}, "at must be a time like 06:30, 6:30 pm or 2026-11-22T06:30"),
            ({"tmp": "3"}, "unknown parameter 'tmp' (use state, temp, level, fan, in, at, for, cancel)"),
            ({}, "nothing to do: give state, temp, level, fan or cancel"),
        ]
        for params, error in cases:
            with self.assertRaises(urlapi.APIError, msg=params) as e:
                urlapi.parse_commands(params, NOW)
            self.assertEqual((e.exception.status, str(e.exception)), (400, error), params)
        with self.assertRaises(urlapi.APIError) as e:
            urlapi.parse_commands({"state": "on", "at": "nov 22, 2026 at 6:30 am"}, NOW)
        self.assertIn("Format Date", str(e.exception))

    def test_blank_timer_params_are_kept(self):
        # an empty Siri answer: "state=off&in=" must be refused, not switch off now
        self.assertEqual(urlapi.query("/api/control?state=off&in="), {"state": "off", "in": ""})
        self.assertEqual(urlapi.query("/api/control?fan=&state=on&token="), {"state": "on"})     # as before
        self.assertEqual(urlapi.query("/api/control", b"state=on&at=&temp=", "application/x-www-form-urlencoded"),
                         {"state": "on", "at": ""})
        self.assertEqual(urlapi.query("/api/control?cancel=&For="), {"cancel": "", "For": ""})

    def test_timer_sentences(self):
        def said(commands, results, now=NOW):
            return urlapi.describe_done(commands, results, now)

        off, on = ("timer", {"action": "off", "in": 120}), ("timer", {"action": "on", "at": "x"})
        self.assertEqual(said([off], [{"timers_set": [pub("off", "23:00")], "timers_replaced": []}]),
                         "OK, switching off at 23:00, in 2 hours.")
        self.assertEqual(said([on], [{"timers_set": [pub("on", "06:30", 1, setpoint=22.0,
                                                         note="It keeps burning until you turn it off.")]}]),
                         "OK, switching on tomorrow at 06:30, in 9 hours 30 minutes, with target 22 degrees. "
                         "It keeps burning until you turn it off.")
        self.assertEqual(said([("on", None), off], [None, {"timers_set": [pub("off", "23:00")]}]),
                         "OK, switching on, and off again at 23:00, in 2 hours.")
        self.assertEqual(said([("setpoint", "22"), ("on", None), off], [None, None, {"timers_set": [pub("off", "23:00")]}]),
                         "OK, target 22 degrees, switching on, and off again at 23:00, in 2 hours.")
        self.assertEqual(said([on], [{"timers_set": [pub("on", "06:30", 1), pub("off", "08:30", 1)]}]),
                         "OK, switching on tomorrow at 06:30, in 9 hours 30 minutes, and off again tomorrow at 08:30.")
        self.assertEqual(said([on], [{"timers_set": [pub("on", "06:30", 2, setpoint=21.5, power=3, fan=7)]}]),
                         "OK, switching on at 06:30 on Monday, in 1 day 9 hours, with target 21.5 degrees, "
                         "level 3, fan auto.")
        self.assertEqual(said([off], [{"timers_set": [pub("off", "23:30")], "timers_replaced": [pub("off", "23:00")]}]),
                         "OK, switching off at 23:30, in 2 hours 30 minutes, instead of 23:00.")
        self.assertEqual(said([off], [{"timers_set": [pub("off", "23:30")], "timers_replaced": [pub("off", "01:00", 1)]}]),
                         "OK, switching off at 23:30, in 2 hours 30 minutes, instead of tomorrow at 01:00.")
        self.assertEqual(said([on], [{"timers_set": [pub("on", "06:30", 1)],               # new settings, same minute
                                      "timers_replaced": [pub("on", "06:30", 1, setpoint=20.0)]}]),
                         "OK, switching on tomorrow at 06:30, in 9 hours 30 minutes.")
        self.assertEqual(said([on], [{"timers_set": [pub("on", "07:00", 1, note="The schedule switches it off "
                                                                                 "tomorrow at 08:00.")]}]),
                         "OK, switching on tomorrow at 07:00, in 10 hours. The schedule switches it off tomorrow at 08:00.")
        # cancel
        self.assertEqual(said([("cancel", "off")], [{"timers_cancelled": [pub("off", "23:30")]}]),
                         "OK, the timer to switch off at 23:30 is cancelled.")
        self.assertEqual(said([("cancel", "off")], [{"timers_cancelled": []}]), "OK, there was no off timer.")
        self.assertEqual(said([("cancel", "on")], [{"timers_cancelled": []}]), "OK, there was no on timer.")
        self.assertEqual(said([("cancel", "all")], [{"timers_cancelled": []}]), "OK, there was no timer.")
        self.assertEqual(said([("cancel", "all")], [{"timers_cancelled": [pub("off", "23:30"), pub("on", "06:30", 1)]}]),
                         "OK, both timers are cancelled.")
        self.assertEqual(said([("cancel", "all"), off], [{"timers_cancelled": []}, {"timers_set": [pub("off", "23:00")]}]),
                         "OK, there was no timer, switching off at 23:00, in 2 hours.")
        # the stove commands alone: as they always were
        self.assertEqual(said([("setpoint", "22.5"), ("fan", 7), ("on", None)], [None, None, None]),
                         "OK, target 22.5 degrees, fan auto, switching on.")

    def test_timers_are_said_in_the_order_they_come(self):
        # "turn off at 11 and turn on at 6:30": voice puts the on timer first, the answer the off timer
        on, off = ("timer", {"action": "on", "at": "x"}), ("timer", {"action": "off", "at": "x"})
        keeps = "It keeps burning until you turn it off."
        self.assertEqual(urlapi.describe_done([on, off], [{"timers_set": [pub("on", "06:30", 1, note=keeps)]},
                                                          {"timers_set": [pub("off", "23:00")]}], NOW),
                         "OK, switching off at 23:00, in 2 hours, and on again tomorrow at 06:30. " + keeps)
        self.assertEqual(urlapi.describe_done([on, off], [{"timers_set": [pub("on", "06:30", 1)]},
                                                          {"timers_set": [pub("off", "08:30", 1)]}], NOW),
                         "OK, switching on tomorrow at 06:30, in 9 hours 30 minutes, and off again tomorrow at 08:30.")

    def test_a_timer_days_ahead_says_the_time_before_the_day(self):
        # never "switching on on Monday": the time comes first, the day after it, in full
        def said(commands, results):
            return urlapi.describe_done(commands, results, NOW)

        on, off = ("timer", {"action": "on", "at": "x"}), ("timer", {"action": "off", "at": "x"})
        self.assertEqual(said([on], [{"timers_set": [pub("on", "06:30", 2), pub("off", "08:30", 2)]}]),
                         "OK, switching on at 06:30 on Monday, in 1 day 9 hours, and off again at 08:30 on Monday.")
        self.assertEqual(said([off], [{"timers_set": [pub("off", "21:00", 7)]}]),
                         "OK, switching off at 21:00 on Saturday 28 November, in 7 days.")
        self.assertEqual(said([on], [{"timers_set": [pub("on", "21:00", 6), pub("off", "21:00", 7)]}]),
                         "OK, switching on at 21:00 on Friday, in 6 days, and off again at 21:00 on Saturday "
                         "28 November.")
        self.assertEqual(said([("off", None), ("timer", {"action": "on", "in": 60})],
                              [None, {"timers_set": [pub("on", "22:00")]}]),
                         "OK, switching off, and on again at 22:00, in 1 hour.")
        self.assertEqual(said([("cancel", "on")], [{"timers_cancelled": [pub("on", "06:30", 3)]}]),
                         "OK, the timer to switch on at 06:30 on Tuesday is cancelled.")
        self.assertEqual(urlapi.describe_timers([pub("on", "06:30", 2), pub("off", "21:00", 7)], NOW, "Kamin"),
                         "Kamin switches on at 06:30 on Monday, in 1 day 9 hours, and switches off at 21:00 on "
                         "Saturday 28 November, in 7 days.")
        cancelled = {"timers_cancelled": [pub("on", "06:30", 2)]}
        self.assertEqual(urlapi.describe_failed([("cancel", "on")], [cancelled], NOW, "timed out", ("on", None)),
                         "The timer to switch on at 06:30 on Monday is cancelled, but switching on failed: timed out")

    def test_a_span_of_a_day_or_more_is_days_and_hours(self):
        self.assertEqual(urlapi.describe_timers([pub("off", "21:00", 1)], NOW),
                         "It switches off tomorrow at 21:00, in 1 day.")
        self.assertEqual(urlapi.describe_timers([pub("off", "20:59", 1)], NOW),
                         "It switches off tomorrow at 20:59, in 23 hours 59 minutes.")
        self.assertEqual(urlapi.describe_timers([pub("on", "06:30", 2)], NOW + dt.timedelta(minutes=2)),
                         "It switches on at 06:30 on Monday, in 1 day 9 hours.")
        self.assertEqual(urlapi.describe_done([("timer", {"action": "on", "at": "x"})],
                                              [{"timers_set": [pub("on", "23:00", 2)]}], NOW),
                         "OK, switching on at 23:00 on Monday, in 2 days 2 hours.")

    def test_instead_of_says_the_day_as_it_is_spoken(self):
        def instead(new, old):
            return urlapi.describe_done([("timer", {"action": new["action"], "at": "x"})],
                                        [{"timers_set": [new], "timers_replaced": [old]}], NOW)

        self.assertEqual(instead(pub("on", "23:30"), pub("on", "23:00")),
                         "OK, switching on at 23:30, in 2 hours 30 minutes, instead of 23:00.")
        self.assertEqual(instead(pub("on", "23:30"), pub("on", "06:30", 1)),
                         "OK, switching on at 23:30, in 2 hours 30 minutes, instead of tomorrow at 06:30.")
        self.assertEqual(instead(pub("on", "23:30"), pub("on", "06:30", 2)),
                         "OK, switching on at 23:30, in 2 hours 30 minutes, instead of 06:30 on Monday.")
        self.assertEqual(instead(pub("off", "06:30", 1), pub("off", "21:00", 7)),
                         "OK, switching off tomorrow at 06:30, in 9 hours 30 minutes, instead of 21:00 on Saturday "
                         "28 November.")
        self.assertEqual(instead(pub("on", "07:00", 3), pub("on", "06:30", 3)),
                         "OK, switching on at 07:00 on Tuesday, in 2 days 10 hours, instead of 06:30 on Tuesday.")

    def test_timers_in_the_state_sentence(self):
        now = NOW + dt.timedelta(minutes=2)
        self.assertEqual(urlapi.describe_timers([], now), "")
        self.assertEqual(urlapi.describe_timers(None, now), "")
        self.assertEqual(urlapi.describe_timers([pub("off", "23:00")], now), "It switches off at 23:00, in 1 hour 58 minutes.")
        self.assertEqual(urlapi.describe_timers([pub("on", "06:30", 1), pub("off", "08:30", 1)], now, "Kamin"),
                         "Kamin switches on tomorrow at 06:30, in 9 hours 28 minutes, and switches off tomorrow at "
                         "08:30, in 11 hours 28 minutes.")
        self.assertEqual(urlapi.describe_timers([pub("on", "21:00", phase="running",
                                                     error="waiting for the stove (Cooling down)")], now),
                         "It is switching on now: waiting for the stove (Cooling down).")
        self.assertEqual(urlapi.describe_timers([pub("off", "21:01")], now), "It is switching off now.")
        state = {"phase": "off", "temps": {"T1": 19.5}, "setpoint": 21.0, "scheduler": {"timers": [pub("on", "06:30", 1)]}}
        self.assertEqual(urlapi.describe_state(state, {"room": "T1"}, now=NOW),
                         "The stove is off. Room 19.5 degrees, target 21. It switches on tomorrow at 06:30, in 9 hours "
                         "30 minutes.")
        state = {"error": "timed out", "scheduler": {"timers": [pub("off", "23:00")]}}
        self.assertEqual(urlapi.describe_state(state, {}, "Kamin", NOW),
                         "Kamin cannot be reached: timed out. It switches off at 23:00, in 2 hours.")
        self.assertEqual(urlapi.describe_state({"error": "timed out", "scheduler": {"timers": []}}, {}),
                         "The stove cannot be reached: timed out.")


class Server(unittest.TestCase):
    LOCAL = "Lt0kenOfTheLocalApi_0123456789ab"

    @classmethod
    def setUpClass(cls):
        cls.db = temp_db()
        cls.token_file = os.path.join(tempfile.mkdtemp(prefix="stove-token-"), "local-api-token")
        with open(cls.token_file, "w") as f:
            f.write(cls.LOCAL + "\n")
        cfg = make_config(web_bind="127.0.0.1", web_port="0", mdns_name="stove", web_local_token_file=cls.token_file)
        cls.stove = FakeStove()
        cls.hub = Hub(cfg, cls.db, cls.stove, Scheduler(cls.db, cls.stove, cfg))
        cls.server = lan.LanServer(cls.hub, cfg)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.key = urlapi.api_token(cls.db)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def call(self, path, data=None, headers=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=headers or {})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=10) as r:
                return r.status, r.read().decode(), r.headers
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(), e.headers

    def test_state_needs_no_key(self):
        status, body, h = self.call("/api/state")
        self.assertEqual(status, 200)
        d = json.loads(body)
        self.assertEqual((d["ok"], d["state"]["setpoint"]), (True, self.stove.state["SETP"]))
        self.assertIn("degrees", d["say"])
        status, body, h = self.call("/api/state?format=text")
        self.assertTrue(h["Content-Type"].startswith("text/plain"))
        self.assertTrue(body.startswith("Stove is "), body)

    def test_control_with_the_key(self):
        self.stove.commands.clear()
        status, body, _ = self.call(f"/api/control?token={self.key}&state=on&temp=23.5&fan=3&format=text")
        self.assertEqual((status, body), (200, "OK, target 23.5 degrees, fan 3, switching on."))
        self.assertEqual(self.stove.commands, [("setpoint", 23.5), ("fan", 3), ("on", None)])
        ev = self.db.events(1)[0]
        self.assertEqual((ev["via"], ev["action"]), ("api", "on"))
        self.assertIn("API", ev["actor"])
        # POST with the key in a header works too (e.g. Home Assistant)
        status, body, _ = self.call("/api/control", data=b"state=off", headers={"X-Stove-Token": self.key})
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["done"], ["off"])
        status, body, _ = self.call("/api/control", data=json.dumps({"temp": 21}).encode(),
                                    headers={"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"})
        self.assertEqual(json.loads(body)["state"]["setpoint"], 21.0)

    def test_a_sentence(self):
        self.stove.commands.clear()
        text = urllib.parse.quote("Turn on the stove and set the temperature to 23 degrees.")
        status, body, _ = self.call(f"/api/command?token={self.key}&format=text&text={text}")
        self.assertEqual((status, body), (200, "OK, target 23 degrees, switching on."))
        self.assertEqual(self.stove.commands, [("setpoint", 23.0), ("on", None)])
        # as the Siri shortcut sends it: POST, JSON body; "warmer" starts from the stove's target
        status, body, _ = self.call(f"/api/command?token={self.key}&format=text",
                                    data=json.dumps({"text": "two degrees warmer, fan auto"}).encode(),
                                    headers={"Content-Type": "application/json"})
        self.assertEqual((status, body), (200, "OK, target 25 degrees, fan auto."))
        # a form, also multipart
        status, body, _ = self.call(f"/api/command?token={self.key}", data=b"text=turn+off")
        self.assertEqual(json.loads(body)["done"], ["off"])
        multipart = (b"--XyZ\r\nContent-Disposition: form-data; name=\"text\"\r\n\r\nhow is the stove\r\n--XyZ--\r\n")
        status, body, _ = self.call(f"/api/command?token={self.key}&format=text", data=multipart,
                                    headers={"Content-Type": "multipart/form-data; boundary=XyZ"})
        self.assertEqual(status, 200)
        self.assertTrue(body.startswith("Stove is "), body)

    def test_a_sentence_not_understood_changes_nothing(self):
        self.stove.commands.clear()
        status, body, _ = self.call(f"/api/command?token={self.key}&format=text&text=turn+on+and+banana")
        self.assertEqual(status, 400)
        self.assertIn("banana", body)
        self.assertEqual(self.stove.commands, [])
        self.assertEqual(self.call("/api/command?text=turn+on")[0], 401)
        self.assertEqual(self.stove.commands, [])

    def test_a_failure_says_what_was_done(self):
        # the commands go one by one: those before the failing one stay done, and "done" says so
        # (a program that calls the API can tell what is left to retry)
        self.stove.commands.clear()
        self.stove.fail_once = {"fan"}
        try:
            status, body, _ = self.call("/api/control", data=b"temp=22&fan=3&state=on",
                                        headers={"X-Stove-Token": self.LOCAL})
        finally:
            self.stove.fail_once = set()
        self.assertEqual(status, 502, body)
        d = json.loads(body)
        self.assertEqual((d["ok"], d["done"]), (False, ["setpoint"]))
        self.assertIn("timed out", d["error"])
        self.assertEqual(self.stove.commands, [("setpoint", 22.0)])      # "on" was not sent
        # a bad value after a good one
        status, body, _ = self.call(f"/api/control?token={self.key}&temp=21&level=9")
        self.assertEqual((status, json.loads(body)["done"]), (400, ["setpoint"]))
        # nothing sent: an empty list, in every kind of error reply
        for path, data in ((f"/api/control?token={self.key}&level=9", None), ("/api/control?state=on", None),
                           (f"/api/control?token={self.key}&tmp=3", None),
                           (f"/api/command?token={self.key}&text=banana", None),
                           ("/api/control", b"x" * 5000)):
            status, body, _ = self.call(path, data=data, headers={"X-Stove-Token": self.key} if data else None)
            self.assertIn(status, (400, 401, 413), path)
            self.assertEqual(json.loads(body)["done"], [], path)
        status, body, _ = self.call("/api/state", data=b"x" * 5000)
        self.assertEqual(status, 413)
        self.assertNotIn("done", json.loads(body))
        # all of them went through: the same list as before
        status, body, _ = self.call(f"/api/control?token={self.key}&temp=21&state=off")
        self.assertEqual((status, json.loads(body)["done"]), (200, ["setpoint", "off"]))

    def test_first_name_key_still_works(self):
        self.assertEqual(self.call(f"/api/control?key={self.key}&temp=21")[0], 200)
        self.assertEqual(self.call("/api/control?temp=21", headers={"X-Stove-Key": self.key})[0], 200)

    def test_no_key_no_control(self):
        self.stove.commands.clear()
        for q in ("state=on", "token=wrong&state=on", "token=&state=on", "key=wrong&state=on"):
            status, body, _ = self.call("/api/control?" + q)
            self.assertEqual(status, 401, q)
            self.assertIn("secret token", json.loads(body)["error"])
        self.assertEqual(self.stove.commands, [])

    def test_bad_values(self):
        status, body, _ = self.call(f"/api/control?key={self.key}&temp=80&format=text")
        self.assertEqual(status, 400)
        self.assertIn("between", body)
        status, body, _ = self.call(f"/api/control?key={self.key}&level=9")
        self.assertEqual(status, 400)
        self.assertEqual(self.call(f"/api/control?key={self.key}")[0], 400)

    def test_local_token_from_the_pi_itself(self):
        self.stove.commands.clear()
        status, body, _ = self.call("/api/control", data=b"temp=21.5", headers={"X-Stove-Token": self.LOCAL})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.stove.commands, [("setpoint", 21.5)])
        self.assertEqual((self.db.events(1)[0]["actor"], self.db.events(1)[0]["via"]), ("Local program", "api"))
        status, body, _ = self.call("/api/control", data=b"fan=7",
                                    headers={"X-Stove-Token": self.LOCAL, "X-Stove-Actor": "Home Assistant"})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.db.events(1)[0]["actor"], "Local program (Home Assistant)")
        self.call("/api/control", data=b"fan=6", headers={"X-Stove-Token": self.LOCAL,
                                                          "X-Stove-Actor": " \x07 a  b " + "x" * 60})
        self.assertEqual(self.db.events(1)[0]["actor"], "Local program (a b " + "x" * 36 + ")")
        status, body, _ = self.call("/api/command", data=b"text=fan+auto", headers={"X-Stove-Token": self.LOCAL})
        self.assertEqual(status, 200, body)

    def test_local_token_never_through_a_proxy(self):
        self.stove.commands.clear()
        for real in ("192.168.1.40", "127.0.0.1", ""):
            status, body, _ = self.call("/api/control", data=b"state=on",
                                        headers={"X-Stove-Token": self.LOCAL, "X-Real-IP": real})
            self.assertEqual(status, 401, real)
        self.assertEqual(self.stove.commands, [])
        # the dashboard's token still works through a proxy; the actor is "API (...)", never "Local program"
        status, body, _ = self.call("/api/control", data=b"level=2", headers={"X-Stove-Token": self.key,
                                                                              "X-Stove-Actor": "Home Assistant"})
        self.assertEqual(status, 200, body)
        self.assertTrue(self.db.events(1)[0]["actor"].startswith("API ("))

    def test_local_token_follows_its_file(self):
        try:
            new = "N3wLocalToken_after_reinstall_xyz"
            with open(self.token_file, "w") as f:
                f.write(new)
            os.utime(self.token_file, ns=(1, 1_000_000_000))       # a different mtime for sure
            self.assertEqual(self.call("/api/control?temp=21", headers={"X-Stove-Token": self.LOCAL})[0], 401)
            self.assertEqual(self.call("/api/control?temp=21", headers={"X-Stove-Token": new})[0], 200)
            with open(self.token_file, "w") as f:
                f.write("short")                                   # too short to count
            os.utime(self.token_file, ns=(2, 2_000_000_000))
            self.assertEqual(self.call("/api/control?temp=21", headers={"X-Stove-Token": "short"})[0], 401)
            os.remove(self.token_file)                             # no file: no local token
            self.assertEqual(self.call("/api/control?temp=21", headers={"X-Stove-Token": new})[0], 401)
            self.assertEqual(self.call("/api/control?temp=21", headers={"X-Stove-Token": self.key})[0], 200)
        finally:
            with open(self.token_file, "w") as f:
                f.write(self.LOCAL + "\n")

    def test_local_token_after_its_permissions_are_fixed(self):
        # unreadable at first (e.g. made by hand as root:root 0600), then chmod/chown: that changes
        # only the file's ctime, and the hub must read it again without a restart
        path = os.path.join(tempfile.mkdtemp(prefix="stove-token-"), "local-api-token")
        with open(path, "w") as f:
            f.write(self.LOCAL)
        os.chmod(path, 0o600)
        token = urlapi.LocalToken(path)
        with mock.patch("builtins.open", side_effect=PermissionError(13, "Permission denied")):
            self.assertEqual(token.get(), "")
        self.assertEqual(token.get(), "")            # cached: no new read (and log line) per request
        time.sleep(0.05)                             # past the file system's timestamp granularity
        before = os.stat(path)
        os.chmod(path, 0o640)
        after = os.stat(path)
        self.assertEqual((before.st_mtime_ns, before.st_size, before.st_ino),
                         (after.st_mtime_ns, after.st_size, after.st_ino))
        self.assertEqual(token.get(), self.LOCAL)

    def test_local_token_is_never_shown(self):
        home = Client("lan", "192.168.1.5", lambda o: None)
        info = self.hub.handle(home, {"id": 1, "m": "urlapi.info"})["r"]
        self.assertNotIn(self.LOCAL, json.dumps(info))
        self.assertEqual(urlapi.LocalToken("").get(), "")
        self.assertEqual(urlapi.LocalToken("/nonexistent/token").get(), "")

    def test_key_only_for_the_home_network(self):
        home = Client("lan", "192.168.1.5", lambda o: None)
        remote = Client("remote", "ana", lambda o: None, link={"id": "x"}, profile={"id": "1", "name": "ana"})
        r = self.hub.handle(home, {"id": 1, "m": "urlapi.info"})
        self.assertEqual(r["r"]["token"], self.key)
        self.assertEqual(self.hub.handle(remote, {"id": 1, "m": "urlapi.info"})["code"], 403)
        new = self.hub.handle(home, {"id": 2, "m": "urlapi.regenerate"})["r"]["token"]
        self.assertNotEqual(new, self.key)
        self.assertEqual(self.call(f"/api/control?key={self.key}&state=on")[0], 401)   # the old key is gone
        type(self).key = new


class TimerServer(unittest.TestCase):
    """The timers through the local API, as Siri and local programs use it (the hub's clock: Saturday 21:00)."""

    LOCAL = "Lt0kenOfTheLocalApi_timers_0123456789"

    @classmethod
    def setUpClass(cls):
        cls.db = temp_db()
        cls.token_file = os.path.join(tempfile.mkdtemp(prefix="stove-token-"), "local-api-token")
        with open(cls.token_file, "w") as f:
            f.write(cls.LOCAL + "\n")
        cfg = make_config(web_bind="127.0.0.1", web_port="0", mdns_name="stove", web_local_token_file=cls.token_file)
        cls.stove = FakeStove()
        cls.clock = Clock(NOW)
        cls.sched = Scheduler(cls.db, cls.stove, cfg, clock=cls.clock)
        cls.hub = Hub(cfg, cls.db, cls.stove, cls.sched)
        cls.server = lan.LanServer(cls.hub, cfg)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.key = urlapi.api_token(cls.db)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.sched.cancel_timers()
        self.sched.clock_ok = True
        self.clock.now = NOW
        self.stove.state.update(STATUS=0, SETP=20.0, T1=19.0)
        self.stove.commands.clear()

    call = Server.call            # (the same HTTP call)

    def say(self, query, path="/api/control"):
        status, body, _ = self.call(f"{path}?token={self.key}&format=text&{query}")
        return status, body

    def json(self, query, path="/api/control"):
        status, body, _ = self.call(f"{path}?token={self.key}&{query}")
        return status, json.loads(body)

    def test_the_sentences(self):
        self.assertEqual(self.say("state=off&in=2h"), (200, "OK, switching off at 23:00, in 2 hours."))
        self.sched.cancel_timers()
        self.assertEqual(self.say("state=on&at=06:30&temp=22"),
                         (200, "OK, switching on tomorrow at 06:30, in 9 hours 30 minutes, with target 22 degrees. "
                               "It keeps burning until you turn it off."))
        self.sched.cancel_timers()
        self.assertEqual(self.say("state=on&at=06:30&for=2h"),
                         (200, "OK, switching on tomorrow at 06:30, in 9 hours 30 minutes, and off again tomorrow at "
                               "08:30."))
        self.sched.cancel_timers()
        self.assertEqual(self.stove.commands, [])                  # none of them switched anything now
        self.assertEqual(self.say("state=on&for=2h"), (200, "OK, switching on, and off again at 23:00, in 2 hours."))
        self.assertEqual(self.stove.commands, [("on", None)])
        self.assertEqual(self.say("state=off&in=150"),
                         (200, "OK, switching off at 23:30, in 2 hours 30 minutes, instead of 23:00."))
        self.assertEqual(self.say("cancel=off"), (200, "OK, the timer to switch off at 23:30 is cancelled."))
        self.assertEqual(self.say("cancel=off"), (200, "OK, there was no off timer."))
        self.say("state=off&in=2h")
        self.say("state=on&at=06:30")
        self.assertEqual(self.say("cancel=all"), (200, "OK, both timers are cancelled."))
        self.assertEqual(self.say("cancel=all"), (200, "OK, there was no timer."))

    def test_two_timers_in_one_sentence_are_said_in_their_order(self):
        text = "text=" + urllib.parse.quote("turn off at 11 and turn on at 6:30")
        self.assertEqual(self.say(text, "/api/command"),
                         (200, "OK, switching off at 23:00, in 2 hours, and on again tomorrow at 06:30. It keeps "
                               "burning until you turn it off."))
        status, body = self.say("", "/api/state")
        self.assertTrue(body.endswith(" It switches off at 23:00, in 2 hours, and switches on tomorrow at 06:30, in "
                                      "9 hours 30 minutes."), body)
        self.assertEqual(self.stove.commands, [])

    def test_a_timer_days_ahead_in_the_sentences(self):
        self.assertEqual(self.say("state=on&at=2026-11-23T06:30&for=2h"),
                         (200, "OK, switching on at 06:30 on Monday, in 1 day 9 hours, and off again at 08:30 on "
                               "Monday."))
        self.assertEqual(self.say("state=on&at=2026-11-22T07:00"),
                         (200, "OK, switching on tomorrow at 07:00, in 10 hours, instead of 06:30 on Monday."))
        status, body = self.say("", "/api/state")
        self.assertTrue(body.endswith(" It switches on tomorrow at 07:00, in 10 hours, and switches off at 08:30 on "
                                      "Monday, in 1 day 11 hours."), body)
        self.assertEqual(self.say("cancel=off"), (200, "OK, the timer to switch off at 08:30 on Monday is cancelled."))
        self.assertEqual(self.stove.commands, [])
        self.assertEqual([e["detail"] for e in self.db.events(4)],          # Activity: never "on on Mon"
                         ["off on Mon at 08:30", "on tomorrow at 07:00, instead of Mon 06:30", "off on Mon at 08:30",
                          "on Mon at 06:30"])

    def test_a_slot_in_the_sentence(self):
        sid = self.db.schedule_save(validate_entry({"name": "Morning", "days": ["Sun"], "start": "06:00", "end": "08:00",
                                                    "power": 3, "fan": 7, "setpoint": 21}), by="test")
        try:
            self.assertEqual(self.say("state=on&at=07:00"),
                             (200, "OK, switching on tomorrow at 07:00, in 10 hours. The schedule switches it off "
                                   "tomorrow at 08:00."))
        finally:
            self.db.schedule_delete(sid)

    def test_the_json_reply(self):
        status, d = self.json("state=off&in=2h")
        self.assertEqual(status, 200, d)
        self.assertEqual(list(d), ["ok", "done", "timers_set", "timers_replaced", "timers_cancelled", "state", "say"])
        self.assertEqual((d["ok"], d["done"], d["timers_replaced"], d["timers_cancelled"]), (True, [], [], []))
        self.assertEqual([(t["action"], t["time"], t["by"], t["via"]) for t in d["timers_set"]],
                         [("off", "23:00", "API (127.0.0.1)", "api")])
        self.assertEqual([t["time"] for t in d["state"]["scheduler"]["timers"]], ["23:00"])
        self.assertFalse(any(k in d["state"] for k in ("timers_set", "timers_replaced", "timers_cancelled")))
        ev = self.db.events(1)[0]
        self.assertEqual((ev["actor"], ev["via"], ev["action"], ev["detail"]),
                         ("API (127.0.0.1)", "api", "timer set", "off at 23:00"))
        # with for: the stove commands go now, and "done" lists only them (local programs read it)
        status, d = self.json("state=on&temp=22&for=2h")
        self.assertEqual((status, d["done"], [t["action"] for t in d["timers_set"]]), (200, ["setpoint", "on"], ["off"]))
        self.assertEqual(self.stove.commands, [("setpoint", 22.0), ("on", None)])
        status, d = self.json("cancel=all")
        self.assertEqual((d["done"], d["timers_set"], len(d["timers_cancelled"])), ([], [], 1))
        # requests without a timer: the reply as it always was
        status, d = self.json("state=on")
        self.assertEqual(list(d), ["ok", "done", "state", "say"])
        status, d = self.json("text=turn+on", "/api/command")
        self.assertEqual(list(d), ["ok", "done", "state", "say"])

    def test_nothing_is_sent_when_it_is_refused(self):
        status, d = self.json("state=off&in=")
        self.assertEqual((status, d["error"], d["done"]), (400, "in is empty: give a duration such as 90 (minutes), "
                                                                "2h or 1h30", []))
        self.assertEqual(self.say("state=on&at=")[0], 400)
        self.assertEqual(self.call("/api/control?state=off&in=2h")[0], 401)
        self.sched.clock_ok = False
        self.assertEqual(self.say("state=on&for=2h"), (409, CLOCK_NOT_SET))
        self.assertEqual(self.say("state=off&in=2h"), (409, CLOCK_NOT_SET))
        self.assertEqual(self.json("text=turn+off+in+2+hours", "/api/command")[1]["done"], [])
        self.assertEqual(self.stove.commands, [])
        self.assertEqual(self.sched.timers, [])
        self.assertEqual(self.say("cancel=all"), (200, "OK, there was no timer."))     # cancelling still works
        self.sched.clock_ok = True
        # the hub refuses it: an on and an off timer at the same minute
        self.say("state=off&at=23:00")
        status, d = self.json("state=on&temp=22&in=2h")
        self.assertEqual((status, d["error"], d["done"]),
                         (400, "There is already a timer that switches the stove off at 23:00.", []))
        self.assertEqual(self.stove.commands, [])

    def test_a_timer_that_is_refused_switches_nothing(self):
        self.say("state=on&at=23:00")
        refused = "There is already a timer that switches the stove on at 23:00."
        status, d = self.json("state=on&for=2h")
        self.assertEqual((status, d["error"], d["done"]), (400, refused, []))
        self.assertEqual(self.say("text=" + urllib.parse.quote("turn on for 2 hours"), "/api/command"), (400, refused))
        self.assertEqual(self.say("state=on&temp=22&for=2h"), (400, refused))
        self.assertEqual(self.stove.commands, [])                  # not on now without its off timer
        self.assertEqual([t["action"] for t in self.sched.timers], ["on"])
        ev = self.db.events(1)[0]                                  # the checks wrote nothing
        self.assertEqual((ev["action"], ev["detail"]), ("timer set", "on at 23:00"))

    def test_the_timers_are_set_before_the_stove_is_switched(self):
        # The ON takes 20 s at the box, and the clock moves on meanwhile: the off timer's minute was
        # taken before it, so the stove is never switched with its timer refused afterwards.
        self.say("state=on&at=23:01")
        real = self.stove.command

        def slow(name, value=None, refresh=True):
            self.clock.now += dt.timedelta(seconds=20)
            return real(name, value, refresh)

        self.clock.now = NOW + dt.timedelta(seconds=20)
        self.stove.command = slow
        try:
            status, d = self.json("state=on&for=2h")
        finally:
            del self.stove.command
        self.assertEqual((status, d["done"], d["say"]), (200, ["on"], "OK, switching on, and off again at 23:00, in "
                                                                       "2 hours."))
        self.assertEqual([(t["action"], t["time"]) for t in self.public()], [("off", "23:00"), ("on", "23:01")])
        ev = self.db.events(2)                                     # the timer first, then the stove
        self.assertEqual([e["action"] for e in ev], ["on", "timer set"])
        # the stove does not answer: the timer stays, and the answer says both
        self.sched.cancel_timers()
        self.clock.now = NOW
        self.stove.state["STATUS"] = 0
        self.stove.commands.clear()
        self.stove.fail_once = {"on"}
        status, d = self.json("state=on&for=2h")
        self.assertEqual((status, d["done"], [t["action"] for t in d["timers_set"]], d["say"]),
                         (502, [], ["off"], "Switching off at 23:00, in 2 hours, but switching on failed: fake-box: "
                                            "'GET ALLS' failed: timed out"))
        self.assertEqual(self.stove.commands, [])
        # what went through before the failure is said too
        self.sched.cancel_timers()
        self.stove.fail_once = {"fan"}
        self.assertEqual(self.say("temp=22&fan=3&state=on&for=2h"),
                         (502, "Target 22 degrees, switching off at 23:00, in 2 hours, but setting fan 3 failed: "
                               "fake-box: 'GET ALLS' failed: timed out"))

    def test_a_wrong_value_changes_nothing(self):
        # checked before anything is sent: no timer set, none replaced
        self.say("state=off&at=23:30")
        self.stove.commands.clear()
        for query, error in (("temp=50&state=on&for=2h", "setpoint must be between 5 and 40 °C"),
                             ("level=9&state=on&for=2h", "power must be a whole number 1..5"),
                             ("text=" + urllib.parse.quote("set the temperature to 50 and turn on for 2 hours"),
                              "setpoint must be between 5 and 40 °C")):
            path = "/api/command" if query.startswith("text=") else "/api/control"
            status, d = self.json(query, path)
            self.assertEqual((status, d["error"], d["done"], d["say"]), (400, error, [], error), query)
            self.assertNotIn("timers_set", d)
            self.assertEqual([(t["action"], t["time"]) for t in self.public()], [("off", "23:30")])
        self.assertEqual(self.stove.commands, [])

    def test_a_wrong_value_with_an_on_timer_changes_nothing(self):
        # also the values that go with an on timer: before the cancel and the off timer, not after them
        for query, error in (("cancel=all&state=on&at=06:30&temp=99", "setpoint must be between 5 and 40 °C"),
                             ("cancel=off&state=on&at=06:30&level=9", "power must be a whole number 1..5"),
                             ("cancel=on&state=on&in=30&fan=9", "fan must be a whole number 0..7"),
                             ("text=" + urllib.parse.quote("turn off at 11 pm and turn on at 7 am with 45 degrees"),
                              "setpoint must be between 5 and 40 °C"),
                             ("text=" + urllib.parse.quote("cancel the timers and turn on at 7 am with 45 degrees"),
                              "setpoint must be between 5 and 40 °C")):
            self.sched.cancel_timers()
            self.say("state=on&at=07:00")
            self.say("state=off&at=23:30")
            path = "/api/command" if query.startswith("text=") else "/api/control"
            status, d = self.json(query, path)
            self.assertEqual((status, d["error"], d["say"]), (400, error, error), query)
            self.assertEqual([(t["action"], t["time"]) for t in self.public()], [("off", "23:30"), ("on", "07:00")], query)
        self.assertEqual(self.stove.commands, [])

    def test_an_on_timer_and_a_later_off_timer_in_one_sentence(self):
        # the off timer is set first, so the on timer's note knows it ends ("keeps burning" would be wrong)
        text = "text=" + urllib.parse.quote("Turn on at 7 and off at 9")
        self.assertEqual(self.say(text, "/api/command"),
                         (200, "OK, switching on tomorrow at 07:00, in 10 hours, and off again tomorrow at 09:00."))
        self.assertEqual([(t["action"], t["time"], t["note"]) for t in self.public()],
                         [("on", "07:00", ""), ("off", "09:00", "")])

    def public(self):
        return self.hub.read_status()["scheduler"]["timers"]

    def test_an_error_after_a_cancel_says_so(self):
        self.say("state=off&in=2h")
        self.say("state=on&at=06:30")
        self.stove.fail_once = {"off"}
        self.assertEqual(self.say("cancel=all&state=off"),
                         (502, "Both timers are cancelled, but switching off failed: fake-box: 'GET ALLS' failed: "
                               "timed out"))
        self.say("state=off&in=2h")
        self.stove.fail_once = {"off"}
        status, d = self.json("text=" + urllib.parse.quote("cancel the timer and turn off"), "/api/command")
        self.assertEqual((status, d["ok"], d["done"], len(d["timers_cancelled"]), d["say"]),
                         (502, False, [], 1, "The timer to switch off at 23:00 is cancelled, but switching off "
                                             "failed: fake-box: 'GET ALLS' failed: timed out"))
        self.assertEqual(self.sched.timers, [])
        self.stove.fail_once = {"off"}
        status, d = self.json("state=off")                         # without a timer: the reply as it always was
        self.assertEqual((status, list(d)), (502, ["ok", "error", "done", "say"]))

    def test_a_form_and_the_local_token(self):
        status, body, _ = self.call("/api/control", data=b"state=off&in=90&format=text",
                                    headers={"X-Stove-Token": self.LOCAL, "X-Stove-Actor": "x"})
        self.assertEqual((status, body), (200, "OK, switching off at 22:30, in 1 hour 30 minutes."))
        self.assertEqual((self.sched.timers[0]["by"], self.sched.timers[0]["via"]), ("Local program (x)", "api"))
        self.assertEqual(self.db.events(1)[0]["actor"], "Local program (x)")
        status, body, _ = self.call("/api/control", data=json.dumps({"state": "on", "at": "6:30"}).encode(),
                                    headers={"X-Stove-Token": self.key, "Content-Type": "application/json"})
        self.assertEqual(json.loads(body)["timers_set"][0]["when"], "tomorrow at 06:30")
        status, body, _ = self.call("/api/control", data=b"state=off&in=", headers={"X-Stove-Token": self.key})
        self.assertEqual(status, 400)
        self.assertEqual(self.stove.commands, [])

    def test_the_state_speaks_the_timers(self):
        self.say("state=off&in=2h")
        self.clock.now = NOW + dt.timedelta(minutes=2)
        self.stove.state.update(STATUS=6, T1=21.4, SETP=22.0)
        status, body, _ = self.call("/api/state?format=text")
        self.assertEqual((status, body), (200, "Stove is on (burning), level 3, fan auto. Room 21.4 degrees, target 22. "
                                               "It switches off at 23:00, in 1 hour 58 minutes."))
        self.sched.cancel_timers()
        self.assertEqual(self.call("/api/state?format=text")[1],
                         "Stove is on (burning), level 3, fan auto. Room 21.4 degrees, target 22.")

    def test_sentences(self):
        say = lambda text: self.say("text=" + urllib.parse.quote(text), "/api/command")
        self.assertEqual(say("is there a timer"), (200, "No timer is set."))
        self.assertEqual(say("Turn the stove off in two hours."), (200, "OK, switching off at 23:00, in 2 hours."))
        self.assertEqual(say("when does the stove turn off?"), (200, "Stove switches off at 23:00, in 2 hours."))
        status, body = say("how is the stove")
        self.assertEqual(status, 200)
        self.assertTrue(body.startswith("Stove is off.") and body.endswith(" It switches off at 23:00, in 2 hours."),
                        body)
        self.assertEqual(say("cancel the timer"), (200, "OK, the timer to switch off at 23:00 is cancelled."))
        self.assertEqual(self.stove.commands, [])
        self.assertEqual(say("turn on at 6:30 and set the temperature to 22"),
                         (200, "OK, switching on tomorrow at 06:30, in 9 hours 30 minutes, with target 22 degrees. "
                               "It keeps burning until you turn it off."))
        self.assertEqual(self.stove.commands, [])                  # the 22 goes with the timer
        self.assertEqual(self.sched.timers[0]["settings"], {"setpoint": 22.0})
        self.assertEqual(say("don't turn it on"), (200, "OK, the timer to switch on tomorrow at 06:30 is cancelled."))
        status, d = self.json("text=" + urllib.parse.quote("turn on for 2 hours"), "/api/command")
        self.assertEqual((status, d["done"], d["say"]), (200, ["on"], "OK, switching on, and off again at 23:00, in 2 hours."))
        self.assertEqual(self.stove.commands, [("on", None)])
        # a time that is not understood: nothing at all, not "now" instead
        self.stove.commands.clear()
        for text in ("turn off tonight", "turn off in 10", "turn on monday at 7"):
            status, body = say(text)
            self.assertEqual(status, 400, text)
            self.assertIn('Nothing was changed. Try: "turn off in 2 hours", "turn on at 6:30" or "cancel the timer".',
                          body)
        self.assertEqual(self.stove.commands, [])
        self.assertEqual([t["action"] for t in self.sched.timers], ["off"])


if __name__ == "__main__":
    unittest.main()
