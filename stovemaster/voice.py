"""Spoken commands -> stove commands, for /api/command (a Siri shortcut sends what was dictated).

A sentence takes one of two paths. _timed() decides, and it is generous: a time it misses goes to
the lenient parser, which may act now.

1. No time in it: voice_plain.parse, the parser from before the timers (12b452d), unchanged. It picks
   out the words it knows: "turn on the stove and set the temperature to 23 degrees", "set it to
   22.5°, fan auto and power 4", "two degrees warmer", "stop the stove", "how is the stove", and
   "please turn it on at 21" is 21 °C and on, as it always was.

2. A time, a timer, a cancel, "not" or "again" in it: a sentence with a time is acted on only when
   every word is understood. It must fit the grammar below to the last word; else nothing is done
   and the answer says how to say it.
     "turn off in 2 hours" / "in an hour and a half switch off"  -> an off timer in 120 / 90 minutes
     "turn on at 6:30 with 22 degrees" / "tomorrow at 7"         -> an on timer at 06:30 with 22 °C
     "turn on for 2 hours"                                       -> on now, and an off timer in 2 hours
     "turn off now and on at 7" / "turn it off and back on at 7" -> off now, and an on timer
     "turn off at 11 and on at 7"                                -> an off and an on timer
     "set it to 22 and turn off in 2 hours"                      -> 22 °C now, and an off timer
     "cancel the timer" / "cancel the off timer"                 -> both timers / the off timer cancelled
     "when does the stove turn off" / "is there a timer"         -> the timers (spoken back)

   sentence: up to 5 parts between , . ! ? ; "and" "then"; each may start with "please", "can you",
     "hey Siri" ... and end with "please", "thanks" ...
   part: a switch, a setting, a cancel or a question (SWITCHES, SETTING_PARTS, CANCELS, QUESTIONS).
   switch: [time [,]] verb [the stove | it | the fire] (time | setting)*: at most one in/at time and
     one "for"; "keep it on/off" only with "for"; after "and"/"then" also "(back) on (again)" or
     "off (again)" with a time.
   time (TIMES): now | in/after DURATION | for DURATION | [DAY] at TIME [DAY] | for the night (off now).
     DURATION: 1 minute to 24 hours. TIME: 7, 6:30, 6.30, 1830, six thirty, 7 pm, noon, half past 6,
     quarter to 7; 1 to 12 without am/pm is the sooner of the two. DAY: today, tonight, tomorrow
     (morning ...), this evening, in the morning, at night ("tonight at 7" said at 21:00 has passed).
   setting (SETTINGS): with/at N degrees, with N, with the temperature (set) at N, at power N, with fan
     auto ...; a part of its own (SETTING_PARTS): set it to 22, 22 degrees, power 3, fan auto ...

   What fits together (else nothing is done): one timer; a switch now with "for"; a switch now, then
   a timer the other way; an off and an on timer (not at the same minute; an on said first must not
   come after the off; "back on" or a 12-hour guess must not come before the off); settings now and
   an off timer; settings with an on timer (said with it, after it, or anywhere when nothing is
   switched now); cancels with any of these; questions alone. "at 13" to "at 23" on an on timer is a
   time only when something else in the sentence makes it one. Every reading of the sentence must
   give the same commands.
"""

import datetime as dt
import re

from . import timespec, voice_plain


class NotUnderstood(Exception):
    def __init__(self, what="", why=None, timed=False):
        super().__init__(what)
        self.why = why                  # said instead of the hint: "that time has passed"
        self.timed = timed              # a sentence with a time: the hint is a timer


# -- the words of a sentence, and which path it takes -------------------------------------------------
ONES = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
        "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
        "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19}
TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80,
        "ninety": 90}
NOT = {"dont": "do not", "doesnt": "does not", "didnt": "did not", "isnt": "is not", "wont": "will not",
       "cant": "can not", "cannot": "can not", "wasnt": "was not", "arent": "are not", "shouldnt": "should not"}


def _digits(words):
    """'twenty one' -> 21, 'six oh five' -> 6 05, 'twenty two point five' / 'seven and a half' -> 22.5 / 7.5."""
    out, i = [], 0
    while i < len(words):
        w, nxt = words[i], words[i + 1] if i + 1 < len(words) else ""
        if w in TENS or w in ONES:
            value, i = TENS.get(w, ONES.get(w)), i + 1
            if w in TENS and 1 <= ONES.get(nxt, 0) <= 9:
                value, i = value + ONES[nxt], i + 1
            out.append(str(value))
        elif w == "oh" and out and out[-1].isdigit() and 1 <= ONES.get(nxt, 0) <= 9:
            out.append(f"0{ONES[nxt]}")
            i += 2
        else:
            out.append(w)
            i += 1
    t = re.sub(r"\b(\d+) point (\d)\b", r"\1.\2", " ".join(out))
    return re.sub(r"\b(\d+) and a half\b", r"\1.5", t)


def _words(text):
    """The sentence as words: lower case, numbers in digits ("22", "22.5"), clock times as "6:30" (also
    said "6.30"), and ",", "." or "?" between parts."""
    t = re.sub(r"(?<![A-Za-z])([AaPp])\. ?[Mm]\.(?=\s+[A-Z])", r"\1m .", text or "")   # "6 a.m. Turn": a new sentence
    t = " ".join(t.lower().split())                            # also the narrow space of iOS before "PM"
    t = t.replace("°", " degrees ").replace("º", " degrees ")
    t = re.sub(r"(\d),(\d)", r"\1.\2", t)                     # 23,5 -> 23.5
    t = re.sub(r"(?<![a-z])([ap])\. ?m\b\.?", r"\1m", t)      # a.m. -> am
    t = re.sub(r"(\d)(am|pm|h|hrs?|hours?|mins?|minutes?)\b", r"\1 \2", t)      # 6pm -> 6 pm, 2h -> 2 h
    t = re.sub(r"\b(\d{1,2})\.([0-5]\d)\b(?![.:]\d)", r"\1:\2", t)              # 6.30 -> 6:30
    t = re.sub(r"\bwon[’']t\b", "will not", t)
    t = re.sub(r"\bcan[’']t\b", "can not", t)
    t = re.sub(r"n[’']t\b", " not", t)
    t = re.sub(r"[’']", "", t)                           # what's -> whats, o'clock -> oclock
    t = re.sub(r"(?<!\d)\.|\.(?!\d)", " . ", t)                # full stops, not decimal points
    t = re.sub(r"(?<!\d):|:(?!\d)", " ", t)                    # 6:30 stays a time
    t = re.sub(r"[,;!]", " , ", t).replace("?", " ? ")
    t = re.sub(r"[^\w\s.,:?]|_", " ", t)                       # hyphens and the rest
    return _digits(" ".join(NOT.get(x, x) for x in t.split()).split()).split()


def _num(x):
    return float(x) if re.fullmatch(r"\d+(?:\.\d+)?", x) else None


def _stop_between(w, one_digit):
    """A full stop between two numbers: "power 3. 22 degrees" (two parts), or with one digit after it
    "set it to 21. 5 degrees" (21, 21.5 or 5?)."""
    return any(x == "." and _num(w[k - 1]) is not None and _num(w[k + 1]) is not None and
               (len(w[k + 1]) == 1) == one_digit for k, x in enumerate(w[1:-1], 1))


SIGNALS = set("""noon midnight midday oclock clock minute minutes min mins hour hours hr hrs second seconds sec
    secs day days week weeks fortnight today tonight tonite tomorrow morning afternoon evening night weekend
    weekday weekdays monday tuesday wednesday thursday friday saturday sunday later soon sooner until till til
    past quarter while meanwhile afterwards shortly eventually overnight bedtime breakfast lunch dinner supper
    sunrise sunset dawn dusk early earlier late every daily hundred ish time times sometime some when whenever
    once if unless before timer timers alarm alarms countdown remind reminder schedule scheduled program
    programme programmed wake waking cancel cancelled canceled delete remove clear skip undo abort forget scrap
    disable not never nor again restart relight reignite nightfall daybreak sundown sunup eve christmas xmas holiday
    holidays sharp precisely promptly latest earliest dot""".split())
DURATION_START = {"a", "an", "half", "quarter", "few", "couple", "several", "another", "about", "around", "roughly",
                  "approximately", "maybe"}
DEGREES = {"degrees", "degree", "celsius"}
OFF_WORDS = {"off", "stop", "shut", "extinguish", "out", "down"}
SETTING_WORDS = {"power", "level", "fan", "fans", "speed", "flame", "temperature", "temp", "target", "setpoint",
                 "ventilation", "blower", "intensity"}           # "fan at 3", "power at 4": not a time
TEMP_WORDS = {"temperature", "temp", "target", "setpoint", "heat"}
AT_WORDS = {"level", "power", "full", "max", "maximum", "min", "minimum", "lowest", "highest", "speed", "fan",
            "high", "low", "medium", "the", "a", "my", "home", "least", "all", "once", ""}
QUESTION_START = {"will", "would", "is", "are", "does", "do", "did", "was", "were", "has", "have", "had", "should",
                  "shall", "can", "could", "may", "might", "why", "how", "hows", "what", "whats", "which", "where"}
SWITCH_WORDS = set("""turn turns turned turning switch switches switched switching set make put start starts started
    stop stops stopped light lights lit ignite shut shuts extinguish fire power go goes going went come comes came
    keep leave""".split())
MODIFIERS = set("""low high min minimum max maximum lowest highest full medium middle up down lower raise increase
    reduce decrease higher more less""".split())        # "on low power at 4", "turn up the temperature at 6"
STOVE_WORDS = SWITCH_WORDS | SETTING_WORDS | TEMP_WORDS | {"on", "off", "up", "it", "stove", "fire", "warm", "warmer",
                                                           "colder", "cooler", "heating", "degrees"}
LEAD_SKIP = {"ok", "okay", "so", "well", "but", "oh", "hey", "siri", "and", "then", "please"}


def _asks(w, i):
    """Does the part at i ask about switching ("will it turn off", "did it stop", "is it going to go
    out")? The lenient parser would switch for these."""
    while i < len(w) and w[i] in LEAD_SKIP:
        i += 1
    if i >= len(w) or w[i] not in QUESTION_START or w[i] in ("can", "could", "will", "would") and \
            w[i + 1:i + 2] == ["you"]:
        return False                                 # (a request: "can you turn it on")
    end = next((k for k in range(i, len(w)) if w[k] in (",", ".", "?")), len(w))
    rest = set(w[i + 1:end])
    return bool(rest & SWITCH_WORDS) or w[i] not in ("is", "are", "does", "how", "what", "whats") and \
        bool(rest & {"on", "off", "out", "down"})


def _timed(w):
    """Does the sentence (words) say a time, a timer, a cancel, "not" or "again"? A bare "at N" is a time
    with 1 to 12, with minutes ("at 18 15"), with an off word, with another temperature ("turn it on at
    19. 22 degrees", "turn on to 21 at 18") or alone
    between full stops; "please turn it on at 21" is 21 °C, as always ("at N degrees", "power at 4": never
    a time). Also: a question about switching, a full stop between two numbers."""
    temperatures = {k for k, x in enumerate(w) if _num(x) is not None and (   # "22 degrees", "set it to 22"
        w[k + 1:k + 2] and w[k + 1] in DEGREES or TEMP_WORDS & set(w[max(k - 3, 0):k]) or
        w[k - 1:k] == ["to"] and not SETTING_WORDS & set(w[max(k - 3, 0):k]))}   # (not "set the fan to 3")
    off = bool(OFF_WORDS & set(w))
    if _stop_between(w, False):
        return True                                  # "power 3. 22 degrees": never 3 °C and the 22 lost
    starts = {0} | {i + 1 for i, x in enumerate(w) if x in (",", ".", "?")}
    clause = 0                                       # where the part of the sentence at i starts
    for i, x in enumerate(w):
        prev, nxt = w[i - 1] if i else "", w[i + 1] if i + 1 < len(w) else ""
        after, n = w[i + 2] if i + 2 < len(w) else "", _num(nxt)
        if x in (",", ".", "?", "and", "then"):
            clause = i + 1
        if x in SIGNALS or ":" in x or re.fullmatch(r"\d+ish|[a-z]+time", x) or (x, nxt) in (
                ("how", "long"), ("what", "time"), ("no", "need"), ("back", "on"), ("back", "off")) or \
                x in ("am", "pm") and "i" not in (prev, nxt) or x == "h" and _num(prev) is not None:
            return True                              # (not "i am cold")
        if x in ("in", "for", "within", "after") and (n is not None or nxt in DURATION_START) or \
                x == "after" and nxt != "all":
            return True                              # (not "turn it on after all")
        if x in ("by", "before", "around", "about", "approximately", "roughly", "towards", "toward", "near",
                 "nearly") and n is not None and after not in DEGREES or x == "half" and n is not None or \
                x in ("to", "past") and _num(prev) is not None and n is not None or \
                (x, nxt) == ("close", "to") and _num(after) is not None or \
                x in ("by", "towards", "toward") and n is None and nxt not in ("a", "an", "half", "the", "one", ""):
            return True                              # "by 7", "half six", "ten to seven", "close to 7", "by nightfall"
        if x == "at" and (nxt in ("about", "around", "roughly", "approximately", "exactly", "like", "maybe", "say")
                          or n is None and nxt not in AT_WORDS or
                          nxt == "the" and after not in AT_WORDS | SETTING_WORDS | {"same", "current", "normal"}):
            return True                              # "at about 7", "at first light", "at the end of the film"
        setting = prev in SETTING_WORDS and not MODIFIERS & set(w[max(i - 4, 0):i - 1]) and not (  # "power at 4"
            prev in ("fan", "fans", "speed") and n is not None and n > 7)             # (not "the fan at 11")
        if x == "at" and n is not None and after not in DEGREES and not setting and (
                n <= 12 or len(nxt) >= 3 and "." not in nxt or re.fullmatch(r"[0-5]\d", after) or off or
                temperatures - {i + 1} or not STOVE_WORDS & set(w[clause:i]) or
                prev in ("", ",", ".", "?", "then") and after in ("", ",", ".", "?")):
            return True                              # (also "i will be home at 19, turn it on")
        if i in starts and _asks(w, i):
            return True
    return False


# -- 2. a time: the grammar ---------------------------------------------------------------------------
def _match(w, i, tpl, got=()):
    """The ways the template tpl (a list of template words) is said from w[i] -> (end, captured values).
    A template word is: "turn" (that word), "on|off" (one of them), "@on|off" (one of them, captured), a
    name in SUBS (one of its templates) or in SLOTS (a value read by a function, captured). With "?" it
    may be left out (captured as None)."""
    if not tpl:
        yield i, got
        return
    x, rest = tpl[0], tpl[1:]
    name, optional = x.rstrip("?"), x.endswith("?")
    if name in SLOTS:
        if optional:
            yield from _match(w, i, rest, got + (None,))
        for j, v in SLOTS[name](w, i):
            yield from _match(w, j, rest, got + (v,))
    elif name in SUBS:
        if optional:
            yield from _match(w, i, rest, got)
        for sub in SUBS[name]:
            for j, g in _match(w, i, sub, got):
                yield from _match(w, j, rest, g)
    else:
        keep = name.startswith("@")
        if optional:
            yield from _match(w, i, rest, got + (None,) * keep)
        if i < len(w) and w[i] in name.lstrip("@").split("|"):
            yield from _match(w, i + 1, rest, got + (w[i],) * keep)


def _read(w, i, table):
    """The ways one of the table's (template, value or function of the captured values) is said at i
    -> (end, value). A function that gives None: not this."""
    for tpl, make in table:
        for j, got in _match(w, i, tpl):
            value = make(*got) if callable(make) else make
            if value is not None:
                yield j, value


def _clock(h, m=0, ampm=None, word=None):
    """(hour, minute, twelve: said as 1 to 12, ampm, word) of a time of day, or None."""
    if h != int(h) or not (1 <= h <= 12 if ampm else 0 <= h <= 23) or not 0 <= m <= 59:
        return None
    return int(h), int(m), 1 <= h <= 12, ampm, word


def _past(m, h, ampm):                               # "ten past 6"
    return _clock(h, m, ampm) if m in (5, 10, 15, 20, 25, 30) and h in range(1, 13) else None


def _to(m, h, ampm):                                 # "ten to 7", "ten to 12 pm" (11:50)
    if m not in (5, 10, 15, 20, 25) or h not in range(1, 13):
        return None
    if not ampm:
        return _clock((int(h) - 1) or 12, 60 - m)
    h24 = (int(h) % 12 + (12 if ampm == "pm" else 0) - 1) % 24
    return _clock(h24 % 12 or 12, 60 - m, "pm" if h24 >= 12 else "am")


def _minutes(m):
    return int(m) if m == int(m) and 1 <= m <= timespec.MAX_MINUTES else None


def _at_time(day, clock, *later):
    """"tomorrow at 7", "at 7 in the morning tomorrow" -> ("at", clock, (date, part of the day))."""
    days = [d for d in (day,) + later if d]
    if len(days) == 2:                               # "tomorrow ... in the morning": one day
        a, b = sorted(days, key=lambda d: d[0] is None)
        if b[0] is not None or a not in (("tomorrow", "day"), ("today", None)):
            return None
        days = [(a[0], b[1])]
    return ("at", clock, days[0] if days else (None, None)) if len(days) < 2 else None


def _cancel(kind, which=None):
    """"the on timer", "the timer to turn it on" -> a cancel part ("the on timer to turn it off": None)."""
    return None if kind and which else {"kind": "cancel", "cancel": kind or which or "all"}


def _setting(key, cast=None):
    def make(v):
        return (key, v) if cast is None else (key, int(v)) if v == int(v) else None
    return make


def _hour_minute(pattern):
    """A slot for one word that is an hour and a minute: "1830", "6:30" -> (hour, minute, 24-hour: "07:00")."""
    def read(w, i):
        m = re.fullmatch(pattern, w[i]) if i < len(w) else None
        return [(i + 1, (int(m.group(1)), int(m.group(2)), m.group(1)[:-1] == "0"))] if m else []
    return read


def _hm(hm, ampm):
    """"6:30 pm", "6:30" (6:30 or 18:30), "06:30" (only 06:30)."""
    if hm[2] and not ampm:
        return (hm[0], hm[1], False, None, None) if 0 <= hm[0] <= 23 else None
    return _clock(hm[0], hm[1], ampm)


def _fan_value(w, i):
    x = w[i] if i < len(w) else ""
    if x in FAN_WORDS:
        yield i + 1, FAN_WORDS[x]
    elif _num(x) is not None and _num(x) == int(_num(x)):
        yield i + 1, int(_num(x))


FAN_WORDS = {"auto": 7, "automatic": 7, "high": 6, "max": 6, "maximum": 6, "full": 6, "low": 1, "min": 1,
             "minimum": 1, "lowest": 1, "medium": 3, "middle": 3}
SLOTS = {
    "N": lambda w, i: [(i + 1, _num(w[i]))] if i < len(w) and _num(w[i]) is not None else [],
    "MM": lambda w, i: [(i + 1, int(w[i]))] if i < len(w) and re.fullmatch(r"[0-5]\d", w[i]) else [],  # six thirty
    "HHMM": _hour_minute(r"([01]\d|2[0-3])([0-5]\d)"), "H:M": _hour_minute(r"(\d{1,2}):([0-5]\d)"),
    "FANV": _fan_value,
    "CLOCK": lambda w, i: _read(w, i, CLOCKS), "DAY": lambda w, i: _read(w, i, DAYS),
    "DUR": lambda w, i: _read(w, i, DURATIONS), "TIME": lambda w, i: _read(w, i, TIMES),
    "WHICH": lambda w, i: _read(w, i, WHICH),
}
SUBS = {
    "O": ["the stove", "stove", "it", "the fire", "my stove", "the heat"],           # what is switched
    "S": ["the stove", "stove", "it", "my stove", "the fire", "the timer"],          # in a question
    "SS": ["the stove", "stove", "it", "my stove", "the fire"],
    "VB": ["turn|switch|go|come back? on|off", "turn|switch O back? on|off", "go out", "shut off|down", "start up?",
           "stop", "light", "power on|off|down"],
    "VS": ["turns|switches|goes|comes back? on|off", "turns|switches O back? on|off", "goes out", "shuts off|down",
           "starts", "stops", "lights"],
    "TO": ["going to", "gonna", "set to", "supposed to", "scheduled to", "due to"],
    "STATE": ["on|off|burning|running|lit|working"],
    "AMPM": ["@am|pm?"], "OCLOCK": ["oclock", "o clock"], "MINS": ["minutes|minute|mins|min"],
    "HOURS": ["hours|hour|hrs|hr|h"], "DEG": ["degrees celsius?", "degree", "celsius"],
    "TEMP": ["the? temperature|temp|target|heat|setpoint", "a temperature"],
    "POWER": ["the? power|level|flame|fire", "power level"], "FAN": ["the? fan speed?"],
    "TIMER": ["all|both? the|my? @on|off? stove? timer|timers"],
}
CLOCKS = [("noon|midday", (12, 0, False, None, "noon")), ("12 noon|midday", (12, 0, False, None, "noon")),
          ("midnight", (0, 0, False, None, "midnight")), ("12 midnight", (0, 0, False, None, "midnight")),
          ("HHMM", lambda hm: (hm[0], hm[1], False, None, None)), ("H:M AMPM", _hm),
          ("N", lambda h: _clock(h, word="bare")),            # (bare: "at 21" was 21 °C)
          ("N @am|pm", lambda h, ap: _clock(h, 0, ap)), ("N OCLOCK AMPM", lambda h, ap: _clock(h, 0, ap)),
          ("N MM AMPM", _clock), ("half past N AMPM", lambda h, ap: _past(30, h, ap)),
          ("a? quarter past N AMPM", lambda h, ap: _past(15, h, ap)),
          ("a? quarter to N AMPM", lambda h, ap: _to(15, h, ap)), ("N MINS? past N AMPM", _past),
          ("N MINS? to N AMPM", _to)]
DAYS = [("today", ("today", None)), ("tonight", ("today", "tonight")), ("tomorrow", ("tomorrow", "day")),
        ("tomorrow @morning|afternoon|evening|night", lambda p: ("tomorrow", p)),
        ("this @morning|afternoon|evening", lambda p: ("today", p)),
        ("in the @morning|afternoon|evening", lambda p: (None, p)), ("at night", (None, "night"))]
DURATIONS = [("N MINS", _minutes), ("N HOURS", lambda h: _minutes(60 * h)),
             ("N HOURS and a half", lambda h: _minutes(60 * h + 30)),
             ("N HOURS and? N MINS", lambda h, m: _minutes(60 * h + m) if m == int(m) else None),
             ("an|a hour", 60), ("an|a hour and a half", 90),
             ("an|a hour and? N MINS", lambda m: _minutes(60 + m) if m == int(m) else None),
             ("half an|a hour", 30), ("a? half hour", 30), ("a? quarter of an hour", 15), ("a? quarter hour", 15),
             ("3 quarters of an hour", 45), ("a couple of? hours", 120), ("a minute", 1)]
TIMES = [("now|immediately", ("now",)), ("right now|away", ("now",)), ("at once", ("now",)),
         ("straight away", ("now",)),
         ("in|after about|around? DUR", lambda m: ("in", m)), ("for DUR", lambda m: ("for", m)),
         ("for the night|day", ("while",)), ("for today|tonight|now", ("while",)),    # how long it stays off
         ("DAY? at about|around? CLOCK DAY? DAY?", _at_time)]
BARE_SETTINGS = [("N DEG", _setting("setpoint")), ("power level? N", _setting("power", int)),
                 ("level N", _setting("power", int))]
def _loose(n):                                       # "with 22", "set it to 22": not "with 5", "set it to 7"
    return ("setpoint", n) if 13 <= n <= 40 else None


SETTINGS = BARE_SETTINGS + [                         # (with a switch: "with fan 3", never "turn on the fan at 7")
    ("with|at N DEG", _setting("setpoint")), ("with N", _loose),
    ("with TEMP set? at|to|of N DEG?", _setting("setpoint")), ("with|at POWER at? N", _setting("power", int)),
    ("with FAN at|on? FANV", _setting("fan"))]
SETTING_PARTS = [(t, lambda *v, make=make: [make(*v)] if make(*v) else None) for t, make in BARE_SETTINGS + [
    ("FAN at|on? FANV", _setting("fan")),
    ("set it to N DEG", _setting("setpoint")), ("set it to N", _loose), ("set TEMP to N DEG?", _setting("setpoint")),
    ("make it N DEG", _setting("setpoint")), ("make it N", _loose), ("TEMP N DEG?", _setting("setpoint")),
    ("set FAN to FANV", _setting("fan")), ("set POWER to N", _setting("power", int))]]
SWITCHES = [(t + " again?", a) for a, t in (
    ("on", "turn|switch|power back? on O?"), ("on", "turn|switch|put O back? on"), ("on", "start O? up?"),
    ("on", "start up O"), ("on", "light up? O?"), ("on", "ignite O?"), ("on", "fire up O?"), ("on", "fire O up"),
    ("off", "turn|switch|power off O?"), ("off", "turn|switch O off"), ("off", "shut down|off O?"),
    ("off", "shut O down|off"), ("off", "stop O?"), ("off", "put out O?"), ("off", "put O out"),
    ("off", "extinguish O?"), ("off", "power down O?"), ("off", "power O down|off"))]
KEEPS = [("keep O on", "on"), ("keep O off", "off")]                        # only with "for"
ELLIPTIC = [("back? on again?", "on"), ("off again?", "off")]               # after "and" / "then", with a time
WHICH = [(t, lambda a: a) for t in ("to turn|switch O? @on|off O?", "for turning|switching O? @on|off O?",
                                    "that|which will? turn|switch|turns|switches O? @on|off O?")]
CANCELS = [("cancel|delete|remove|clear|stop|kill|disable TIMER WHICH?", _cancel),
           ("turn|switch off TIMER WHICH?", _cancel), ("turn|switch TIMER off", _cancel),
           ("do not turn|switch O? @on|off O?", lambda a: {"kind": "cancel", "cancel": a, "dont": a})]
QUESTIONS = [(q, "timer") for q in (                                       # -> the timers
    "is|are there a|an|any? on|off? timer|timers set?", "is|are the|a|any|my? on|off? timer|timers set|on|off",
    "when does|do|will S VB", "what time does|do|will S VB", "when is|s S TO VB", "what time is|s S TO VB",
    "whens S TO VB", "when is|s the on|off? timer|timers set? for?", "whens the on|off? timer|timers set? for?",
    "what is|are the on|off? timer|timers set? for?", "whats the on|off? timer|timers set? for?",
    "what|which timer|timers is|are set", "how long until|till|before S VS", "TIME? ,|.? will|does S VB TIME?",
    "TIME? ,|.? is|s S TO VB TIME?", "TIME? ,|.? will S be on|off TIME?")] + [(q, True) for q in (   # the state
    "how is|s SS doing?", "hows SS doing?", "what is|s the temperature|temp", "whats the temperature|temp",
    "tell me the temperature|state|status", "status", "is|s SS STATE", "TIME? ,|.? did SS VB TIME?",
    "TIME? ,|.? was SS STATE TIME?", "how long has|have SS been STATE", "how long was SS STATE",
    "how long will the pellets last", "how long until|till|before the pellets run out",
    "how long until|till|before the tank runs out", "how long until|till|before SS runs out of pellets",
    "when will|do|does the pellets run out", "when will|does the tank run out")]
LEADS = [p.split() for p in ("please", "can you", "could you", "would you", "will you", "hey siri", "ok siri", "hey",
                             "siri", "ok", "okay", "i want you to", "id like you to", "i would like you to",
                             "go ahead and", "yes", "yeah", "so", "well", "oh", "but", "alright", "all right",
                             "good morning", "good evening", "good night", "goodnight", "hello", "hi", ",", ".")]
TRAILS = [p.split() for p in ("please", "thanks", "thank you", "thank you siri", "thanks siri", "thank you very much",
                              "thanks a lot", "siri", "good night", "goodnight")]
SEPS = {",", ".", "?", "and", "then", "also"}
MAX_PARTS = 5
for _table in (CLOCKS, DAYS, DURATIONS, TIMES, BARE_SETTINGS, SETTINGS, SETTING_PARTS, SWITCHES, KEEPS, ELLIPTIC,
               WHICH, CANCELS, QUESTIONS):
    _table[:] = [(t.split(), v) for t, v in _table]
for _name in SUBS:
    SUBS[_name] = [s.split() for s in SUBS[_name]]


def _items(w, i, n=0):
    """The times and settings said after a switch -> (end, [("time" | "set", value)])."""
    yield i, []
    if n < 4:
        for table, kind in ((TIMES, "time"), (SETTINGS, "set")):
            for j, v in _read(w, i, table):
                for k, rest in _items(w, j, n + 1):
                    yield k, [(kind, v)] + rest


def _switch_part(w, i, joined):
    """[time [,]] switch (time | setting)* -> (end, part); joined: after "and"/"then" (for "and on at 7")."""
    for j0, (first,) in _match(w, i, ["TIME?", ",|.?"]):
        verbs = [(t, a, "") for t, a in SWITCHES] + [(t, a, "keep") for t, a in KEEPS]
        verbs += [(t, a, "elliptic") for t, a in ELLIPTIC if joined and not first]
        for tpl, action, how in verbs:
            for j1, _ in _match(w, j0, tpl):
                back = bool({"back", "again"} & set(w[j0:j1]))
                for j2, items in _items(w, j1):
                    part = _switch(action, back, how, ([("time", first)] if first else []) + items)
                    if part:
                        yield j2, part


def _switch(action, back, how, items):
    """A switch part, or None when its times and settings do not fit together."""
    times = [t for k, t in items if k == "time"]
    kinds = [t[0] for t in times]
    when = [t for t in times if t[0] in ("in", "at")]
    fors = [t[1] for t in times if t[0] == "for"]
    settings = [s for k, s in items if k == "set"]
    if len(when) > 1 or any(kinds.count(k) > 1 for k in ("for", "now", "while")) or "now" in kinds and when or \
            "while" in kinds and (action == "on" or len(times) > 1 or how) or settings and action == "off" or \
            how == "keep" and (when or not fors) or how == "elliptic" and not when:
        return None                                  # ("turn it off for the night": off now, nothing else)
    return {"kind": "timer" if when else "for" if fors else "now", "action": action, "back": back,
            "when": when[0] if when else None, "for": fors[0] if fors else None, "settings": settings,
            "times": kinds}


def _timer_part(w, i):
    """'set a timer to turn off in 2 hours', 'set a timer for 2 hours to turn off'."""
    for j, (m,) in _match(w, i, "set|start a|the timer for? DUR? to".split()):
        if (w[i + 3] == "for") != (m is not None):
            continue
        for e, part in _switch_part(w, j, False):
            if m is None and part["kind"] == "timer" and part["for"] is None:
                yield e, part
            elif m is not None and part["kind"] == "now" and not part["times"] and not part["back"]:
                yield e, dict(part, kind="timer", when=("in", m))


def _part(w, i, joined):
    yield from _switch_part(w, i, joined)
    yield from _timer_part(w, i)
    yield from _read(w, i, CANCELS)
    for j, settings in _read(w, i, SETTING_PARTS):
        yield j, {"kind": "set", "settings": settings}
    for j, wants in _read(w, i, QUESTIONS):
        yield j, {"kind": "question", "wants": wants}


def _skip(w, i, phrases):
    """Past the filler words at i ("please", "hey Siri", "thanks")."""
    while True:
        j = max((i + len(p) for p in phrases if w[i:i + len(p)] == p), default=i)
        if j == i:
            return i
        i = j


def _readings(w, i=0, n=0, joined=False):
    """Every way to read w[i:] to the last word, as parts -> lists of parts."""
    i = _skip(w, i, LEADS)
    for j, part in _part(w, i, joined):
        j = k = _skip(w, j, TRAILS)
        while k < len(w) and w[k] in SEPS:
            k += 1
        if _skip(w, k, LEADS + TRAILS) == len(w):
            yield [part]
        elif k > j and n + 1 < MAX_PARTS:
            for rest in _readings(w, k, n + 1, bool({"and", "then"} & set(w[j:k]))):
                yield [part] + rest


class _Refused(Exception):
    """Not done; why: the reason said, or None for the hint."""
    def __init__(self, why=None):
        super().__init__(why)
        self.why = why


def _at(clock, day, now):
    """The datetime of a clock time on its day, by the rules of the timers. Raises _Refused."""
    hh, mm, twelve, ampm, word = clock
    date, part = day
    if date == "tomorrow" and now.hour < 5:
        raise _Refused("after midnight “tomorrow” could mean today: say “today” or “in the morning”")
    on = (now + dt.timedelta(days=1)).date() if date == "tomorrow" else now.date() if date == "today" else None
    if twelve and not ampm and part:
        # A part of the day settles a 12-hour time: "tonight at 12:30" and "at 1 tonight" are after
        # midnight, "tomorrow at 12" is noon. (Not "tomorrow at 18:30", noon or 1830.)
        if part == "morning" and hh == 12:
            raise _Refused()                         # "tomorrow morning at 12": midnight or noon?
        if part in ("evening", "tonight", "night") and (hh == 12 or hh <= 4):
            ampm = "am"
        elif part == "day":
            if 1 <= hh <= 4:
                raise _Refused("say am or pm")         # "tomorrow at 2": at night, or in the afternoon?
            ampm = "pm" if hh == 12 else "am"
        else:
            ampm = "am" if part == "morning" else "pm"
    if word == "midnight" and part in ("day", "morning", "afternoon") and date == "tomorrow":
        raise _Refused()                             # "tomorrow at midnight": which one?
    h24 = hh % 12 + (12 if ampm == "pm" else 0) if ampm else hh
    if on and part in ("evening", "tonight", "night") and h24 < 5 and not (date == "today" and now.hour < 5):
        on += dt.timedelta(days=1)                   # after midnight: "tomorrow night at 12", "tonight at 1"
    try:
        return timespec.next_at(hh, mm, now, ampm=ampm, twelve_hour=twelve and not ampm, day=on)
    except ValueError as e:
        raise _Refused(str(e)) from None             # "that time has passed"


def _maybe_degrees(p):
    """An on timer said "at 13" to "at 23" alone: "turn it on at 21" was always 21 °C. It is a time only
    with something that makes it one: a switch the other way, a cancel, "for", "back", a temperature."""
    when = p["when"]
    return p["action"] == "on" and when[0] == "at" and when[1][4] == "bare" and when[1][0] >= 13 and \
        when[2] == (None, None) and p["for"] is None and not p["back"]


def _meaning(parts, asked, now):
    """The parts of one reading -> (commands, wants). Raises _Refused when they do not fit together."""
    questions = [p for p in parts if p["kind"] == "question"]
    if questions:                                    # questions alone, never with a command
        if len(questions) < len(parts):
            raise _Refused()
        return [], True if any(p["wants"] is True for p in questions) else "timer"
    if asked:
        raise _Refused()                             # "turn it on at 7?": a command, or a question?
    cancels = {p["cancel"] for p in parts if p["kind"] == "cancel"}
    donts = {p.get("dont") for p in parts}
    parts = [p for p in parts if p["kind"] != "cancel"]
    switches = [p for p in parts if p["kind"] != "set"]
    shape = [p["kind"] for p in switches]
    if shape not in ([], ["now"], ["for"], ["timer"], ["now", "timer"], ["timer", "timer"]) or \
            len(switches) == 2 and switches[0]["action"] == switches[1]["action"] or \
            any(p["action"] in donts for p in switches):
        raise _Refused()                             # "turn on at 7 and turn it off", "don't turn it on, turn it on"
    if shape == ["timer"] and _maybe_degrees(switches[0]) and not cancels and \
            all(k != "setpoint" for p in parts for k, _ in p["settings"]):
        raise _Refused()                             # "good night, turn it on at 21": 21 °C, or 21:00?
    on_timer = next((p for p in switches if p["kind"] == "timer" and p["action"] == "on"), None)
    now_switch = next((p for p in switches if p["kind"] != "timer"), None)
    settings_now, settings_later, timed = {}, {}, False
    for p in parts:
        if p is on_timer or p["kind"] == "set" and on_timer and (timed or not now_switch):
            settings_later.update(p["settings"])     # "turn on at 6:30 and set the temperature to 22"
        elif p["kind"] == "set" and timed:
            raise _Refused()                         # after an off timer, or after "for": now, or later?
        else:
            settings_now.update(p["settings"])
        timed = timed or p["kind"] in ("timer", "for")
    commands = [("cancel", "all" if len(cancels) > 1 else cancels.pop())] if cancels else []
    commands += [(k, settings_now[k]) for k in ("setpoint", "power", "fan") if k in settings_now]
    if now_switch:
        commands.append((now_switch["action"], None))
    timers, guesses, told = [], 0, 0                 # (spec, back, a 12-hour guess) in the order said
    for p in switches:
        if p["kind"] == "for":
            timers.append(({"action": "off" if p["action"] == "on" else "on", "in": p["for"]}, False, False))
        elif p["kind"] == "timer":
            spec, guess = {"action": p["action"]}, False
            if p["when"][0] == "in":
                spec["in"] = p["when"][1]
            else:
                clock, day = p["when"][1:]
                spec["at"] = _at(clock, day, now).strftime("%Y-%m-%dT%H:%M")
                guess = clock[2] and not clock[3] and not day[1]
            if p["for"] is not None:
                spec["for"] = p["for"]
            if p is on_timer:
                spec.update((k, settings_later[k]) for k in ("setpoint", "power", "fan") if k in settings_later)
            timers.append((spec, p["back"], guess))
            if guess:
                guesses += 1
            elif p["kind"] == "timer" and p["when"][0] == "at" and (clock[3] or day != (None, None) or clock[4]
                                                                    in ("noon", "midnight")):
                told += 1
    if guesses and told:
        raise _Refused("say am or pm (or the day) with both times")   # "on at 7 and off at 10 in the morning"
    _clash(timers, now)
    return commands + [("timer", s) for a in ("on", "off") for s, _, _ in timers if s["action"] == a], False


def _clash(timers, now):
    """Timers that do not fit together: two of a kind ("turn off at 11 and turn on at 6:30 for 2 hours":
    which off?), an on and an off at the same minute, an on said first that comes after the off ("turn
    on at 7 and off at 11" at 21:00), or an off said first that comes after the on, when "back"/"again"
    or a 12-hour guess says it ("turn off at 11 and back on at 10"). Raises _Refused."""
    def due(v):                                      # the whole minute, as the hub counts it (also on a DST night)
        if "in" in v:
            return round((now.timestamp() + v["in"] * 60) / 60)
        return round(dt.datetime.strptime(v["at"], "%Y-%m-%dT%H:%M").timestamp() / 60)
    kinds = []
    for v, _, _ in timers:
        for kind in [v["action"]] + (["off" if v["action"] == "on" else "on"] if "for" in v else []):
            if kind in kinds:
                raise _Refused(f"there can be only one {kind} timer")
            kinds.append(kind)
    for i, (v, _, guess_v) in enumerate(timers):
        for w, back, guess_w in timers[i + 1:]:
            if due(w) == due(v):
                raise _Refused("on and off at the same minute")
            if due(w) < due(v) and (v["action"] == "on" or back or guess_v or guess_w):
                raise _Refused(f"the stove would be switched {w['action']} first, and then {v['action']}")


def _parse_timed(w, now):
    """A sentence with a time -> (commands, wants), only when every word is understood, and every reading
    of it means the same. Raises NotUnderstood."""
    said = re.sub(r" ([,?])", r"\1", " ".join("," if x == "." else x for x in w)).strip(" ,?")
    results = {}
    if not _stop_between(w, True):                   # ("21. 5 degrees": which number?)
        asked = "?" in w and not re.search(r"\b(?:please|(?:can|could|would|will) you)\b", " ".join(w))
        for k, parts in enumerate(_readings(w)):
            try:
                r = _meaning(parts, asked, now)
            except _Refused as e:
                r = ("refused", e.why)
            results.setdefault(repr(r), r)
            if len(results) > 1 or k > 200:
                results = {}
                break
    if len(results) != 1:
        raise NotUnderstood(said, timed=True)
    r = next(iter(results.values()))
    if r[0] == "refused":
        raise NotUnderstood(said, r[1], timed=True)
    return r


def parse(text, setpoint=None, now=None):
    """Spoken text -> (commands in a safe order, wants); raises NotUnderstood.

    wants: True to speak the state back (with the timers), "timer" for only the timers, else False.
    setpoint: the stove's current target (or a function that reads it), for "warmer" and "colder".
    now: the hub's time, for "at 6:30".
    Commands: cancel first, then setpoint, power, fan, on or off, the on timer, the off timer.
    """
    w = _words(text)
    if _timed(w):
        return _parse_timed(w, now or dt.datetime.now())
    try:
        return voice_plain.parse(text, setpoint)
    except voice_plain.NotUnderstood as e:
        raise NotUnderstood(str(e)) from None


PLAIN_HINT = "turn on and set the temperature to 22 degrees"
TIMER_HINT = '"turn off in 2 hours", "turn on at 6:30" or "cancel the timer"'


def sorry(text, error):
    what = str(error).strip()
    if not what:
        return f"Sorry, I heard nothing. Try: {PLAIN_HINT}."
    why = getattr(error, "why", None)
    if why:                                          # "that time has passed"
        return f"Sorry, “{what}”: {why}. Nothing was changed."
    hint = TIMER_HINT if getattr(error, "timed", False) else PLAIN_HINT
    return f"Sorry, I did not understand “{what}”. Nothing was changed. Try: {hint}."
