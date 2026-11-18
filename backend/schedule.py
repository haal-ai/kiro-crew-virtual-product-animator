"""Scheduling rules for one channel. Pure functions, no I/O.

A channel carries:
- ``timezone``   IANA name; every rule below is read in local time.
- ``slots``      its publishing agenda: [{label, time "HH:MM", days [0=Mon..6=Sun], streams}].
- ``blackouts``  windows where nothing is posted: [{label, days, from "HH:MM", to "HH:MM"}].
                 ``to`` may be "24:00" for "until midnight".
- rhythm limits  ``max_per_day``, ``max_per_week`` (rolling 7 days) and
                 ``min_gap_hours`` between two posts in the channel.

``problems()`` says why a time is not allowed (empty list = allowed);
``next_allowed()`` finds the first agenda slot after a time that passes them.
"""

from __future__ import annotations

import datetime as _dt
from typing import Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .util import UTC

DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")

DEFAULT_SLOTS = [
    {"label": "morning", "time": "09:30", "days": [0, 1, 2, 3, 4], "streams": ["kiro-crew"]},
    {"label": "afternoon", "time": "14:30", "days": [0, 1, 2, 3, 4],
     "streams": ["engineering-enablement", "market-news", "faq"]},
]
DEFAULT_BLACKOUTS = [
    {"label": "Friday afternoon", "days": [4], "from": "12:00", "to": "24:00"},
    {"label": "weekend", "days": [5, 6], "from": "00:00", "to": "24:00"},
]


def tz_of(channel: dict) -> ZoneInfo:
    try:
        return ZoneInfo(str(channel.get("timezone") or "Europe/Paris"))
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("Europe/Paris")


def parse_hhmm(text: str) -> int:
    """'09:30' -> minutes since midnight. '24:00' -> 1440. Raises ValueError."""
    hh, mm = str(text).strip().split(":")
    h, m = int(hh), int(mm)
    if not (0 <= h <= 24 and 0 <= m < 60) or (h == 24 and m):
        raise ValueError(f"bad time {text!r}: use HH:MM")
    return h * 60 + m


def validate_slots(slots) -> list[dict]:
    out = []
    for s in slots or []:
        label = str(s.get("label") or "").strip()[:40]
        if not label:
            raise ValueError("every slot needs a label")
        minutes = parse_hhmm(s.get("time", ""))
        if minutes >= 1440:
            raise ValueError("a slot time must be before 24:00")
        days = sorted({int(d) for d in s.get("days") or []})
        if not days or any(d < 0 or d > 6 for d in days):
            raise ValueError(f"slot {label}: days must be 0 (Mon) to 6 (Sun)")
        streams = [str(x) for x in (s.get("streams") or [])]
        out.append({"label": label, "time": f"{minutes // 60:02d}:{minutes % 60:02d}",
                    "days": days, "streams": streams})
    return out


def validate_blackouts(blackouts) -> list[dict]:
    out = []
    for b in blackouts or []:
        start, end = parse_hhmm(b.get("from", "")), parse_hhmm(b.get("to", ""))
        if end <= start:
            raise ValueError("a blackout must end after it starts (use 24:00 for midnight)")
        days = sorted({int(d) for d in b.get("days") or []})
        if not days or any(d < 0 or d > 6 for d in days):
            raise ValueError("blackout days must be 0 (Mon) to 6 (Sun)")
        out.append({"label": str(b.get("label") or "blocked")[:60], "days": days,
                    "from": b["from"], "to": b["to"]})
    return out


def blackout_at(channel: dict, when: _dt.datetime) -> str | None:
    """Label of the blackout window covering `when` (aware datetime), else None."""
    local = when.astimezone(tz_of(channel))
    minute = local.hour * 60 + local.minute
    for b in channel.get("blackouts") or []:
        try:
            if local.weekday() in b["days"] and parse_hhmm(b["from"]) <= minute < parse_hhmm(b["to"]):
                return b.get("label") or "blocked"
        except (KeyError, ValueError):
            continue
    return None


def rhythm_problems(channel: dict, when: _dt.datetime, others: Iterable[_dt.datetime]) -> list[str]:
    """Rhythm limits against the channel's other (planned or posted) deliveries."""
    tz = tz_of(channel)
    day = when.astimezone(tz).date()
    others = [o for o in others if o != when]
    out = []
    same_day = sum(1 for o in others if o.astimezone(tz).date() == day)
    max_day = int(channel.get("max_per_day") or 0)
    if max_day and same_day >= max_day:
        out.append(f"already {same_day} post(s) that day (max {max_day})")
    week = sum(1 for o in others if abs((o - when).total_seconds()) < 7 * 86400 and o <= when)
    max_week = int(channel.get("max_per_week") or 0)
    if max_week and week >= max_week:
        out.append(f"already {week} post(s) in the 7 days before (max {max_week})")
    gap = float(channel.get("min_gap_hours") or 0)
    if gap:
        close = [o for o in others if abs((o - when).total_seconds()) < gap * 3600]
        if close:
            out.append(f"less than {gap:g} h from another post")
    return out


def problems(channel: dict, when: _dt.datetime, others: Iterable[_dt.datetime]) -> list[str]:
    out = []
    label = blackout_at(channel, when)
    if label:
        out.append(f"inside blackout '{label}'")
    return out + rhythm_problems(channel, when, list(others))


def slot_times(channel: dict, day: _dt.date) -> list[tuple[_dt.datetime, dict]]:
    """Agenda slots of a local date as (UTC datetime, slot), in time order."""
    tz = tz_of(channel)
    out = []
    for slot in channel.get("slots") or []:
        if day.weekday() not in slot.get("days", []):
            continue
        minutes = parse_hhmm(slot["time"])
        local = _dt.datetime.combine(day, _dt.time(minutes // 60, minutes % 60), tzinfo=tz)
        out.append((local.astimezone(UTC), slot))
    return sorted(out, key=lambda p: p[0])


def next_allowed(channel: dict, after: _dt.datetime, others: Iterable[_dt.datetime], *,
                 stream: str | None = None, horizon_days: int = 21
                 ) -> tuple[_dt.datetime, str] | None:
    """First agenda slot strictly after `after` that passes every rule (and takes
    `stream`, when given). None within the horizon."""
    others = list(others)
    start = after.astimezone(tz_of(channel)).date()
    for i in range(horizon_days + 1):
        for when, slot in slot_times(channel, start + _dt.timedelta(days=i)):
            if when <= after:
                continue
            if stream and slot.get("streams") and stream not in slot["streams"]:
                continue
            if not problems(channel, when, others):
                return when, slot["label"]
    return None


def describe(channel: dict) -> str:
    """One line a reviewer can read: agenda, blackouts and rhythm."""
    def days(ds):
        return ",".join(DAY_NAMES[d] for d in ds)
    slots = "; ".join(f"{s['label']} {s['time']} {days(s['days'])}" for s in channel.get("slots") or [])
    blk = "; ".join(f"{b['label']} ({days(b['days'])} {b['from']}-{b['to']})"
                    for b in channel.get("blackouts") or [])
    return (f"{slots or 'no slot'} | blocked: {blk or 'none'} | max {channel.get('max_per_day')}/day, "
            f"{channel.get('max_per_week')}/week, gap {channel.get('min_gap_hours')} h")
