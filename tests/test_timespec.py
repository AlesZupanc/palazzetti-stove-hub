import datetime as dt
import os
import time
import unittest

import helpers  # noqa: F401  (puts the repo root on sys.path)

from stovemaster import timespec
from stovemaster.timespec import next_at, parse_at, parse_duration, short_text, span_text, when_text

NOW = dt.datetime(2026, 11, 21, 21, 0, 20)   # a Saturday evening


def local(*args, tz=dt.timezone.utc):
    """The hub's local time of an aware time (how the tests expect an offset to be converted)."""
    return dt.datetime(*args, tzinfo=tz).astimezone().replace(tzinfo=None)


class Durations(unittest.TestCase):
    def test_accepted(self):
        cases = {"90": 90, "90m": 90, "90 min": 90, "45 minutes": 45, "2h": 120, "2 h": 120, "2 hours": 120,
                 "1.5h": 90, "1,5h": 90, "1h30": 90, "1h30m": 90, "1h 30": 90, "2 hours 30 minutes": 150,
                 "1:30": 90, "PT1H30M": 90, "pt90m": 90, " 2H ": 120, "1 h": 60, "24h": 1440, "1": 1}
        for text, minutes in cases.items():
            self.assertEqual(parse_duration(text), minutes, text)

    def test_refused(self):
        cases = {
            "1.5": "in must be whole minutes (90) or hours with h (1.5h)",
            "0": "in must be 1 minute to 24 hours",
            "1441": "in must be 1 minute to 24 hours",
            "25h": "in must be 1 minute to 24 hours",
            "abc": "in must be a duration like 90 (minutes), 2h, 1h30 or 1:30",
            "": "in must be a duration like 90 (minutes), 2h, 1h30 or 1:30",
            "-5": "in must be a duration like 90 (minutes), 2h, 1h30 or 1:30",
            "tonight": "in must be a duration like 90 (minutes), 2h, 1h30 or 1:30",
        }
        for text, message in cases.items():
            with self.assertRaises(ValueError, msg=text) as cm:
                parse_duration(text)
            self.assertEqual(str(cm.exception), message, text)

    def test_a_huge_number_is_refused_like_any_other(self):
        for text in ("1" + "0" * 400 + "h", "9" * 5000, "pt" + "9" * 400 + "h"):
            with self.assertRaises(ValueError) as cm:
                parse_duration(text)
            self.assertEqual(str(cm.exception), "in must be a duration like 90 (minutes), 2h, 1h30 or 1:30")

    def test_the_name_is_in_the_message(self):
        with self.assertRaises(ValueError) as cm:
            parse_duration("2.5", "for")
        self.assertEqual(str(cm.exception), "for must be whole minutes (90) or hours with h (1.5h)")
        with self.assertRaises(ValueError) as cm:
            parse_duration(None, "for")
        self.assertEqual(str(cm.exception), "for must be a duration like 90 (minutes), 2h, 1h30 or 1:30")


class ClockTimes(unittest.TestCase):
    def test_next_at_is_strictly_after_now(self):
        self.assertEqual(next_at(21, 30, NOW), dt.datetime(2026, 11, 21, 21, 30))
        self.assertEqual(next_at(21, 0, NOW), dt.datetime(2026, 11, 22, 21, 0))   # 21:00:20 is past 21:00
        self.assertEqual(next_at(21, 0, NOW.replace(second=0)), dt.datetime(2026, 11, 22, 21, 0))
        self.assertEqual(next_at(6, 30, NOW), dt.datetime(2026, 11, 22, 6, 30))

    def test_next_at_twelve_hour_takes_the_sooner(self):
        self.assertEqual(next_at(11, 0, NOW, twelve_hour=True), dt.datetime(2026, 11, 21, 23, 0))
        self.assertEqual(next_at(7, 0, NOW, twelve_hour=True), dt.datetime(2026, 11, 22, 7, 0))
        self.assertEqual(next_at(12, 0, NOW, twelve_hour=True), dt.datetime(2026, 11, 22, 0, 0))
        self.assertEqual(next_at(18, 0, NOW, twelve_hour=True), dt.datetime(2026, 11, 22, 18, 0))
        self.assertEqual(next_at(6, 0, NOW, ampm="pm"), dt.datetime(2026, 11, 22, 18, 0))
        self.assertEqual(next_at(12, 0, NOW, ampm="am"), dt.datetime(2026, 11, 22, 0, 0))

    def test_next_at_on_a_day(self):
        day = dt.date(2026, 11, 22)
        self.assertEqual(next_at(7, 0, NOW, day=day), dt.datetime(2026, 11, 22, 7, 0))
        with self.assertRaises(ValueError):
            next_at(7, 0, NOW, day=dt.date(2026, 11, 21))
        for bad in ((24, 0), (6, 60), (13, 0, "pm")):
            with self.assertRaises(ValueError):
                next_at(bad[0], bad[1], NOW, ampm=bad[2] if len(bad) > 2 else None)

    def test_parse_at_clock_times(self):
        tomorrow = dt.date(2026, 11, 22)
        cases = {"06:30": (6, 30), "6:30": (6, 30), "630": (6, 30), "0630": (6, 30), "6 30": (6, 30),
                 "1830": (18, 30), "6": (6, 0), "18": (18, 0), "18.30": (18, 30), "18,30": (18, 30),
                 "18h30": (18, 30), "6:30 pm": (18, 30), "6:30pm": (18, 30), "6pm": (18, 0),
                 "6:30 p.m.": (18, 30), "6:30 PM": (18, 30), "6 AM": (6, 0), "noon": (12, 0),
                 "midnight": (0, 0), "21:00": (21, 0), "00:00": (0, 0)}
        for text, (h, m) in cases.items():
            self.assertEqual(parse_at(text, NOW), dt.datetime.combine(tomorrow, dt.time(h, m)), text)
        self.assertEqual(parse_at("21:30", NOW), dt.datetime(2026, 11, 21, 21, 30))

    def test_parse_at_iso(self):
        self.assertEqual(parse_at("2026-11-22T06:30", NOW), dt.datetime(2026, 11, 22, 6, 30))
        self.assertEqual(parse_at("2026-11-22 06:30", NOW), dt.datetime(2026, 11, 22, 6, 30))
        self.assertEqual(parse_at("2026-11-22T06:30:00", NOW), dt.datetime(2026, 11, 22, 6, 30))
        self.assertEqual(parse_at("2026-11-25T06:30", NOW), dt.datetime(2026, 11, 25, 6, 30))
        self.assertEqual(parse_at("2026-11-22T05:30:00Z", NOW), local(2026, 11, 22, 5, 30))
        plus_one = dt.timezone(dt.timedelta(hours=1))
        self.assertEqual(parse_at("2026-11-22T06:30:00+01:00", NOW), local(2026, 11, 22, 6, 30, tz=plus_one))
        self.assertEqual(parse_at("2026-11-22T06:30+0100", NOW), local(2026, 11, 22, 6, 30, tz=plus_one))
        # parse_qsl turns an unencoded "+" into a space
        self.assertEqual(parse_at("2026-11-22T06:30:00 01:00", NOW), local(2026, 11, 22, 6, 30, tz=plus_one))
        minus_five = dt.timezone(dt.timedelta(hours=-5))
        self.assertEqual(parse_at("2026-11-22T06:30-05:00", NOW), local(2026, 11, 22, 6, 30, tz=minus_five))
        for text in ("2026-11-22T06:30+01:75", "2026-11-22T06:30+0099"):        # not an offset
            with self.assertRaises(ValueError, msg=text):
                parse_at(text, NOW)

    def test_parse_at_a_dictated_answer(self):
        tomorrow = dt.date(2026, 11, 22)
        for text, (h, m) in {"At 7": (7, 0), "6:30.": (6, 30), "7 AM.": (7, 0), "7 o'clock": (7, 0),
                             "at 6:30 p.m.": (18, 30)}.items():
            self.assertEqual(parse_at(text, NOW), dt.datetime.combine(tomorrow, dt.time(h, m)), text)

    def test_parse_at_refused(self):
        generic = "at must be a time like 06:30, 6:30 pm or 2026-11-22T06:30"
        hint = " (in Shortcuts use Format Date with ISO 8601, or a Text answer)"
        cases = {
            "2026-11-21T20:00": "at: that time has passed",
            "2026-11-21T21:00": "at: that time has passed",
            "2026-11-28T21:01": "at: a timer can be at most 7 days ahead",
            "25:00": generic,
            "6:61": generic,
            "": generic,
            "13 pm": generic,
            "2026-13-01T06:30": generic,
            "nov 22, 2026 at 6:30 am": generic + hint,
            "tomorrow": generic + hint,
        }
        for text, message in cases.items():
            with self.assertRaises(ValueError, msg=text) as cm:
                parse_at(text, NOW)
            self.assertEqual(str(cm.exception), message, text)
        self.assertEqual(parse_at("2026-11-28T21:00", NOW), dt.datetime(2026, 11, 28, 21, 0))  # 7 days is fine


class Texts(unittest.TestCase):
    def test_when_text(self):
        now = dt.datetime(2026, 11, 21, 21, 0)
        self.assertEqual(when_text(dt.datetime(2026, 11, 21, 23, 0), now), "at 23:00")
        self.assertEqual(when_text(dt.datetime(2026, 11, 22, 6, 30), now), "tomorrow at 06:30")
        self.assertEqual(when_text(dt.datetime(2026, 11, 24, 15, 0), now), "on Tue at 15:00")
        self.assertEqual(when_text(dt.datetime(2026, 11, 28, 21, 0), now), "on Sat 28 Nov at 21:00")
        self.assertEqual(when_text(dt.datetime(2026, 11, 21, 20, 0), now), "at 20:00")   # already running
        self.assertEqual(when_text(dt.datetime(2026, 11, 20, 23, 0), now), "at 23:00")

    def test_spoken_when_puts_the_time_before_the_day(self):
        # "switching on at 15:00 on Tuesday", never "switching on on Tuesday at 15:00"
        now = dt.datetime(2026, 11, 21, 21, 0)
        cases = {dt.datetime(2026, 11, 21, 23, 0): "at 23:00",
                 dt.datetime(2026, 11, 22, 6, 30): "tomorrow at 06:30",
                 dt.datetime(2026, 11, 23, 6, 30): "at 06:30 on Monday",
                 dt.datetime(2026, 11, 24, 15, 0): "at 15:00 on Tuesday",
                 dt.datetime(2026, 11, 27, 23, 59): "at 23:59 on Friday",
                 dt.datetime(2026, 11, 28, 21, 0): "at 21:00 on Saturday 28 November",
                 dt.datetime(2026, 12, 1, 7, 0): "at 07:00 on Tuesday 1 December",
                 dt.datetime(2026, 11, 21, 20, 0): "at 20:00"}
        for due, text in cases.items():
            self.assertEqual(when_text(due, now, spoken=True), text, due)

    def test_short_text(self):
        now = dt.datetime(2026, 11, 21, 21, 0)
        self.assertEqual(short_text(dt.datetime(2026, 11, 21, 23, 0), now), "23:00")
        self.assertEqual(short_text(dt.datetime(2026, 11, 22, 6, 30), now), "Sun 06:30")

    def test_span_text(self):
        cases = {7200: "2 hours", 5400: "1 hour 30 minutes", 2700: "45 minutes", 59: "1 minute",
                 3660: "1 hour 1 minute", 20: "less than a minute", 0: "less than a minute",
                 7080: "1 hour 58 minutes", 34200: "9 hours 30 minutes", 86340: "23 hours 59 minutes"}
        for seconds, text in cases.items():
            self.assertEqual(span_text(seconds), text, seconds)

    def test_span_text_of_a_day_or_more_is_days_and_whole_hours(self):
        cases = {86400: "1 day", 86340: "23 hours 59 minutes", 86430: "1 day", 90000: "1 day 1 hour",
                 120600: "1 day 9 hours",                 # 33 hours 30 minutes: no minutes
                 89940: "1 day",                          # 24 hours 59 minutes
                 2 * 86400 + 15 * 3600 + 1200: "2 days 15 hours", 7 * 86400: "7 days"}
        for seconds, text in cases.items():
            self.assertEqual(span_text(seconds), text, seconds)

    def test_constants(self):
        self.assertEqual((timespec.MAX_MINUTES, timespec.MAX_AHEAD_MINUTES), (1440, 7 * 1440))
        self.assertEqual((timespec.DAYS[0], timespec.DAYS_LONG[6]), ("Mon", "Sunday"))
        self.assertEqual((timespec.MONTHS[10], timespec.MONTHS_LONG[0]), ("Nov", "January"))


@unittest.skipUnless(hasattr(time, "tzset") and os.path.exists("/usr/share/zoneinfo/Europe/Berlin"),
                     "needs time.tzset and the Europe/Berlin zone")
class DaylightSaving(unittest.TestCase):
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

    def test_spring_gap_becomes_the_hour_after(self):
        now = dt.datetime(2027, 3, 28, 1, 0)    # 02:00 -> 03:00 that night
        due = next_at(2, 30, now)
        self.assertEqual(due, dt.datetime(2027, 3, 28, 3, 30))
        self.assertEqual(due.timestamp() - now.timestamp(), 5400)
        self.assertEqual(parse_at("02:30", now), dt.datetime(2027, 3, 28, 3, 30))
        self.assertEqual(parse_at("2027-03-28T02:30", now), dt.datetime(2027, 3, 28, 3, 30))
        self.assertEqual(when_text(due, now), "at 03:30")

    def test_a_spring_gap_time_said_after_the_gap_is_tomorrow(self):
        now = dt.datetime(2026, 3, 29, 3, 10)   # the clock jumped from 02:00 to 03:00 this night
        self.assertEqual(next_at(2, 30, now), dt.datetime(2026, 3, 30, 2, 30))
        self.assertEqual(next_at(2, 30, now, twelve_hour=True), dt.datetime(2026, 3, 29, 14, 30))

    def test_autumn_means_the_first_occurrence(self):
        now = dt.datetime(2026, 10, 25, 1, 30)  # 03:00 -> 02:00 that night: 02:30 comes twice
        due = next_at(2, 30, now)
        self.assertEqual(due.timestamp() - now.timestamp(), 3600)
        self.assertEqual(due, dt.datetime(2026, 10, 25, 2, 30))


if __name__ == "__main__":
    unittest.main()
