"""Send what is due. Called every minute by the app's background loop (hooks.py).

A planned delivery goes out only when ALL hold at the moment of sending:
- its message is ``approved`` by a human,
- the channel is active,
- the time is not inside one of the channel's blackouts, and the rhythm limits
  still pass against what the channel actually received.
Otherwise:
- not approved yet: it waits; once ``REVIEW_GRACE_MINUTES`` past its slot it is
  ``skipped`` ("not approved in time"), never sent late by surprise;
- rules fail (a blackout was added, a manual post landed...): it moves to the
  channel's next allowed slot and an event records why.
A channel in dry run (or the app-wide dry run) renders the message and marks the
delivery ``dry-posted`` without calling Teams.
"""

from __future__ import annotations

import datetime as _dt
import logging
import sqlite3

from . import schedule, teams_post
from .db import get_setting, log_event
from .planner import channel_times, load_channels
from .util import iso, now_iso, now_utc, parse_iso

logger = logging.getLogger("kirocrew.app.virtual-product-animator.dispatcher")

REVIEW_GRACE_MINUTES = 120
# An approved post whose send fails on the sign-in stays queued this long, then fails.
SIGNIN_RETRY_HOURS = 10


def _signin_problem(error) -> bool:
    text = str(error or "")
    return text.startswith("no Teams sign-in") or "HTTP 401" in text
MAX_PER_TICK = 5


def due(conn: sqlite3.Connection, now: _dt.datetime) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT d.*, m.status AS message_status, m.headline, m.body, m.item_id FROM deliveries d "
        "JOIN messages m ON m.id = d.message_id WHERE d.status = 'planned' AND d.planned_at <= ? "
        "ORDER BY d.planned_at, d.id LIMIT ?", (iso(now), MAX_PER_TICK * 4)).fetchall()


def _item_has_link(conn: sqlite3.Connection, item_id: int, body: str) -> bool:
    return "https://" in (body or "")


RETRYABLE = ("dry-posted", "failed", "skipped")


def retry(conn: sqlite3.Connection, delivery_id: int, now: _dt.datetime | None = None, *, by: str = "") -> dict:
    """Put a dry-posted, failed or skipped delivery back in the queue, due now.

    The next dispatcher tick (every minute) sends it again, with the channel's
    current settings, so a post that ran while dry run was on goes out for real."""
    row = conn.execute("SELECT status FROM deliveries WHERE id = ?", (delivery_id,)).fetchone()
    if not row:
        return {"ok": False, "error": "no such delivery"}
    if row["status"] not in RETRYABLE:
        return {"ok": False, "error": f"a {row['status']} delivery cannot be retried"}
    conn.execute("UPDATE deliveries SET status='planned', planned_at=?, posted_at=NULL, error=NULL WHERE id=?",
                 (iso(now or now_utc()), delivery_id))
    log_event(conn, "retry", f"delivery:{delivery_id}", {"was": row["status"], "by": by})
    return {"ok": True, "delivery_id": delivery_id, "was": row["status"]}


def run_once(conn: sqlite3.Connection, now: _dt.datetime | None = None, *, post=teams_post.post_message) -> dict:
    """One pass. The caller owns the connection and commits. Returns counts."""
    now = now or now_utc()
    global_dry = bool(get_setting(conn, "dry_run", True))
    channels = {c["id"]: c for c in load_channels(conn, only_active=False)}
    counts = {"sent": 0, "dry": 0, "waiting": 0, "skipped": 0, "moved": 0, "failed": 0}
    sent = 0
    for d in due(conn, now):
        if sent >= MAX_PER_TICK:
            break
        channel = channels.get(d["channel_id"])
        planned = parse_iso(d["planned_at"])
        if channel is None or not channel["active"]:
            conn.execute("UPDATE deliveries SET status='skipped', error='channel inactive' WHERE id=?", (d["id"],))
            counts["skipped"] += 1
            continue
        if d["message_status"] != "approved":
            if now - planned > _dt.timedelta(minutes=REVIEW_GRACE_MINUTES):
                conn.execute("UPDATE deliveries SET status='skipped', error='not approved in time' WHERE id=?",
                             (d["id"],))
                log_event(conn, "skipped", f"delivery:{d['id']}", {"why": "not approved in time"})
                counts["skipped"] += 1
            else:
                counts["waiting"] += 1
            continue
        if not _item_has_link(conn, d["item_id"], d["body"]):
            conn.execute("UPDATE deliveries SET status='failed', error='message has no link' WHERE id=?", (d["id"],))
            counts["failed"] += 1
            continue
        posted = [parse_iso(r["posted_at"]) for r in conn.execute(
            "SELECT posted_at FROM deliveries WHERE channel_id=? AND status IN ('posted','dry-posted') "
            "AND posted_at IS NOT NULL", (channel["id"],))]
        problems = schedule.problems(channel, now, posted)
        if problems:
            nxt = schedule.next_allowed(channel, now, channel_times(conn, channel["id"]))
            if nxt is None:
                conn.execute("UPDATE deliveries SET status='skipped', error=? WHERE id=?",
                             ("; ".join(problems) + "; no allowed slot in 3 weeks", d["id"]))
                counts["skipped"] += 1
            else:
                conn.execute("UPDATE deliveries SET planned_at=?, slot_label=?, error=? WHERE id=?",
                             (iso(nxt[0]), nxt[1], "moved: " + "; ".join(problems), d["id"]))
                log_event(conn, "moved", f"delivery:{d['id']}", {"to": iso(nxt[0]), "why": problems})
                counts["moved"] += 1
            continue
        sent += 1
        if global_dry or channel["dry_run"]:
            html = teams_post.render(channel, d["body"], d["headline"])
            conn.execute("UPDATE deliveries SET status='dry-posted', posted_at=?, error=NULL WHERE id=?",
                         (now_iso(), d["id"]))
            log_event(conn, "dry-posted", f"delivery:{d['id']}", {"channel": channel["name"], "html": html})
            counts["dry"] += 1
            continue
        result = post(channel, d["headline"], d["body"])
        if result.get("ok"):
            conn.execute("UPDATE deliveries SET status='posted', posted_at=?, posted_message_id=?, error=NULL "
                         "WHERE id=?", (now_iso(), result.get("message_id"), d["id"]))
            log_event(conn, "posted", f"delivery:{d['id']}", {"channel": channel["name"], "path": result.get("path")})
            counts["sent"] += 1
        elif _signin_problem(result.get("error")) and now - planned < _dt.timedelta(hours=SIGNIN_RETRY_HOURS):
            # The Mac woke up before the Microsoft sign-in renewed: keep it queued, retry next minute.
            conn.execute("UPDATE deliveries SET error=? WHERE id=?",
                         ("waiting for the Teams sign-in: " + str(result.get("error"))[:200], d["id"]))
            counts["waiting"] += 1
        else:
            conn.execute("UPDATE deliveries SET status='failed', error=? WHERE id=?",
                         (str(result.get("error"))[:300], d["id"]))
            log_event(conn, "post_failed", f"delivery:{d['id']}", {"error": result.get("error")})
            counts["failed"] += 1
    return counts
