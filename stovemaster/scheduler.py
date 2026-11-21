"""Weekly scheduler.

A schedule is a list of slots. Each slot has days of the week, a start and an
end time (an end at or before the start means "next day") and its own power
level, room-fan level and target temperature.

The scheduler acts only at slot boundaries:

* slot starts -> switch the stove on (if it is off) and apply the slot's
  setpoint, power and fan;
* slot ends and no other slot takes over -> switch the stove off;
* back-to-back or overlapping slots -> the slot that started last wins, its
  settings are applied without switching off in between.

Between boundaries it never reverts what you do by hand. A manual on/off
cancels a start or stop the scheduler is still retrying.

Robustness:

* the current slot is persisted, so a restart in the middle of a slot does not
  switch the stove on again (and a slot that began while the hub was down is
  still started, and a missed end is still applied within off_grace_minutes);
* a start waits while the stove is cooling down / in an unknown state / in
  alarm, and retries when the box does not answer (up to start_wait_minutes);
* it waits for NTP before acting (the Pi has no battery-backed clock).

One-off timers:

* a timer switches the stove on or off once, at a whole minute ("in N minutes"
  or "at HH:MM", at most 7 days ahead). There is at most one on timer and one
  off timer: a new one replaces the one of the same kind, the same request sent
  again changes nothing, and an on and an off timer at the same minute are
  refused. "On for 2 h" is an ON now plus an off timer (set by the Hub);
* an on timer may carry a setpoint, power and fan; values not given are left
  as the stove has them. An off timer takes no settings;
* it waits for the stove like a slot start does (cooling down, unknown state,
  alarm, box not answering; it gives up after start_wait_minutes). An off timer
  counts "already off or cooling" as done, leaves a stove in alarm alone and
  retries a box that does not answer like a slot end;
* at its minute it counts like a command by hand: an off timer stops a slot
  that is starting from lighting the stove, an on timer cancels a pending slot
  switch-off, and an on timer at a slot start sends one ON (the timer's settings
  win, the slot fills the gaps; a slot start or switch-off goes back to the slot
  if the timer is cancelled before it is done, but a switch-off not once the
  timer has sent its ON, even with the box's answer lost, nor after a pause).
  It also stops an earlier timer
  of the other kind, even when it is missed itself. Later slot boundaries still
  act, and each public timer has a note that says so;
* a manual on/off made at or after a timer's time cancels that timer; a timer
  whose time has not come is kept. Timers run while the schedule is paused;
* timers are stored with absolute times (epochs: "in 2 h" means 2 real hours).
  After a restart a timer still fires up to max(start_wait_minutes, 5 min)
  late (on) or max(off_grace_minutes, 5 min) late (off); later than that it is
  dropped as missed. A timer that was still trying sends no command after its
  time is up (start_wait_minutes for on, max(off_grace_minutes, 30 min) for
  off), not even its settings to a stove that burns by then. Nothing fires or
  is missed before the clock is set;
* every step goes to Activity (actor "timer"); failures are notified.
"""

import ctypes
import ctypes.util
import datetime as dt
import logging
import os
import re
import threading
import time

import palazzetti as plz

from . import timespec
from .stove import fan_text, phase_of, status_text, validate_command

log = logging.getLogger("scheduler")

DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
STATE_KEY = "scheduler_state"
ENABLED_KEY = "scheduler_enabled"
TIMERS_KEY = "scheduler_timers"      # JSON list of 0-2 timer records, sorted by due_ts
TIMER_ID_KEY = "scheduler_timer_id"  # last id given out; ids are never reused
TIMER_MAX_AHEAD = 7 * 86400          # seconds
TIMER_GRACE_MIN = 300                # a timer is "missed" only when later than max(grace, 5 min)
NOTE_RELIGHT = 3 * 3600              # off timer: mention a slot that relights within 3 h
NOTE_ADOPT = 24 * 3600               # on timer: mention a slot in force within 24 h that will switch it off
VIA_TEXT = {"lan": " at home", "remote": " online"}
TIMER_SETTINGS = ("setpoint", "power", "fan")

TICK_SECONDS = 20
RETRY_SECONDS = 60
ALARM_RETRY_SECONDS = 300
OFF_RETRY_WINDOW = 1800
CLOCK_WAIT_SECONDS = 600
MAX_ON_TRIES = 3          # CMD ON is re-sent if the stove stays off, at most this often
ON_VERIFY_LIMIT = 600     # off again this long after our ON = someone switched it off


# --------------------------------------------------------------------------
# Slot definitions
# --------------------------------------------------------------------------
def parse_hhmm(text):
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(text or ""))
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ValueError(f"time must be HH:MM, got {text!r}")
    return dt.time(int(m.group(1)), int(m.group(2)))


def days_to_mask(days):
    """[0, 1, 4] / ["Mon", "Fri"] / 31 -> bit mask (bit 0 = Monday)."""
    if isinstance(days, bool):
        raise ValueError("days must be a list of weekdays")
    if isinstance(days, int):
        mask = days
    elif isinstance(days, (list, tuple)):
        mask = 0
        for d in days:
            if isinstance(d, str):
                name = d.strip()[:3].title()
                if name not in DAY_NAMES:
                    raise ValueError(f"unknown day {d!r}")
                d = DAY_NAMES.index(name)
            if isinstance(d, bool) or not isinstance(d, int) or not 0 <= d <= 6:
                raise ValueError(f"unknown day {d!r}")
            mask |= 1 << d
    else:
        raise ValueError("days must be a list of weekdays")
    if not 0 < mask < 128:
        raise ValueError("pick at least one day")
    return mask


def mask_to_days(mask):
    return [i for i in range(7) if mask >> i & 1]


def validate_entry(data):
    """Clean a slot coming from the UI/API; raises ValueError with a readable message."""
    if not isinstance(data, dict):
        raise ValueError("invalid slot")
    name = str(data.get("name") or "").strip()[:40]
    start = parse_hhmm(data.get("start"))
    end = parse_hhmm(data.get("end"))
    if start == end:
        raise ValueError("start and end time must differ")
    try:
        setpoint = validate_command("setpoint", data.get("setpoint"))
        power = validate_command("power", data.get("power"))
        fan = validate_command("fan", data.get("fan"))
    except ValueError as e:
        raise ValueError(str(e).replace("setpoint", "temperature")) from None
    return {
        "name": name,
        "days": days_to_mask(data.get("days")),
        "start_time": start.strftime("%H:%M"),
        "end_time": end.strftime("%H:%M"),
        "power": power,
        "fan": fan,
        "setpoint": setpoint,
        "enabled": bool(data.get("enabled", True)),
    }


def describe(entry):
    return f"power {entry['power']}, fan {fan_text(entry['fan'])}, {entry['setpoint']:g} °C"


def entry_public(e):
    return {
        "id": e["id"],
        "name": e["name"],
        "days": mask_to_days(e["days"]),
        "start": e["start_time"],
        "end": e["end_time"],
        "overnight": parse_hhmm(e["end_time"]) <= parse_hhmm(e["start_time"]),
        "power": e["power"],
        "fan": e["fan"],
        "fan_text": fan_text(e["fan"]),
        "setpoint": e["setpoint"],
        "enabled": e["enabled"],
        "updated_by": e.get("updated_by", ""),
    }


class Occurrence:
    __slots__ = ("entry", "start", "end")

    def __init__(self, entry, start, end):
        self.entry, self.start, self.end = entry, start, end

    @property
    def key(self):
        return f"{self.entry['id']}@{self.start:%Y-%m-%dT%H:%M}"

    @property
    def name(self):
        return self.entry["name"] or f"{self.entry['start_time']}-{self.entry['end_time']}"

    def public(self):
        e = self.entry
        return {
            "id": e["id"], "name": self.name,
            "day": DAY_NAMES[self.start.weekday()],
            "start": self.start.strftime("%H:%M"), "end": self.end.strftime("%H:%M"),
            "start_iso": self.start.isoformat(timespec="minutes"),
            "end_iso": self.end.isoformat(timespec="minutes"),
            "power": e["power"], "fan": e["fan"], "fan_text": fan_text(e["fan"]),
            "setpoint": e["setpoint"],
        }


def occurrences_on(entries, day):
    out = []
    for e in entries:
        if not e["enabled"] or not e["days"] >> day.weekday() & 1:
            continue
        start = dt.datetime.combine(day, parse_hhmm(e["start_time"]))
        end = dt.datetime.combine(day, parse_hhmm(e["end_time"]))
        if end <= start:
            end += dt.timedelta(days=1)
        out.append(Occurrence(e, start, end))
    return out


def active_at(entries, now):
    """The slot in force at `now` (latest start wins when slots overlap)."""
    today = now.date()
    candidates = [o for day in (today - dt.timedelta(days=1), today)
                  for o in occurrences_on(entries, day) if o.start <= now < o.end]
    if not candidates:
        return None
    return max(candidates, key=lambda o: (o.start, o.entry["id"]))


def next_start(entries, now, horizon_days=8):
    today = now.date()
    candidates = [o for i in range(horizon_days)
                  for o in occurrences_on(entries, today + dt.timedelta(days=i)) if o.start > now]
    if not candidates:
        return None
    return min(candidates, key=lambda o: (o.start, -o.entry["id"]))


def _boundaries(entries, t, until):
    """The slot starts and ends after t, up to and including until (sorted)."""
    out = set()
    day = t.date() - dt.timedelta(days=1)
    while day <= until.date():
        for o in occurrences_on(entries, day):
            out.update(b for b in (o.start, o.end) if t < b <= until)
        day += dt.timedelta(days=1)
    return sorted(out)


def chain_end(entries, t, until):
    """When the slots in force at t (back-to-back and overlapping ones included) end, or None."""
    if active_at(entries, t) is None:
        return None
    return next((b for b in _boundaries(entries, t, until) if active_at(entries, b) is None), None)


def relight_after(entries, t, until):
    """(occurrence, time) of the first slot after t that switches the stove on again, or None.

    Counts new starts, back-to-back slots and overlapping slots that resume, not the slot in force at t."""
    cur = active_at(entries, t)
    key = cur.key if cur else None
    for b in _boundaries(entries, t, until):
        occ = active_at(entries, b)
        if occ is not None and occ.key != key:
            return occ, b
    return None


def settings_text(s):
    """'power 3, fan Auto, 22 °C' with only the settings given (the order of describe), or ''."""
    parts = []
    if s.get("power") is not None:
        parts.append(f"power {s['power']}")
    if s.get("fan") is not None:
        parts.append(f"fan {fan_text(s['fan'])}")
    if s.get("setpoint") is not None:
        parts.append(f"{s['setpoint']:g} °C")
    return ", ".join(parts)


def _lower_first(text):
    return text[:1].lower() + text[1:]


def _is_number(v, kind=(int, float)):
    return isinstance(v, kind) and not isinstance(v, bool)


def _is_time(v):
    try:
        dt.datetime.fromtimestamp(v)
        return _is_number(v)
    except (TypeError, ValueError, OverflowError, OSError):
        return False


def _is_timer(t):
    """A stored timer record that the engine can run (the tick and the apps find it by its id)."""
    return (isinstance(t, dict) and t.get("action") in ("on", "off")
            and _is_time(t.get("due_ts")) and _is_number(t.get("id"), int))


def _maybe(check):
    return lambda v: v is None or check(v)


# The optional fields of a stored timer: (check, value to use when the stored one fails it).
_TIMER_FIELDS = {
    "phase": (lambda v: v in ("waiting", "running"), "waiting"),
    "since": (_maybe(_is_number), None), "on_at": (_maybe(_is_number), None), "set_ts": (_maybe(_is_time), None),
    "attempts": (_is_number, 0), "next_try": (_is_number, 0), "on_tries": (_is_number, 0),
    "on_sent": (lambda v: isinstance(v, bool), False),
    "by": (lambda v: isinstance(v, str), ""), "via": (lambda v: isinstance(v, str), ""),
    "error": (lambda v: isinstance(v, str), ""), "logged": (lambda v: isinstance(v, str), ""),
}


def _clean_timer(t):
    """A stored timer with its damaged optional fields put right, so it cannot stop the tick or the status."""
    t = dict(t)
    for k, (check, default) in _TIMER_FIELDS.items():
        if k in t and not check(t[k]):
            t[k] = default
    if "settings" in t:
        s = t["settings"] if isinstance(t["settings"], dict) else {}
        t["settings"] = {}
        for k in TIMER_SETTINGS:
            try:
                if s.get(k) is not None:
                    t["settings"][k] = validate_command(k, s[k])
            except ValueError:
                pass
    return t


def timer_settings(action, settings):
    """A timer's settings, checked and cleaned ({} for none); raises ValueError with a readable message.
    (Also the URL API's check before it sends anything.)"""
    given = {k: v for k, v in (settings or {}).items() if v is not None}
    for k in given:
        if k not in TIMER_SETTINGS:
            raise ValueError(f"unknown setting {k!r}")
    if given and action == "off":
        raise ValueError("A timer that switches the stove off takes no temperature, power or fan.")
    return {k: validate_command(k, given[k]) for k in TIMER_SETTINGS if k in given}


def _same(a, b):
    try:
        return abs(float(a) - float(b)) < 0.05
    except (TypeError, ValueError):
        return False


# --------------------------------------------------------------------------
# Clock
# --------------------------------------------------------------------------
def system_clock_synced():
    """True/False when the kernel knows whether NTP synchronised the clock, None if unknown."""
    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c") or None, use_errno=True)
        buf = ctypes.create_string_buffer(1024)  # struct timex with modes = 0: read only
        state = libc.adjtimex(buf)
        if state >= 0:
            return state != 5  # TIME_ERROR: clock not synchronised
    except (OSError, AttributeError, TypeError):
        pass
    if os.path.exists("/run/systemd/timesync/synchronized"):
        return True
    return None


# --------------------------------------------------------------------------
# Scheduler
# --------------------------------------------------------------------------
class Scheduler:
    def __init__(self, db, stove, cfg=None, notify=None, clock=None, clock_synced=None):
        self.db = db
        self.stove = stove
        self.notify = notify  # notify(subject, body): e-mail the admins
        self.clock = clock or dt.datetime.now
        self.clock_synced = clock_synced or system_clock_synced
        self.off_grace = (cfg.off_grace_minutes if cfg else 120) * 60
        self.start_wait = (cfg.start_wait_minutes if cfg else 30) * 60
        self.wait_for_sync = cfg.wait_for_time_sync if cfg else False
        self.lock = threading.RLock()
        self.clock_ok = not self.wait_for_sync
        self.state = self._load_state()
        self._manual = []
        self._mlock = threading.Lock()
        self._tlock = threading.Lock()        # guards self.timers + the setting write; NEVER held during box I/O
        self.timers = self._load_timers()
        self.on_change = None                 # set by the Hub: called after the scheduler thread changed timers
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = None

    # -- persistence -----------------------------------------------------------
    def _load_state(self):
        st = self.db.get_setting(STATE_KEY, None)
        return st if isinstance(st, dict) else {"key": None, "off": None}

    def _save(self, st):
        self.state = st
        self.db.set_setting(STATE_KEY, st)

    def _load_timers(self):
        timers = self.db.get_setting(TIMERS_KEY, [])
        if not isinstance(timers, list):
            return []
        return sorted((_clean_timer(t) for t in timers if _is_timer(t)), key=lambda t: t["due_ts"])

    def _save_timers(self, timers):
        """Callers hold self._tlock. A new list each time, so readers without the lock never see a half-changed one."""
        self.timers = sorted(timers, key=lambda t: t["due_ts"])
        self.db.set_setting(TIMERS_KEY, self.timers)

    @property
    def enabled(self):
        return bool(self.db.get_setting(ENABLED_KEY, True))

    def set_enabled(self, value):
        self.db.set_setting(ENABLED_KEY, bool(value))
        self.poke()

    # -- thread ----------------------------------------------------------------
    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="scheduler", daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()
        self._wake.set()

    def poke(self):
        """Re-evaluate soon (after a schedule edit or a manual command)."""
        self._wake.set()

    def _wait_for_clock(self):
        if not self.wait_for_sync:
            self.clock_ok = True
            return
        deadline = time.monotonic() + CLOCK_WAIT_SECONDS
        warned = False
        while not self._stop.is_set():
            synced = self.clock_synced()
            if synced is None or synced:
                break
            if time.monotonic() > deadline:
                log.warning("clock still not synchronised after %d min - running the schedule anyway",
                            CLOCK_WAIT_SECONDS // 60)
                self._event("clock", "System clock not synchronised (no NTP?) - schedule runs on local time",
                            ok=False)
                break
            if not warned:
                log.info("waiting for the system clock to be synchronised before running the schedule")
                warned = True
            self._stop.wait(5)
        self.clock_ok = True

    def _run(self):
        self._wait_for_clock()
        while not self._stop.is_set():
            wait = TICK_SECONDS
            try:
                self.tick()
                wait = self._next_wait()
            except Exception:  # never let the scheduler thread die
                log.exception("scheduler tick failed")
            self._wake.wait(wait)
            self._wake.clear()

    def _next_wait(self):
        """TICK_SECONDS, or less when a timer falls due sooner (so it fires within about a second)."""
        now_ts = self.clock().timestamp()
        wakes = [max(t["due_ts"], t.get("next_try", 0)) for t in self.timers]
        wakes = [w for w in wakes if w > now_ts - 60]
        return TICK_SECONDS if not wakes else min(TICK_SECONDS, max(0.5, min(wakes) - now_ts + 0.5))

    # -- events ----------------------------------------------------------------
    def _event(self, action, detail, ok=True, actor="scheduler"):
        (log.info if ok else log.warning)("%s: %s", action, detail)
        try:
            self.db.log_event(actor, "scheduler", action, detail, ok)
        except Exception:
            log.exception("could not write event")

    def _notify(self, subject, body):
        if self.notify:
            try:
                self.notify(subject, body)
            except Exception:
                log.exception("notification failed")

    # -- manual commands ---------------------------------------------------------
    def notify_manual(self, action):
        """Called after a user switched the stove on/off by hand."""
        if action not in ("on", "off"):
            return
        with self._mlock:
            self._manual.append((action, self.clock().timestamp()))
        self.poke()

    def _apply_manual(self, st):
        with self._mlock:
            actions, self._manual = self._manual, []
        changed = False
        for action, ts in actions:
            # A timer whose time has come yields to a command made at or after it (not to an earlier one).
            # A slot start it had taken over goes back to the slot, which then sees the command below.
            with self._tlock:
                gone = [t for t in self.timers if ts >= t["due_ts"]]
                if gone:
                    self._save_timers([t for t in self.timers if ts < t["due_ts"]])
            for t in gone:
                self._event("manual", f"Stove switched {action} by hand - "
                                      f"{_lower_first(self._timer_label(t))} cancelled", actor="timer")
                if st.get("timer") == t["id"]:
                    st.update(phase="pending", timer=None)
                changed = True
            off = st.get("off")
            if off and ts >= off.get("due_ts", 0):
                self._event("manual", f"Stove switched {action} by hand - "
                                      f"not switching off for slot '{off['name']}'")
                st["off"] = None
                changed = True
            if st.get("off_held") and ts >= st["off_held"].get("due_ts", 0):
                st["off_held"] = None   # (a slot switch-off a timer had taken over: never given back now)
                changed = True
            if (action == "off" and st.get("key") and st.get("phase") == "pending"
                    and ts >= st.get("start_ts", 0)):
                self._event("manual", f"Stove switched off by hand - slot '{st['name']}' will not start it")
                st["phase"] = "overridden"
                changed = True
        return changed

    # -- the state machine -----------------------------------------------------
    def tick(self, now=None):
        timers_before = self.timers
        with self.lock:
            now = now or self.clock()
            ts = now.timestamp()
            st = dict(self.state)
            enabled = self.enabled
            entries = self.db.schedule_entries()
            occ = active_at(entries, now) if enabled else None
            changed = False

            if occ is not None and occ.key != st.get("key"):
                window = [occ.start.isoformat(timespec="minutes"), occ.end.isoformat(timespec="minutes")]
                if st.get("key") and [st.get("start"), st.get("end")] == window:
                    # Same time window under a new id (slot re-created, schedule re-imported):
                    # adopt it, do not switch anything.
                    st.update(key=occ.key, entry_id=occ.entry["id"], name=occ.name)
                    changed = True
                elif window not in st.get("done", []):
                    # (a finished occurrence is never entered again, e.g. when the clock
                    # goes back an hour at the end of daylight saving time)
                    st = self._enter_slot(occ, ts, st)
                    changed = True
            elif occ is None and st.get("key"):
                st = self._leave_slot(st, entries, now, ts, enabled)
                changed = True

            if not enabled and st.get("off"):
                self._event("paused", f"Schedule paused - not switching off for slot '{st['off']['name']}'")
                st["off"] = None
                changed = True
            if not enabled and st.get("off_held"):
                st["off_held"] = None   # (the same for one a timer holds: not given back after a resume)
                changed = True
            if self._apply_manual(st):
                changed = True
            if self._timers_tick(st, ts):
                changed = True
            if st.get("timer") and not self._timer_alive({"id": st["timer"]}):
                # The timer that had taken over this slot start was cancelled or replaced before it
                # was done: the slot starts the stove as usual.
                st.update(phase="pending", timer=None)
                changed = True
            held = st.get("off_held")
            if held and not self._timer_alive({"id": held.get("timer")}):
                # The same for a slot's switch-off that a timer had taken over (while the box did not
                # answer): the slot switches the stove off as usual.
                st["off_held"] = None
                if enabled and not st.get("key") and not st.get("off"):
                    st["off"] = {k: v for k, v in held.items() if k != "timer"}
                changed = True
            if occ is not None and st.get("phase") == "pending" and ts >= st.get("next_try", 0):
                self._try_start(occ, st, ts)
                changed = True
            if st.get("off") and ts >= st["off"].get("next_try", 0):
                self._try_off(st, ts)
                changed = True
            if changed:
                self._save(st)
        if self.timers is not timers_before and self.on_change:
            try:
                self.on_change()   # the Hub re-publishes the status (outside self.lock)
            except Exception:
                log.exception("timer change hook failed")

    def _enter_slot(self, occ, ts, old):
        if old.get("off"):
            log.info("slot %r starts, cancelling the pending switch-off of %r", occ.name, old["off"]["name"])
        return {
            "key": occ.key,
            "entry_id": occ.entry["id"],
            "name": occ.name,
            "start": occ.start.isoformat(timespec="minutes"),
            "end": occ.end.isoformat(timespec="minutes"),
            "start_ts": occ.start.timestamp(),
            "phase": "pending",
            "on_sent": False,
            "attempts": 0,
            "next_try": 0,
            "since": ts,
            "error": "",
            "logged": "",
            "off": None,
            "done": old.get("done", []),
        }

    def _leave_slot(self, st, entries, now, ts, enabled):
        name = st.get("name") or "slot"
        idle = {"key": None, "off": None, "done": st.get("done", [])}
        if not enabled:
            self._event("paused", f"Schedule paused during slot '{name}' - stove left as it is")
            return idle
        end = self._effective_end(st, entries)
        if end is None or end > now:
            self._event("slot end", f"Slot '{name}' was changed or removed while running - stove left as it is")
            return idle
        idle["done"] = (idle["done"] + [[st.get("start"), st.get("end")]])[-5:]  # recently finished windows
        late = (now - end).total_seconds()
        if late > self.off_grace:
            self._event("slot end", f"Missed the end of slot '{name}' ({end:%a %H:%M}, hub was not running) "
                                    "- stove left as it is", ok=False)
            return idle
        idle["off"] = {"name": name, "due": end.isoformat(timespec="minutes"), "due_ts": end.timestamp(),
                       "since": ts, "attempts": 0, "next_try": 0, "error": "", "logged": ""}
        return idle

    @staticmethod
    def _effective_end(st, entries):
        """End of the remembered slot according to the *current* schedule, or None if it changed."""
        e = next((x for x in entries if x["id"] == st.get("entry_id")), None)
        if e is None or not e["enabled"]:
            return None
        try:
            start = dt.datetime.fromisoformat(st["start"])
        except (KeyError, TypeError, ValueError):
            return None
        if not e["days"] >> start.weekday() & 1 or parse_hhmm(e["start_time"]) != start.time():
            return None
        end = dt.datetime.combine(start.date(), parse_hhmm(e["end_time"]))
        if end <= start:
            end += dt.timedelta(days=1)
        return end

    def _retry(self, st, ts, delay, reason, ok=False):
        """A start attempt did not finish: try again later, or give up after start_wait."""
        st["error"] = reason
        if ts - st.get("since", ts) > self.start_wait:
            st["phase"] = "gave_up"
            msg = f"Slot '{st['name']}': gave up starting the stove after {self.start_wait // 60} min ({reason})"
            self._event("slot start", msg, ok=False)
            self._notify("Stove schedule: slot could not start", msg)
            return
        st["next_try"] = ts + delay
        if st.get("logged") != reason:  # log each distinct problem once
            st["logged"] = reason
            self._event("slot start", f"Slot '{st['name']}': {reason} - will retry", ok=ok)

    def _apply_settings(self, e, d):
        for name, field in (("setpoint", "SETP"), ("power", "PWR"), ("fan", "F2L")):
            v = e.get(name)   # a timer leaves out what it does not change (slots always have all three)
            if v is not None and not _same(d.get(field), v):
                self.stove.command(name, v, refresh=False)

    def _try_start(self, occ, st, ts):
        e = occ.entry
        st["attempts"] = st.get("attempts", 0) + 1
        try:
            d = self.stove.read_status()
        except plz.PalazzettiError as ex:
            return self._retry(st, ts, RETRY_SECONDS, f"cannot read the stove status ({ex})")
        code = d.get("STATUS")
        phase = phase_of(code)
        if phase == "alarm":
            return self._retry(st, ts, ALARM_RETRY_SECONDS, f"stove reports {status_text(code)}")
        if phase == "shutdown" and st.get("on_sent"):
            # It lit after our ON and was switched off again (on the stove or elsewhere).
            st["phase"] = "overridden"
            self._event("slot start", f"Slot '{st['name']}': the stove was switched off again after the slot "
                                      "lit it - leaving it off")
            return
        if phase in ("shutdown", "unknown"):
            return self._retry(st, ts, RETRY_SECONDS, f"waiting for the stove ({status_text(code)})", ok=True)

        # A manual "off" may have arrived while we were reading the status.
        self._apply_manual(st)
        if st.get("phase") != "pending":
            return
        try:
            if phase == "off":
                if st.get("on_sent") and ts - st.get("on_at", ts) > ON_VERIFY_LIMIT:
                    st["phase"] = "overridden"
                    self._event("slot start", f"Slot '{st['name']}': the stove is off again after the slot "
                                              "switched it on - leaving it off")
                    return
                if st.get("on_tries", 0) >= MAX_ON_TRIES:
                    st["phase"] = "gave_up"
                    msg = (f"Slot '{st['name']}': the stove did not start after {MAX_ON_TRIES} ON commands "
                           f"(it still reports {status_text(code)})")
                    self._event("slot start", msg, ok=False)
                    self._notify("Stove schedule: the stove did not start", msg)
                    return
                self.stove.command("on", refresh=False)
                st["on_sent"] = True
                st["on_at"] = ts
                st["on_tries"] = st.get("on_tries", 0) + 1
                self._apply_settings(e, d)
                # Check in a minute that it is really lighting before calling it done.
                st["next_try"] = ts + RETRY_SECONDS
                st["error"] = ""
                return
            self._apply_settings(e, d)
        except plz.PalazzettiError as ex:
            return self._retry(st, ts, RETRY_SECONDS, f"stove command failed ({ex})")
        except ValueError as ex:  # a stored value the stove wrapper refuses
            st["phase"] = "gave_up"
            self._event("slot start", f"Slot '{st['name']}': invalid setting ({ex})", ok=False)
            return
        st["phase"] = "done"
        st["error"] = ""
        self.stove.refresh_later()
        how = "switched on" if st.get("on_sent") else "stove already running"
        self._event("slot start", f"Slot '{st['name']}' ({occ.start:%H:%M}-{occ.end:%H:%M}): "
                                  f"{how}, {describe(e)}")

    def _retry_off(self, st, ts, reason):
        """A switch-off attempt failed: try again, or give up once it is too late."""
        off = st["off"]
        off["error"] = reason
        if ts - off.get("due_ts", ts) > max(self.off_grace, OFF_RETRY_WINDOW):
            msg = f"Slot '{off['name']}' ended but the stove could not be switched off ({reason})"
            self._event("slot end", msg, ok=False)
            self._notify("Stove schedule: could not switch the stove off", msg)
            st["off"] = None
            return
        off["next_try"] = ts + RETRY_SECONDS
        if off.get("logged") != reason:
            off["logged"] = reason
            self._event("slot end", f"Slot '{off['name']}': {reason} - will retry", ok=False)

    def _try_off(self, st, ts):
        off = st["off"]
        name = off["name"]
        if ts - off.get("due_ts", ts) > self.off_grace + OFF_RETRY_WINDOW:
            # still pending from before a long outage of the hub: too late now
            self._event("slot end", f"Missed the end of slot '{name}' (hub was not running) - "
                                    "stove left as it is", ok=False)
            st["off"] = None
            return
        off["attempts"] = off.get("attempts", 0) + 1   # always at least one attempt
        try:
            d = self.stove.read_status()
        except plz.PalazzettiError as ex:
            return self._retry_off(st, ts, f"cannot read the stove status ({ex})")
        code = d.get("STATUS")
        phase = phase_of(code)
        if phase in ("off", "shutdown"):
            self._event("slot end", f"Slot '{name}' ended: stove already off")
        elif phase == "alarm":
            self._event("slot end", f"Slot '{name}' ended: stove reports {status_text(code)}, "
                                    "not switching off", ok=False)
        else:
            # A manual "on" after the slot ended keeps the stove running.
            self._apply_manual(st)
            if st.get("off") is None:
                return
            try:
                self.stove.command("off")
            except plz.PalazzettiError as ex:
                return self._retry_off(st, ts, f"switching off failed ({ex})")
            self._event("slot end", f"Slot '{name}' ended: switched off")
        st["off"] = None

    # -- one-off timers: called from Hub threads -------------------------------------
    # These take only self._tlock, never self.lock: a tick holds that during box I/O
    # (up to 15 s per call).
    def set_timer(self, action, due_ts, settings=None, by="", via="", now=None, check=False):
        """Switch the stove on or off once at due_ts (epoch s, rounded to the whole minute).

        It replaces the timer of the same kind. Returns (record, replaced record or None, unchanged);
        raises ValueError with a readable message. check: only raise, set nothing (returns None)."""
        if action not in ("on", "off"):
            raise ValueError("action must be on or off")
        clean = timer_settings(action, settings)
        now = now or self.clock()
        now_ts = now.timestamp()
        due_ts = float(round(due_ts / 60) * 60)
        if due_ts <= now_ts:
            raise ValueError("That time has passed.")
        if due_ts - now_ts > TIMER_MAX_AHEAD + 60:
            raise ValueError("A timer can be at most 7 days ahead.")
        other = "off" if action == "on" else "on"
        with self._tlock:
            if any(t["action"] == other and t["due_ts"] == due_ts for t in self.timers):
                raise ValueError(f"There is already a timer that switches the stove {other} at "
                                 f"{dt.datetime.fromtimestamp(due_ts):%H:%M}.")
            if check:
                return None
            old = next((t for t in self.timers if t["action"] == action), None)
            if (old and old.get("phase") == "waiting" and old["due_ts"] == due_ts
                    and (old.get("settings") or {}) == clean):
                return dict(old), None, True   # the same request again (an app or Siri re-sends it)
            tid = int(self.db.get_setting(TIMER_ID_KEY, 0) or 0) + 1
            self.db.set_setting(TIMER_ID_KEY, tid)
            t = {"id": tid, "action": action, "due_ts": due_ts, "settings": clean,
                 "by": str(by or "")[:60], "via": str(via or "")[:20], "set_ts": now_ts,
                 "phase": "waiting", "since": None, "attempts": 0, "next_try": 0,
                 "error": "", "logged": "", "on_sent": False, "on_at": None, "on_tries": 0}
            self._save_timers([x for x in self.timers if x["action"] != action] + [t])
        self.poke()
        return dict(t), old, False

    def cancel_timers(self, timer_id=None, action=None):
        """Remove the timer with this id, else the timers of this action, else all.

        Returns the removed records ([] = nothing matched); never raises."""
        def hit(t):
            if timer_id is not None:
                return t.get("id") == timer_id
            return action is None or t["action"] == action

        with self._tlock:
            gone = [t for t in self.timers if hit(t)]
            if gone:
                self._save_timers([t for t in self.timers if not hit(t)])
        if gone:
            self.poke()
        return gone

    def timer_public(self, t, now=None, entries=None, enabled=True, timers=None):
        """A timer for the apps and Siri. Absolute times only: no countdown, so the status
        payload stays the same between readings."""
        now = now or self.clock()
        if entries is None:
            entries = self.db.schedule_entries()
        if enabled is None:
            enabled = self.enabled
        if timers is None:
            timers = self.timers
        due = dt.datetime.fromtimestamp(t["due_ts"])
        s = t.get("settings") or {}
        set_at = dt.datetime.fromtimestamp(t["set_ts"]) if t.get("set_ts") else None
        return {
            "id": t.get("id"), "action": t["action"], "at": int(t["due_ts"]),
            "at_iso": due.isoformat(timespec="minutes"), "day": DAY_NAMES[due.weekday()],
            "time": due.strftime("%H:%M"), "when": timespec.when_text(due, now),
            "setpoint": s.get("setpoint"), "power": s.get("power"), "fan": s.get("fan"),
            "fan_text": fan_text(s["fan"]) if s.get("fan") is not None else None,
            "by": t.get("by", ""), "via": t.get("via", ""),
            "set_at": f"{DAY_NAMES[set_at.weekday()]} {set_at:%H:%M}" if set_at else "",
            "phase": t.get("phase", "waiting"), "error": t.get("error", ""),
            "note": self._timer_note(t, now, entries, enabled, timers),
        }

    def timers_public(self, now=None, entries=None, enabled=None):
        now = now or self.clock()
        if entries is None:
            entries = self.db.schedule_entries()
        if enabled is None:
            enabled = self.enabled
        timers = self.timers
        return sorted((self.timer_public(t, now, entries, enabled, timers) for t in timers),
                      key=lambda p: p["at"])

    @staticmethod
    def _timer_note(t, now, entries, enabled, timers):
        """What the weekly schedule does around the timer, as one sentence, or ""."""
        ents = entries if enabled else []
        due = dt.datetime.fromtimestamp(t["due_ts"])

        def w(x):
            return timespec.when_text(x, now)

        if t["action"] == "off":
            # (a slot that ends at the timer's own minute does not count: then the timer switches it off)
            e = chain_end(ents, now, due - dt.timedelta(seconds=1)) if active_at(ents, now) is not None else None
            if e is not None:
                return f"The schedule already switches it off {w(e)}, before the timer."
            r = relight_after(ents, due, due + dt.timedelta(seconds=NOTE_RELIGHT))
            if r:
                return f"Slot '{r[0].name}' switches it on again {w(r[1])}."
            return ""
        if any(x["action"] == "off" and x["due_ts"] > t["due_ts"] for x in timers):
            return ""                      # the off timer says when it ends
        start = None
        if active_at(ents, due) is not None:
            start = due
        else:
            n = next_start(ents, due)
            if n is not None and n.start <= due + dt.timedelta(seconds=NOTE_ADOPT):
                start = n.start
        if start is not None:
            e = chain_end(ents, start, start + dt.timedelta(days=8))
            if e is not None:
                return f"The schedule switches it off {w(e)}."
        return "It keeps burning until you turn it off."

    # -- one-off timers: the scheduler thread ------------------------------------------
    @staticmethod
    def _timer_label(t):
        """'Off timer of Sat 23:00 (set by Ana online)'."""
        due = dt.datetime.fromtimestamp(t["due_ts"])
        kind = "On" if t["action"] == "on" else "Off"
        return (f"{kind} timer of {DAY_NAMES[due.weekday()]} {due:%H:%M} "
                f"(set by {t.get('by') or 'unknown'}{VIA_TEXT.get(t.get('via'), '')})")

    def _timer_alive(self, t):
        return any(x.get("id") == t.get("id") for x in self.timers)

    def _timers_tick(self, st, ts):
        """The timers whose time (or next try) has come. Runs in tick() after the slot boundaries and
        the manual commands, before the slot's own attempts: at its minute a timer has the last word.
        The box is called without self._tlock, so the Hub can set or cancel timers meanwhile."""
        with self._tlock:
            due = [dict(t) for t in self.timers if ts >= t["due_ts"] and ts >= t.get("next_try", 0)]
        if not due:
            return False
        results = {}   # id -> the record to keep, or None when it is finished
        # The later command wins: a timer whose time has come stops the earlier timers of the other
        # kind, also when it is missed itself (it replaces them either way).
        for t in due:
            if t.get("phase") != "waiting":
                continue
            for x in due + list(self.timers):
                if x["action"] != t["action"] and x["due_ts"] < t["due_ts"] and x["id"] not in results:
                    results[x["id"]] = None
                    self._event("timer", f"{self._timer_label(x)}: cancelled, "
                                         f"{_lower_first(self._timer_label(t))} comes after it", actor="timer")
        # Then the timers whose time has just come: missed, or they take over.
        for t in due:
            if t.get("phase") != "waiting" or t["id"] in results:
                continue
            label = self._timer_label(t)
            late = ts - t["due_ts"]
            grace = max(self.start_wait if t["action"] == "on" else self.off_grace, TIMER_GRACE_MIN)
            if late > grace:
                msg = (f"{label}: missed, the hub was not running then ({int(late // 60)} min late) "
                       "- stove left as it is")
                self._event("timer", msg, ok=False, actor="timer")
                self._notify("Stove timer: missed", msg)
                results[t["id"]] = None
                continue
            self._timer_takes_over(t, st)
            t.update(phase="running", since=ts)
        sent = False
        for t in due:
            if t["id"] in results or not self._timer_alive(t):
                continue   # finished above, or cancelled by the Hub meanwhile
            if ts < t.get("next_try", 0):
                results[t["id"]] = t   # it took over a slot ON that is being checked: that check first
                continue
            finished, did_send = (self._timer_on if t["action"] == "on" else self._timer_off)(t, st, ts)
            sent = sent or did_send or bool(t.pop("on_tried", False))   # (an ON whose answer was lost too)
            if did_send and t["action"] == "on":
                # Its ON went out: it has acted, like a command by hand. The slot switch-off it holds
                # stays cancelled (dropped before the ON, see _timer_on), and a slot start it took goes
                # on checking this ON if it gets it back.
                if st.get("timer") == t["id"]:
                    st.update(on_sent=True, on_at=t["on_at"], on_tries=t["on_tries"])
            results[t["id"]] = None if finished else t
            if finished and self._timer_alive(t):
                # Done: the slot start or switch-off it took over stays taken. (Not when the Hub
                # cancelled or replaced it during the box I/O: then tick() gives it back to the slot.)
                if st.get("timer") == t["id"]:
                    st["timer"] = None
                if (st.get("off_held") or {}).get("timer") == t["id"]:
                    st["off_held"] = None
        with self._tlock:
            # Merge by id over the current list: a timer cancelled, replaced or removed by a
            # manual command during the box I/O stays gone.
            keep = []
            for x in self.timers:
                if x.get("id") not in results:
                    keep.append(x)
                elif results[x["id"]] is not None:
                    keep.append(results[x["id"]])
            self._save_timers(keep)
        if sent:
            # Let the box report the result before the slot's own attempt reads it (also a slot start
            # a timer took over: it may get it back when the timer is cancelled).
            if st.get("key") and (st.get("phase") == "pending" or st.get("timer")):
                st["next_try"] = max(st.get("next_try", 0), ts + RETRY_SECONDS)
            if st.get("off"):
                st["off"]["next_try"] = max(st["off"].get("next_try", 0), ts + RETRY_SECONDS)
        return True

    def _timer_takes_over(self, t, st):
        """At its minute a timer counts like a command by hand (the rules of _apply_manual)."""
        due, label = t["due_ts"], self._timer_label(t)
        off, held = st.get("off"), st.get("off_held")
        if off and due >= off.get("due_ts", 0):
            if t["action"] == "on":
                self._event("timer", f"{label}: not switching off for slot '{off['name']}'", actor="timer")
            st["off"] = None
            st["off_held"] = dict(off, timer=t["id"])   # back to the slot if the timer is cancelled before it is done
        elif held and due >= held.get("due_ts", 0):
            held["timer"] = t["id"]   # an earlier timer that held it was just stopped by this one
        # (st["timer"]: an earlier timer took this slot start and was just stopped by this one)
        if (st.get("key") and (st.get("phase") == "pending" or st.get("timer"))
                and due >= st.get("start_ts", 0)):
            verifying = st.get("phase") == "pending" and st.get("on_sent")
            st["timer"] = t["id"]   # the slot gets its start back if the timer is cancelled before it is done
            if t["action"] == "off":
                st["phase"] = "overridden"
                self._event("timer", f"{label}: slot '{st['name']}' will not start the stove", actor="timer")
                return
            # One ON only: the timer's settings win, the slot's fill the gaps.
            st["phase"] = "done"
            e = next((x for x in self.db.schedule_entries() if x["id"] == st.get("entry_id")), None)
            if e is not None:
                t["settings"] = dict({k: e[k] for k in TIMER_SETTINGS}, **(t.get("settings") or {}))
            if verifying:   # the slot's ON is being verified: do not send it twice, wait for that check
                t.update(on_sent=True, on_at=st.get("on_at"), on_tries=st.get("on_tries", 0),
                         next_try=st.get("next_try", 0))
            self._event("timer", f"{label}: it also lights the stove for slot '{st['name']}'", actor="timer")

    def _timer_retry(self, t, ts, delay, reason, ok=False):
        """An on timer did not finish: try again later, or give up after start_wait. -> (finished, False)"""
        label = self._timer_label(t)
        t["error"] = reason
        if ts - (t.get("since") or ts) > self.start_wait:
            msg = f"{label}: gave up switching the stove on after {self.start_wait // 60} min ({reason})"
            self._event("timer", msg, ok=False, actor="timer")
            self._notify("Stove timer: the stove could not be switched on", msg)
            return True, False
        t["next_try"] = ts + delay
        if t.get("logged") != reason:  # log each distinct problem once
            t["logged"] = reason
            self._event("timer", f"{label}: {reason} - will retry", ok=ok, actor="timer")
        return False, False

    def _timer_on(self, t, st, ts):
        """One attempt of an on timer, like _try_start. -> (finished, sent ON)"""
        label = self._timer_label(t)
        t["attempts"] = t.get("attempts", 0) + 1
        try:
            d = self.stove.read_status()
        except plz.PalazzettiError as ex:
            return self._timer_retry(t, ts, RETRY_SECONDS, f"cannot read the stove status ({ex})")
        code = d.get("STATUS")
        phase = phase_of(code)
        if phase == "alarm":
            return self._timer_retry(t, ts, ALARM_RETRY_SECONDS, f"stove reports {status_text(code)}")
        if phase == "shutdown" and t.get("on_sent"):
            # It lit after our ON and was switched off again (on the stove or elsewhere).
            self._event("timer", f"{label}: the stove was switched off again after the timer lit it "
                                 "- leaving it off", actor="timer")
            return True, False
        if phase in ("shutdown", "unknown"):
            return self._timer_retry(t, ts, RETRY_SECONDS, f"waiting for the stove ({status_text(code)})", ok=True)

        # A manual command may have arrived while we were reading the status.
        self._apply_manual(st)
        if not self._timer_alive(t):
            return True, False
        settings = t.get("settings") or {}
        sent = False
        try:
            if phase == "off":
                if t.get("on_sent") and ts - (t.get("on_at") or ts) > ON_VERIFY_LIMIT:
                    self._event("timer", f"{label}: the stove is off again after the timer switched it on "
                                         "- leaving it off", actor="timer")
                    return True, False
                if t.get("on_tries", 0) >= MAX_ON_TRIES:
                    msg = (f"{label}: the stove did not start after {MAX_ON_TRIES} ON commands "
                           f"(it still reports {status_text(code)})")
                    self._event("timer", msg, ok=False, actor="timer")
                    self._notify("Stove timer: the stove did not start", msg)
                    return True, False
                if not t.get("on_sent") and ts - (t.get("since") or ts) > self.start_wait:
                    # Its time ran out while the hub was not running: no ON hours late.
                    return self._timer_retry(t, ts, RETRY_SECONDS, t.get("error") or "the hub was not running")
                # The ON can reach the stove even when the box's answer is lost (a timeout): from here on
                # the timer has acted. The slot switch-off it holds stays cancelled, and the slot waits a
                # minute before its own attempt (on_tried). (The stove read off, so a given-back switch-off
                # could only switch off the stove this ON lit.)
                if (st.get("off_held") or {}).get("timer") == t["id"]:
                    st["off_held"] = None
                t["on_tried"] = True
                self.stove.command("on", refresh=False)
                sent = True
                t.update(on_sent=True, on_at=ts, on_tries=t.get("on_tries", 0) + 1,
                         next_try=ts + RETRY_SECONDS, error="")
                self._apply_settings(settings, d)
                return False, True   # checked in a minute that it is really lighting
            since = t.get("since") or ts   # (not the slot ON it took over: its own settings are not sent yet)
            if (ts - max(t.get("on_at") or ts, since) > ON_VERIFY_LIMIT if t.get("on_sent")
                    else ts - since > self.start_wait):
                # Its time ran out while the hub was not running: the stove burns, and whatever was
                # set on it meanwhile stays as it is.
                how = "the stove is running" if t.get("on_sent") else "stove already running"
                self._event("timer", f"{label}: {how} - too late to change its settings", actor="timer")
                return True, False
            self._apply_settings(settings, d)
        except plz.PalazzettiError as ex:
            finished, _ = self._timer_retry(t, ts, RETRY_SECONDS, f"stove command failed ({ex})")
            return finished, sent
        except ValueError as ex:  # a stored value the stove wrapper refuses
            self._event("timer", f"{label}: invalid setting ({ex})", ok=False, actor="timer")
            return True, sent
        self.stove.refresh_later()
        txt = settings_text(settings)
        if t.get("on_sent"):
            self._event("timer on", f"{label}: switched on" + (", " + txt if txt else ""), actor="timer")
        else:
            self._event("timer", f"{label}: stove already running" + (", " + txt if txt else ""), actor="timer")
        return True, False

    def _timer_retry_off(self, t, ts, reason):
        """An off timer failed: try again, or give up once it is too late. -> (finished, False)"""
        label = self._timer_label(t)
        t["error"] = reason
        if ts - t["due_ts"] > max(self.off_grace, OFF_RETRY_WINDOW):
            msg = f"{label}: the stove could not be switched off ({reason})"
            self._event("timer", msg, ok=False, actor="timer")
            self._notify("Stove timer: could not switch the stove off", msg)
            return True, False
        t["next_try"] = ts + RETRY_SECONDS
        if t.get("logged") != reason:
            t["logged"] = reason
            self._event("timer", f"{label}: {reason} - will retry", ok=False, actor="timer")
        return False, False

    def _timer_off(self, t, st, ts):
        """One attempt of an off timer, like _try_off. -> (finished, sent OFF)"""
        label = self._timer_label(t)
        t["attempts"] = t.get("attempts", 0) + 1
        try:
            d = self.stove.read_status()
        except plz.PalazzettiError as ex:
            return self._timer_retry_off(t, ts, f"cannot read the stove status ({ex})")
        code = d.get("STATUS")
        phase = phase_of(code)
        if phase in ("off", "shutdown"):
            self._event("timer", f"{label}: stove already off", actor="timer")
            return True, False
        if phase == "alarm":
            self._event("timer", f"{label}: stove reports {status_text(code)}, not switching off",
                        ok=False, actor="timer")
            return True, False
        # A manual command may have arrived while we were reading the status.
        self._apply_manual(st)
        if not self._timer_alive(t):
            return True, False
        if ts - t["due_ts"] > max(self.off_grace, OFF_RETRY_WINDOW):
            # Its time ran out while the hub was not running: no OFF hours late.
            return self._timer_retry_off(t, ts, t.get("error") or "the hub was not running")
        try:
            self.stove.command("off")
        except plz.PalazzettiError as ex:
            return self._timer_retry_off(t, ts, f"switching off failed ({ex})")
        self._event("timer off", f"{label}: switched off", actor="timer")
        return True, True

    # -- information for the UI ------------------------------------------------
    def info(self, now=None):
        now = now or self.clock()
        entries = self.db.schedule_entries()
        enabled = self.enabled
        st = self.state
        occ = active_at(entries, now) if enabled else None
        nxt = next_start(entries, now) if enabled else None
        active = None
        if occ is not None:
            active = occ.public()
            if st.get("key") == occ.key:
                active["phase"] = st.get("phase")
                active["error"] = st.get("error", "")
            else:
                active["phase"] = "pending"
        return {
            "enabled": enabled,
            "clock_ok": self.clock_ok,
            "active": active,
            "next": nxt.public() if nxt else None,
            "off_pending": bool(st.get("off")),
            "timers": self.timers_public(now, entries, enabled),
        }

    def covers_now(self, entry, now=None):
        """True if this (saved) slot is the one in force right now."""
        now = now or self.clock()
        occ = active_at(self.db.schedule_entries(), now)
        return occ is not None and occ.entry["id"] == entry["id"]
