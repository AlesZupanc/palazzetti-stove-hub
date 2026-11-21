"""Durations and clock times for the one-off timers (URL API, voice, app).

  parse_duration("2h")    -> 120 (minutes)
  parse_at("06:30", now)  -> the next 06:30 (naive local datetime)
  when_text(due, now)     -> "at 23:00" / "tomorrow at 06:30" / "on Sun at 15:00"
  when_text(due, now, spoken=True)  -> ... / "at 15:00 on Sunday" (for Siri)
  short_text(due, now)    -> "23:00" / "Sun 06:30"
  span_text(7080)         -> "1 hour 58 minutes" / span_text(120600) -> "1 day 9 hours"

Times are the hub's local time, as naive datetimes (like the scheduler's).
A clock time in the spring gap of daylight saving time becomes the hour after
(02:30 -> 03:30); an ambiguous one in autumn means its first occurrence.
"""

import datetime as dt
import re

MAX_MINUTES = 1440                 # "in" and "for": 1 minute to 24 hours
MAX_AHEAD_MINUTES = 7 * 1440       # a timer is at most 7 days ahead

DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
DAYS_LONG = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
MONTHS_LONG = ("January", "February", "March", "April", "May", "June", "July", "August", "September",
               "October", "November", "December")

_NUM = r"\d+(?:\.\d+)?"
_H = r"(?:h|hr|hrs|hour|hours)"
_M = r"(?:m|min|mins|minute|minutes)"
_ISO_DUR = re.compile(rf"pt(?:({_NUM})h)?(?:({_NUM})m)?")
_UNITS = re.compile(rf"(?:({_NUM}) ?{_H})? ?(?:({_NUM}) ?{_M}?)?")
_HMM = re.compile(r"(\d{1,2}):([0-5]\d)")
_ISO = re.compile(r"(\d{4})-(\d{2})-(\d{2})[t ](\d{1,2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?"
                  r" ?(z|[+\- ]\d{2}:?[0-5]\d)?")
_CLOCK = re.compile(r"(\d{1,2})(?:[:.h ]([0-5]\d))? ?(am|pm)?|(\d{1,2})([0-5]\d)")
_AT_WORDS = re.compile(r"noon|midnight|am|pm|[tz]")

AT_ERROR = "at must be a time like 06:30, 6:30 pm or 2026-11-22T06:30"
AT_HINT = " (in Shortcuts use Format Date with ISO 8601, or a Text answer)"


def _clean(text):
    """Lowercase, decimal comma -> point, whitespace collapsed (also the narrow space of iOS)."""
    return " ".join(str(text or "").lower().replace(",", ".").split())


def _real(when):
    """The wall-clock time the hub really shows at `when` (02:30 in the spring gap -> 03:30)."""
    return dt.datetime.fromtimestamp(when.timestamp())


def parse_duration(text, name="in"):
    """'90' (minutes), '90m', '2h', '1.5h', '1,5h', '1h30', '2 hours 30 minutes', '1:30', 'PT1H30M'
    -> whole minutes, 1 .. MAX_MINUTES (raises ValueError)."""
    t = _clean(text)
    minutes = None
    if len(t) > 30:                                   # (no float or int of hundreds of digits)
        pass
    elif re.fullmatch(r"\d+", t):                     # a bare number: minutes
        minutes = int(t)
    elif re.fullmatch(_NUM, t):
        raise ValueError(f"{name} must be whole minutes (90) or hours with h (1.5h)")
    else:
        m = _ISO_DUR.fullmatch(t) or _UNITS.fullmatch(t)
        if m and any(m.groups()):
            h, mi = m.group(1), m.group(2)
            if mi and "." in mi:
                raise ValueError(f"{name} must be whole minutes (90) or hours with h (1.5h)")
            if not (h and mi and "." in h):           # not "1.5h30"
                minutes = int(round(float(h or 0) * 60 + int(mi or 0)))
        else:
            m = _HMM.fullmatch(t)
            if m:
                minutes = int(m.group(1)) * 60 + int(m.group(2))
    if minutes is None:
        raise ValueError(f"{name} must be a duration like 90 (minutes), 2h, 1h30 or 1:30")
    if not 1 <= minutes <= MAX_MINUTES:
        raise ValueError(f"{name} must be 1 minute to 24 hours")
    return minutes


def next_at(hour, minute, now, ampm=None, twelve_hour=False, day=None):
    """The next local datetime at hour:minute strictly after now (today or tomorrow, or on day).

    ampm 'am'/'pm', or twelve_hour (said without am/pm, hour 1-12): the sooner of the two clock times.
    Raises ValueError for a time that does not exist or, with day, has passed."""
    if ampm:
        if not 1 <= hour <= 12:
            raise ValueError("with am or pm the hour must be 1 to 12")
        hours = [hour % 12 + (12 if ampm == "pm" else 0)]
    elif twelve_hour and 1 <= hour <= 12:
        hours = [hour % 12, hour % 12 + 12]
    else:
        hours = [hour]
    if not all(0 <= x <= 23 for x in hours) or not 0 <= minute <= 59:
        raise ValueError("that is not a time of day")
    now_ts = now.timestamp()

    def passed(cand):                                 # 02:30 in the spring gap, said at 03:10: gone
        return now.tzinfo is None and cand <= now

    out = []
    for x in hours:
        if day is not None:
            cand = dt.datetime.combine(day, dt.time(x, minute))
            if cand.timestamp() > now_ts and not passed(cand):
                out.append(cand)
            continue
        cand = dt.datetime.combine(now.date(), dt.time(x, minute))
        if cand.timestamp() <= now_ts or passed(cand):
            cand = dt.datetime.combine(now.date() + dt.timedelta(days=1), dt.time(x, minute))
        out.append(cand)
    if not out:
        raise ValueError("that time has passed")
    return _real(min(out, key=lambda c: c.timestamp()))


def parse_at(text, now):
    """'06:30', '6:30', '0630', '630', '6', '18.30', '18h30', '6 30', '6:30 pm', '6pm', 'noon', 'midnight'
    (a 24-hour clock unless am/pm is given), or ISO 8601 '2026-11-22T06:30' (with seconds, 'Z' or
    '+01:00': converted to the hub's time) -> naive local datetime in the future (raises ValueError).
    Without a date: the next time it comes."""
    t = _clean(text).replace(".m.", "m").replace(".m", "m")
    t = re.sub(r"^at |\.$| ?o ?'? ?clock$", "", t).strip()    # a dictated answer: "At 7", "6:30.", "7 o'clock"
    try:
        if t == "noon":
            return next_at(12, 0, now)
        if t == "midnight":
            return next_at(0, 0, now)
        m = _ISO.fullmatch(t)
        if m:
            y, mo, d, h, mi, s = (int(g or 0) for g in m.groups()[:6])
            when = dt.datetime(y, mo, d, h, mi, s)
            tz = m.group(7)
            if tz:
                off = 0
                if tz != "z":
                    sign = -1 if tz[0] == "-" else 1     # " 01:00": a "+" that became a space
                    digits = tz[1:].replace(":", "")
                    off = sign * (int(digits[:2]) * 60 + int(digits[2:]))
                aware = when.replace(tzinfo=dt.timezone(dt.timedelta(minutes=off)))
                when = dt.datetime.fromtimestamp(aware.timestamp())
            else:
                when = _real(when)
        else:
            m = _CLOCK.fullmatch(t)
            if not m:
                raise ValueError(t)
            if m.group(4):
                return next_at(int(m.group(4)), int(m.group(5)), now)
            return next_at(int(m.group(1)), int(m.group(2) or 0), now, ampm=m.group(3))
    except ValueError:
        hint = AT_HINT if re.search(r"[a-z]", _AT_WORDS.sub("", t)) else ""
        raise ValueError(AT_ERROR + hint) from None
    if when.timestamp() <= now.timestamp():
        raise ValueError("at: that time has passed")
    if when.timestamp() - now.timestamp() > MAX_AHEAD_MINUTES * 60:
        raise ValueError("at: a timer can be at most 7 days ahead")
    return when


def when_text(due, now, spoken=False):
    """'at 23:00', 'tomorrow at 06:30', 'on Sun at 15:00', 'on Sat 28 Nov at 21:00'.

    spoken: the time first and the day in full, 'at 15:00 on Sunday', 'at 21:00 on Saturday 28
    November', so that a reply never says "switching on on Sunday"."""
    days = (due.date() - now.date()).days
    if days <= 0:
        return f"at {due:%H:%M}"
    if days == 1:
        return f"tomorrow at {due:%H:%M}"
    day = (DAYS_LONG if spoken else DAYS)[due.weekday()]
    if days > 6:
        day += f" {due.day} {(MONTHS_LONG if spoken else MONTHS)[due.month - 1]}"
    return f"at {due:%H:%M} on {day}" if spoken else f"on {day} at {due:%H:%M}"


def short_text(due, now):
    """'23:00' on the same date, else 'Sun 06:30'."""
    if due.date() == now.date():
        return f"{due:%H:%M}"
    return f"{DAYS[due.weekday()]} {due:%H:%M}"


def span_text(seconds):
    """'2 hours', '1 hour 30 minutes', '45 minutes', 'less than a minute' (to be spoken).

    From a day on, days and whole hours (as the app's "2 d 15 h"): '1 day 9 hours', '2 days'."""
    m = int(round(seconds / 60.0))
    if m < 1:
        return "less than a minute"
    d, m = divmod(m, 1440)
    h, mi = divmod(m, 60)
    parts = []
    if d:
        parts.append(f"{d} day{'' if d == 1 else 's'}")
        mi = 0
    if h:
        parts.append(f"{h} hour{'' if h == 1 else 's'}")
    if mi:
        parts.append(f"{mi} minute{'' if mi == 1 else 's'}")
    return " ".join(parts)
