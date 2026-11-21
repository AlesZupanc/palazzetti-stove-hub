"""The local API: plain URLs on the home network for Siri Shortcuts, Home Assistant, scripts.

  GET http://stove.local/api/state                        what the stove does (no token needed)
  GET http://stove.local/api/control?token=TOKEN&state=on&temp=23.5&fan=3&level=4
  GET http://stove.local/api/command?token=TOKEN&text=turn on and set the temperature to 23
      a sentence, e.g. dictated to a Siri shortcut (see voice.py for what it understands)

Parameters of /api/control (any combination, at least one):
  state  on | off  (also power=on/off, 1/0, true/false)
  temp   target room temperature in °C (also setpoint, temperature), 5-40
  level  fire power 1-5 (also power=1..5)
  fan    0 (off) .. 5, high, auto (also 6 = high, 7 = auto)
Settings are sent before switching on, so "state=on&temp=22" lights it with 22 °C.
Add format=text for a sentence instead of JSON (Siri can speak it). GET and POST both work;
the secret token may also come as header X-Stove-Token or "Authorization: Bearer TOKEN"
(key= and X-Stove-Key, the first names, still work).

One-off timers, with state=on or state=off (then nothing is switched now):
  in     after this long: 90 (minutes), 90m, 2h, 1.5h, 1h30, 1:30 (1 minute to 24 hours)
  at     at this time: 06:30, 6:30 pm, 1830, noon (the next one), or 2026-11-22T06:30
         (also with Z or +01:00), up to 7 days ahead
         temp, level and fan go with an on timer; an off timer takes none
  for    switch now (or at the timer's time) and back the other way after this long:
         state=on&for=2h = on now and off in 2 hours
  cancel on | off | all  (the on timer, the off timer, or both)
There is one on and one off timer at most: a new one replaces the one of its kind. A timer
param left blank (in=) is refused, so an empty Siri answer never switches anything now.
The reply then also has timers_set, timers_replaced and timers_cancelled; "done" still lists
only the stove commands. Until the hub's clock is set, a new timer is refused with 409.

Why a secret token: without it, any web page opened on a phone or PC at home could switch the
stove on with a hidden link (browsers send such GET requests without asking). The token is
shown on the local dashboard (Online -> API) and with: sudo stove-master api-token.

Programs on the Pi itself (scripts, other services) have a token of their own, the local token:
a file that pi/install.sh writes once ([web] local_token_file). It is never shown and "Make a new
secret token" does not change it, and it only counts for connections from 127.0.0.1 that did not
come through a proxy (lan.py checks that), so it cannot leak to or be used from the home network.
The header X-Stove-Actor (optional) says in the Activity log who made the call.
"""

import datetime as dt
import email.parser
import email.policy
import hmac
import json
import logging
import os
import secrets
import threading
import urllib.parse

from . import timespec
from .stove import fan_text

ON = {"on", "1", "true", "yes", "start"}
OFF = {"off", "0", "false", "no", "stop"}
FAN_WORDS = {"off": 0, "high": 6, "max": 6, "auto": 7}
TOKEN_SETTING = "url_api_key"      # its first name; kept so that existing links keep working
LOCAL_ACTOR = "Local program"      # Activity shows calls with the local token as this
ACTOR_MAX = 40
TIMER_PARAMS = ("in", "at", "for", "cancel")      # a blank one is a mistake, not left out (query())
CANCEL_ALL = {"all", "timer", "timers", "yes", "true", "1"}
EMPTY = {"in": "give a duration such as 90 (minutes), 2h or 1h30", "at": "give a time such as 06:30",
         "for": "give a duration such as 2h", "cancel": "give on, off or all"}

log = logging.getLogger("urlapi")


def api_token(db):
    token = db.get_setting(TOKEN_SETTING)
    if not token:
        token = new_api_token(db)
    return token


def new_api_token(db):
    token = secrets.token_urlsafe(18)
    db.set_setting(TOKEN_SETTING, token)
    return token


class APIError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def parse_commands(params, now=None):
    """Query parameters -> [(action, value)] in the order they should be sent (raises APIError).

    Besides the stove commands: ("cancel", "on" | "off" | "all") and ("timer", the params of
    timer.set, e.g. {"action": "off", "in": 120}). now: the hub's time, for at=."""
    p = {k.lower(): v.strip().lower() for k, v in params.items()}
    known = {"token", "key", "format", "state", "power", "temp", "temperature", "setpoint", "level", "fan",
             "in", "at", "for", "cancel"}
    unknown = sorted(set(p) - known)
    if unknown:
        raise APIError(400, f"unknown parameter {unknown[0]!r} (use state, temp, level, fan, in, at, for, cancel)")
    for k in TIMER_PARAMS:
        if k in p and not p[k]:
            raise APIError(400, f"{k} is empty: {EMPTY[k]}")
    cancel = None
    if "cancel" in p:
        if p["cancel"] in ("on", "off"):
            cancel = p["cancel"]
        elif p["cancel"] in CANCEL_ALL:
            cancel = "all"
        else:
            raise APIError(400, "cancel must be on, off or all")
    switch = None
    level = p.get("level")
    for name in ("state", "power"):
        if name in p:
            v = p[name]
            if v in ON:
                switch = "on"
            elif v in OFF:
                switch = "off"
            elif name == "power" and v.isdigit():
                level = v
            else:
                raise APIError(400, f"{name} must be on or off")
    timed = "in" in p or "at" in p
    if (timed or "for" in p) and not switch:
        raise APIError(400, "in, at and for need state=on or state=off")
    if "in" in p and "at" in p:
        raise APIError(400, "use in or at, not both")
    settings = []
    temp = p.get("temp") or p.get("temperature") or p.get("setpoint")
    if temp:
        settings.append(("setpoint", temp.replace(",", ".")))
    if level:
        settings.append(("power", level))
    if "fan" in p:
        fan = p["fan"]
        settings.append(("fan", FAN_WORDS.get(fan, fan)))
    if switch == "off" and settings and (timed or "for" in p):
        raise APIError(400, "temp, level and fan go with state=on, not with a timer that switches off")
    try:
        back = timespec.parse_duration(p["for"], "for") if "for" in p else None
        spec = None
        if "in" in p:
            spec = {"action": switch, "in": timespec.parse_duration(p["in"], "in")}
        elif "at" in p:
            at = timespec.parse_at(p["at"], now or dt.datetime.now())
            spec = {"action": switch, "at": at.strftime("%Y-%m-%dT%H:%M")}
    except ValueError as e:
        raise APIError(400, str(e)) from None
    out = [("cancel", cancel)] if cancel else []
    if spec:                                       # a timer: nothing is switched now
        spec.update(settings)
        if back:
            spec["for"] = back
        out.append(("timer", spec))
    else:
        out += settings
        if switch:
            out.append((switch, None))
        if back:
            out.append(("timer", {"action": "off" if switch == "on" else "on", "in": back}))
    if not out:
        raise APIError(400, "nothing to do: give state, temp, level, fan or cancel")
    return out


def given_token(params, headers):
    given = (params.get("token") or params.get("key") or headers.get("X-Stove-Token")
             or headers.get("X-Stove-Key") or "")
    auth = headers.get("Authorization") or ""
    if not given and auth.lower().startswith("bearer "):
        given = auth[7:].strip()
    return given


def token_ok(db, params, headers):
    given = given_token(params, headers)
    return bool(given) and hmac.compare_digest(given.encode(), api_token(db).encode())


class LocalToken:
    """The local token: read from its file when first needed and again whenever the file changes
    (a reinstall may write a new one), so the hub never needs a restart for it. No file, an
    unreadable one or a token shorter than 16 characters = no local token."""

    MIN_LENGTH = 16

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self._stamp = None
        self._token = ""

    def get(self):
        if not self.path:
            return ""
        try:
            st = os.stat(self.path)
        except OSError:
            return ""
        # ctime too: chmod/chown change only that, and may make an unreadable file readable
        stamp = (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino)
        with self._lock:
            if stamp != self._stamp:
                try:
                    with open(self.path, encoding="utf-8") as f:
                        token = f.read().strip()
                except (OSError, ValueError) as e:
                    log.warning("cannot read the local API token %s: %s", self.path, e)
                    token = ""
                self._token = token if len(token) >= self.MIN_LENGTH else ""
                self._stamp = stamp
            return self._token

    def matches(self, params, headers):
        token = self.get()
        given = given_token(params, headers)
        return bool(token and given) and hmac.compare_digest(given.encode(), token.encode())


def local_actor(headers):
    """'Local program', or 'Local program (cron job)' with the X-Stove-Actor header (printable, <= 40 characters)."""
    text = " ".join("".join(c for c in headers.get("X-Stove-Actor") or "" if c.isprintable()).split())
    text = text[:ACTOR_MAX].strip()
    return f"{LOCAL_ACTOR} ({text})" if text else LOCAL_ACTOR


def room_temp(state, probes):
    temps = state.get("temps") or {}
    room = probes.get("room") or ("T1" if "T1" in temps else None)
    return temps.get(room) if room else None


def describe_state(state, probes, name="The stove", now=None):
    """One sentence for Siri (and one more for the timers)."""
    timers = describe_timers((state.get("scheduler") or {}).get("timers"), now)
    if state.get("error"):
        return f"{name} cannot be reached: {state['error']}." + (" " + timers if timers else "")
    phase = state.get("phase")
    if state.get("alarm"):
        text = f"{name} reports an alarm: {state.get('status_text')}."
    elif phase == "off":
        text = f"{name} is off."
    elif phase == "shutdown":
        text = f"{name} is cooling down."
    else:
        text = f"{name} is on ({str(state.get('status_text') or 'burning').lower()}), level {state.get('power')}, " \
               f"fan {fan_text(state.get('fan')).lower()}."
    room = room_temp(state, probes)
    if room is not None:
        text += f" Room {room:g} degrees"
        text += f", target {state['setpoint']:g}." if state.get("setpoint") is not None else "."
    elif state.get("setpoint") is not None:
        text += f" Target {state['setpoint']:g} degrees."
    tank = (state.get("pellets") or {}).get("tank")
    if tank:
        if tank.get("empty"):
            text += " The pellet tank is empty."
        else:
            text += f" Pellets: about {tank['left']:g} kilos left, {tank['pct']} percent of the tank."
    return text + (" " + timers if timers else "")


def _setting_text(action, value):
    if action == "setpoint":
        return f"target {float(value):g} degrees"
    if action == "power":
        return f"level {value}"
    if action == "fan":
        return f"fan {fan_text(value).lower()}"
    return None


def _when(t, now):
    """'at 23:00', 'tomorrow at 06:30', 'at 06:30 on Monday' (never "switching on on Monday")."""
    return timespec.when_text(dt.datetime.fromtimestamp(t["at"]), now, spoken=True)


def _instead(t, now):
    """What comes after "instead of": '23:00', 'tomorrow at 06:30', '06:30 on Monday'."""
    when = _when(t, now)
    return when[3:] if when.startswith("at ") else when


def describe_done(commands, results=None, now=None):
    """'OK, target 22 degrees, switching on.' results: what each command answered (the timer.set and
    timer.cancel replies; None for a stove command), for the timers: 'OK, switching on, and off again
    at 23:00, in 2 hours.' and the timer's note as a sentence of its own."""
    parts, notes = _done_parts(commands, results, now)
    return " ".join(["OK, " + ", ".join(parts) + "."] + notes)


def describe_failed(commands, results, now, error, failed=None):
    """The error, after what went through (commands, with what each answered): 'Both timers are
    cancelled, but: <error>', 'Switching off at 23:00, in 2 hours, but switching on failed: <error>'.
    failed: the stove command that failed, if it was one."""
    if not any(r and (r.get("timers_set") or r.get("timers_cancelled")) for r in results):
        return error
    text = ", ".join(_done_parts(commands, results, now)[0])
    action, value = failed or (None, None)
    doing = f"switching {action}" if action in ("on", "off") else \
        f"setting {_setting_text(action, value)}" if action in ("setpoint", "power", "fan") else ""
    return f"{text[:1].upper()}{text[1:]}, but{' ' + doing + ' failed' if doing else ''}: {error}"


def _done_parts(commands, results=None, now=None):
    if results is None:
        results = [None] * len(commands)
    now = now or dt.datetime.now()
    parts, notes, switch, timers = [], [], None, []
    for (action, value), r in zip(commands, results):
        if action == "on" or action == "off":
            parts.append(f"switching {action}")
            switch = action
        elif action == "cancel":
            gone = (r or {}).get("timers_cancelled") or []
            if not gone:
                parts.append("there was no timer" if value == "all" else f"there was no {value} timer")
            elif len(gone) == 1:
                parts.append(f"the timer to switch {gone[0]['action']} {_when(gone[0], now)} is cancelled")
            else:
                parts.append("both timers are cancelled")
        elif action == "timer":
            replaced = (r or {}).get("timers_replaced") or []
            timers += [(t, replaced) for t in (r or {}).get("timers_set") or []]
        elif _setting_text(action, value):
            parts.append(_setting_text(action, value))
    # The timers last, in the order they come: "switching off at 23:00, in 2 hours, and on again
    # tomorrow at 06:30" (also when the sentence said the on timer first).
    for i, (t, replaced) in enumerate(sorted(timers, key=lambda x: x[0]["at"])):
        a = t["action"]
        text = (f"and {a} again " if switch and switch != a else f"switching {a} ") + _when(t, now)
        if i == 0:
            text += ", in " + timespec.span_text(t["at"] - now.timestamp())
        extra = [_setting_text(k, t[k]) for k in ("setpoint", "power", "fan") if t.get(k) is not None]
        if extra:
            text += ", with " + ", ".join(extra)
        old = [o for o in replaced if o["action"] == a and o["at"] != t["at"]]
        if old:
            text += ", instead of " + _instead(old[0], now)
        parts.append(text)
        if t.get("note"):
            notes.append(t["note"])
        switch = a
    return parts, notes


def describe_timers(timers, now=None, subject="It"):
    """'It switches off at 23:00, in 1 hour 58 minutes.' ('' without timers)."""
    now = now or dt.datetime.now()
    parts = []
    for t in timers or ():
        if t.get("phase") == "waiting" and t["at"] > now.timestamp():
            parts.append(f"switches {t['action']} {_when(t, now)}, in {timespec.span_text(t['at'] - now.timestamp())}")
        else:
            parts.append(f"is switching {t['action']} now" + (f": {t['error']}" if t.get("error") else ""))
    return f"{subject} " + ", and ".join(parts) + "." if parts else ""


def render(payload, text, fmt):
    if fmt == "text":
        return "text/plain; charset=utf-8", text
    return "application/json", json.dumps(dict(payload, say=text), default=str)


def _pairs(qs):
    """parse_qsl without the blank values, except for the timer params: "state=off&in=" (a Siri answer
    left empty) must be refused, not switch off now."""
    return [(k, v) for k, v in urllib.parse.parse_qsl(qs, keep_blank_values=True) if v or k.lower() in TIMER_PARAMS]


def query(path_qs, body=b"", ctype=""):
    """Parameters from the URL and, for a POST, a form or JSON body."""
    params = dict(_pairs(urllib.parse.urlsplit(path_qs).query))
    if body:
        if "json" in ctype:
            try:
                data = json.loads(body)
            except ValueError:
                raise APIError(400, "the body is not JSON") from None
            if isinstance(data, dict):
                params.update({str(k): str(v) for k, v in data.items()})
        elif "multipart/form-data" in ctype:
            msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
                b"Content-Type: " + ctype.encode("latin-1", "replace") + b"\r\n\r\n" + body)
            for part in msg.iter_parts() if msg.is_multipart() else ():
                name = part.get_param("name", header="content-disposition")
                if name and not part.get_filename():
                    params[name] = part.get_payload(decode=True).decode("utf-8", "replace")
        else:
            params.update(_pairs(body.decode("utf-8", "replace")))
    return params
