"""Small shared helpers: time, JSON columns, slugs."""

from __future__ import annotations

import datetime as _dt
import json
import re
from typing import Any

UTC = _dt.timezone.utc
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def now_utc() -> _dt.datetime:
    return _dt.datetime.now(UTC).replace(microsecond=0)


def iso(ts: _dt.datetime) -> str:
    """UTC ISO text with a Z, the only time format stored in the DB."""
    return ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_iso() -> str:
    return iso(now_utc())


def parse_iso(text: Any) -> _dt.datetime | None:
    if not text:
        return None
    s = str(text).strip().replace("Z", "+00:00")
    try:
        ts = _dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def slugify(text: Any, limit: int = 60) -> str:
    slug = _SLUG_RE.sub("-", str(text or "").lower()).strip("-")
    if len(slug) > limit:  # cut on a word boundary, never inside a word
        cut = slug[:limit + 1].rsplit("-", 1)[0]
        slug = cut if len(cut) >= limit // 2 else slug[:limit]
    return slug.rstrip("-") or "item"


def jload(value: Any, default: Any) -> Any:
    """A JSON text column as Python; `default` for NULL or bad JSON."""
    if value is None or value == "":
        return default
    if not isinstance(value, str):
        return value
    try:
        out = json.loads(value)
    except ValueError:
        return default
    return out if isinstance(out, type(default)) or default is None else default


def row_dict(row, json_cols: tuple[str, ...] = ()) -> dict | None:
    if row is None:
        return None
    out = dict(row)
    for col in json_cols:
        if col in out:
            out[col] = jload(out[col], None)
    return out
