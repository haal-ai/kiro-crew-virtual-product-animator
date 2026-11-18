"""Import a content catalog (JSON) into the items table.

Shape: {"items": [{id, stream, kind, title, summary, how_it_works, url,
local: {html, pptx, video, json}, date, personal_space, kiro_crew, notes,
series?, priority?, make_video?, channels?}]}. ``id`` becomes the item slug; importing
again updates the descriptive fields of an existing slug but never its status,
its published package or a link already set by publishing.
"""

from __future__ import annotations

import json
import sqlite3

from .db import DEFAULT_STREAMS, active_streams, log_event
from .util import now_iso, slugify

KINDS = ("presentation", "confluence", "vendor-blog", "video", "other")


def _clean(raw: dict, valid_streams: tuple[str, ...] = DEFAULT_STREAMS) -> dict:
    stream = str(raw.get("stream") or "").strip()
    if stream not in valid_streams:
        raise ValueError(f"unknown stream {stream!r}")
    kind = str(raw.get("kind") or "other").strip()
    kind = kind if kind in KINDS else "other"
    title = " ".join(str(raw.get("title") or "").split())[:200]
    if not title:
        raise ValueError("an item needs a title")
    url = str(raw.get("url") or "").strip() or None
    if url and not url.startswith("https://"):
        raise ValueError("an item link must be https")
    local = raw.get("local") if isinstance(raw.get("local"), dict) else {}
    local = {k: str(v) for k, v in local.items() if k in ("html", "pptx", "video", "json") and v}
    return {
        "slug": slugify(raw.get("id") or title, 80), "stream": stream, "kind": kind, "title": title,
        "series": slugify(raw["series"], 60) if str(raw.get("series") or "").strip() else None,
        "summary": str(raw.get("summary") or "")[:1000], "how_it_works": str(raw.get("how_it_works") or "")[:1000],
        "url": url, "local": json.dumps(local), "item_date": str(raw.get("date") or "")[:10] or None,
        "kiro_crew": int(bool(raw.get("kiro_crew"))), "personal_space": int(bool(raw.get("personal_space"))),
        "priority": int(raw.get("priority") or 50), "make_video": int(bool(raw.get("make_video"))),
        "channels": json.dumps(raw["channels"]) if isinstance(raw.get("channels"), list) else None,
        "notes": str(raw.get("notes") or "")[:1000],
    }


def import_items(conn: sqlite3.Connection, items: list[dict]) -> dict:
    added = updated = 0
    errors = []
    valid = active_streams(conn)
    for n, raw in enumerate(items or []):
        try:
            row = _clean(raw if isinstance(raw, dict) else {}, valid)
        except (ValueError, TypeError) as exc:
            errors.append(f"item {n}: {exc}")
            continue
        old = conn.execute("SELECT id, url, package FROM items WHERE slug = ?", (row["slug"],)).fetchone()
        if old is None:
            cols = ", ".join(row)
            conn.execute(f"INSERT INTO items ({cols}, status, created_at) VALUES "
                         f"({', '.join('?' for _ in row)}, 'new', ?)", (*row.values(), now_iso()))
            added += 1
        else:
            if old["package"] and old["url"]:
                row["url"] = old["url"]  # keep the published SharePoint link
            sets = ", ".join(f"{k} = ?" for k in row if k != "slug")
            conn.execute(f"UPDATE items SET {sets} WHERE id = ?",
                         (*[v for k, v in row.items() if k != "slug"], old["id"]))
            updated += 1
    log_event(conn, "catalog_import", "items", {"added": added, "updated": updated, "errors": len(errors)})
    return {"ok": True, "added": added, "updated": updated, "errors": errors[:50]}
