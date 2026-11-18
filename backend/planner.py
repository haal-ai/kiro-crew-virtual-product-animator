"""Build the communication plan: which item goes to which channel, when.

For every local day in the window and every agenda slot (grouped by slot label
across channels, so one news can reach several channels at the same moment):
1. Continue the thread. When a channel's latest delivery belongs to a ``series``
   and that series still has unused items the slot accepts, the next one goes out
   first (oldest first), so a reader follows one subject across consecutive slots.
2. Otherwise order the slot's streams. A slot with one stream (the morning main
   stream) always uses it; a slot with several streams rotates through them day by
   day, so afternoons vary.
3. Take the best item of that stream (priority, then newest) that is
   publishable, allowed for the channel, and never planned or posted there.
4. Plan it into every channel of the group that accepts the stream and whose
   rules (blackouts, max per day/week, minimum gap) allow that time.

The plan writes ``messages`` in status ``draft`` and ``deliveries`` in status
``planned``. Nothing goes out until a human approves the message.
"""

from __future__ import annotations

import datetime as _dt
import json
import sqlite3
import uuid

from . import compose, schedule
from .db import log_event
from .util import iso, now_iso, now_utc, parse_iso, row_dict

CHANNEL_JSON = ("slots", "blackouts", "streams")
ITEM_JSON = ("local", "package", "channels")


def sync_repo_channels(conn: sqlite3.Connection, chans: list[dict]) -> None:
    """Mirror the repo's channels into the DB ``channels`` table as shadow rows, keyed
    by their synthetic id (manifest order). Deliveries reference ``channels(id)`` with a
    foreign key and the dispatcher/UI JOIN on it, so the plan — still owned by the repo —
    needs a matching row to hang runtime state (deliveries, counters) off. The repo stays
    the source of truth: these rows are overwritten from it on every load and are never
    editable in the UI (channel writes are refused in repo mode). Rows for ids the repo no
    longer lists are deactivated, not deleted, so their delivery history is kept."""
    keep = set()
    for c in chans:
        keep.add(c["id"])
        row = {
            "id": c["id"], "name": c["name"], "kind": c["kind"], "teams_link": c["teams_link"],
            "team_id": c["team_id"], "thread_id": c["thread_id"], "timezone": c["timezone"],
            "slots": json.dumps(c["slots"]), "blackouts": json.dumps(c["blackouts"]),
            "max_per_day": c["max_per_day"], "max_per_week": c["max_per_week"],
            "min_gap_hours": c["min_gap_hours"], "streams": json.dumps(c["streams"]),
            "dry_run": int(bool(c["dry_run"])), "active": int(bool(c["active"])),
            "disclosure": c["disclosure"],
        }
        cols = ", ".join(row)
        placeholders = ", ".join("?" for _ in row)
        updates = ", ".join(f"{k} = excluded.{k}" for k in row if k != "id")
        conn.execute(f"INSERT INTO channels ({cols}) VALUES ({placeholders}) "
                     f"ON CONFLICT(id) DO UPDATE SET {updates}", tuple(row.values()))
    # Deactivate shadow rows the repo dropped (keep history; never auto-delete).
    existing = [r[0] for r in conn.execute("SELECT id FROM channels")]
    stale = [i for i in existing if i not in keep]
    if stale:
        conn.execute(f"UPDATE channels SET active = 0 WHERE id IN ({', '.join('?' for _ in stale)})",
                     tuple(stale))


def load_channels(conn: sqlite3.Connection, only_active: bool = True) -> list[dict]:
    """Channels come from the external communication-plan repo when one is configured;
    otherwise from the DB (an un-migrated install). Repo-sourced channels are mirrored
    into the DB as shadow rows (see sync_repo_channels) so runtime state and the delivery
    foreign key stay valid; they are read-only from the UI."""
    from . import db, plan_repo

    root = plan_repo.resolve_root(db.plan_repo_path(conn))
    if root is not None:
        try:
            chans = plan_repo.load_channels(root)
        except plan_repo.PlanRepoError:
            # A broken plan repo yields no channels, so nothing is planned or posted.
            return []
        sync_repo_channels(conn, chans)
        for c in chans:
            c["active"] = int(bool(c["active"]))
            c["dry_run"] = int(bool(c["dry_run"]))
        return [c for c in chans if c["active"]] if only_active else chans

    sql = "SELECT * FROM channels" + (" WHERE active = 1" if only_active else "") + " ORDER BY id"
    out = []
    for r in conn.execute(sql):
        c = row_dict(r, CHANNEL_JSON)
        c["slots"], c["blackouts"], c["streams"] = c["slots"] or [], c["blackouts"] or [], c["streams"] or []
        out.append(c)
    return out


def load_items(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("SELECT * FROM items WHERE status != 'retired' "
                        "ORDER BY priority DESC, item_date DESC, id ASC").fetchall()
    return [row_dict(r, ITEM_JSON) for r in rows]


def channel_times(conn: sqlite3.Connection, channel_id: int) -> list[_dt.datetime]:
    rows = conn.execute("SELECT planned_at, posted_at FROM deliveries WHERE channel_id = ? "
                        "AND status IN ('planned','posted','dry-posted')", (channel_id,)).fetchall()
    return [parse_iso(r["posted_at"] or r["planned_at"]) for r in rows]


def used_items(conn: sqlite3.Connection, channel_id: int) -> set[int]:
    rows = conn.execute("SELECT DISTINCT m.item_id FROM deliveries d JOIN messages m ON m.id = d.message_id "
                        "WHERE d.channel_id = ? AND d.status IN ('planned','posted','dry-posted')",
                        (channel_id,)).fetchall()
    return {r[0] for r in rows}


def _accepts(channel: dict, item: dict, stream: str) -> bool:
    if channel["streams"] and stream not in channel["streams"]:
        return False
    allowed = item.get("channels")
    return not allowed or channel["id"] in allowed


def _active_series(conn: sqlite3.Connection, channel_id: int) -> str | None:
    """Series of the channel's most recent delivery that had one — the thread a
    reader is currently following. A one-off item between thread parts does not
    break the thread."""
    row = conn.execute(
        "SELECT i.series FROM deliveries d JOIN messages m ON m.id = d.message_id "
        "JOIN items i ON i.id = m.item_id WHERE d.channel_id = ? "
        "AND d.status IN ('planned','posted','dry-posted') AND i.series IS NOT NULL "
        "ORDER BY d.planned_at DESC LIMIT 1", (channel_id,)).fetchone()
    return row["series"] if row else None


def _message_for(conn: sqlite3.Connection, item: dict) -> int:
    """Reuse the item's newest draft/approved message, else write one from the template."""
    row = conn.execute("SELECT id FROM messages WHERE item_id = ? AND status != 'rejected' "
                       "ORDER BY id DESC LIMIT 1", (item["id"],)).fetchone()
    if row:
        return row["id"]
    msg = compose.compose(item)
    now = now_iso()
    cur = conn.execute("INSERT INTO messages (item_id, headline, body, status, created_at, updated_at) "
                       "VALUES (?, ?, ?, 'draft', ?, ?)", (item["id"], msg["headline"], msg["body"], now, now))
    return cur.lastrowid


def clear_window(conn: sqlite3.Connection, start: _dt.datetime, end: _dt.datetime) -> int:
    """Cancel still-planned deliveries in [start, end) that an earlier automatic plan made and
    whose message is not approved yet. A delivery a person queued, moved or postponed has no
    ``plan_id`` (reschedule/queue clear it) and is never replaced, so a new plan fills around it."""
    cur = conn.execute(
        "UPDATE deliveries SET status = 'cancelled', error = 'replaced by a new plan' "
        "WHERE status = 'planned' AND plan_id IS NOT NULL AND planned_at >= ? AND planned_at < ? "
        "AND message_id IN (SELECT id FROM messages WHERE status = 'draft')",
        (start.strftime("%Y-%m-%dT%H:%M:%SZ"), end.strftime("%Y-%m-%dT%H:%M:%SZ")))
    return cur.rowcount


def build_plan(conn: sqlite3.Connection, start_day: _dt.date, days: int, *, replace: bool = True,
               channel_ids: list[int] | None = None, now: _dt.datetime | None = None) -> dict:
    now = now or now_utc()
    channels = [c for c in load_channels(conn) if not channel_ids or c["id"] in channel_ids]
    if not channels:
        return {"ok": False, "error": "no active channel", "deliveries": []}
    plan_id = uuid.uuid4().hex[:10]
    tz0 = schedule.tz_of(channels[0])
    window_start = _dt.datetime.combine(start_day, _dt.time(0), tzinfo=tz0)
    window_end = window_start + _dt.timedelta(days=days)
    cleared = clear_window(conn, window_start, window_end) if replace else 0

    items = [i for i in load_items(conn) if compose.publishable(i)[0]]
    times = {c["id"]: channel_times(conn, c["id"]) for c in channels}
    used = {c["id"]: used_items(conn, c["id"]) for c in channels}
    active_series = {c["id"]: _active_series(conn, c["id"]) for c in channels}
    planned, skipped = [], []

    for offset in range(days):
        day = start_day + _dt.timedelta(days=offset)
        groups: dict[str, list[tuple[_dt.datetime, dict, dict]]] = {}
        for c in channels:
            for when, slot in schedule.slot_times(c, day):
                groups.setdefault(slot["label"], []).append((when, slot, c))
        for label, members in sorted(groups.items(), key=lambda g: min(m[0] for m in g[1])):
            members_series = {active_series.get(c["id"]) for _w, _s, c in members}
            members_series.discard(None)
            allowed = {s for _w, slot, _c in members for s in (slot.get("streams") or [])}
            choice = None
            continuing = [i for i in items
                          if i.get("series") in members_series and (not allowed or i["stream"] in allowed)]
            continuing.sort(key=lambda i: (i.get("item_date") or "9999", i["id"]))
            for item in continuing:
                stream = item["stream"]
                targets = [(w, c) for w, _s, c in members
                           if w > now and _accepts(c, item, stream) and item["id"] not in used[c["id"]]
                           and not schedule.problems(c, w, times[c["id"]])]
                if targets:
                    choice = (item, stream, targets)
                    break
            if choice is None:
                streams = []
                for _w, slot, _c in members:
                    streams += [s for s in slot.get("streams") or [] if s not in streams]
                if len(streams) > 1:
                    k = offset % len(streams)
                    streams = streams[k:] + streams[:k]
                for stream in streams:
                    for item in items:
                        if item["stream"] != stream:
                            continue
                        targets = [(w, c) for w, _s, c in members
                                   if w > now and _accepts(c, item, stream) and item["id"] not in used[c["id"]]
                                   and not schedule.problems(c, w, times[c["id"]])]
                        if targets:
                            choice = (item, stream, targets)
                            break
                    if choice:
                        break
            if not choice:
                why = [f"{c['name']}: " + (", ".join(schedule.problems(c, w, times[c['id']])) or
                                          ("in the past" if w <= now else "no publishable item left"))
                       for w, _s, c in members]
                skipped.append({"day": day.isoformat(), "slot": label, "why": why})
                continue
            item, stream, targets = choice
            message_id = _message_for(conn, item)
            for when, c in targets:
                conn.execute("INSERT INTO deliveries (message_id, channel_id, planned_at, slot_label, plan_id, "
                             "status, created_at) VALUES (?, ?, ?, ?, ?, 'planned', ?)",
                             (message_id, c["id"], when.strftime("%Y-%m-%dT%H:%M:%SZ"), label, plan_id, now_iso()))
                times[c["id"]].append(when)
                used[c["id"]].add(item["id"])
                if item.get("series"):
                    active_series[c["id"]] = item["series"]
                planned.append({"day": day.isoformat(), "slot": label, "channel": c["name"],
                                "planned_at": when.strftime("%Y-%m-%dT%H:%M:%SZ"), "stream": stream,
                                "item": item["title"], "message_id": message_id})
    log_event(conn, "plan", plan_id, {"start": start_day.isoformat(), "days": days, "planned": len(planned),
                                      "skipped": len(skipped), "cleared": cleared})
    return {"ok": True, "plan_id": plan_id, "cleared": cleared, "deliveries": planned, "skipped": skipped}


def check_move(conn: sqlite3.Connection, delivery_id: int, when: _dt.datetime) -> list[str]:
    """Rule problems for moving one delivery to `when` (manual reschedule)."""
    row = conn.execute("SELECT channel_id FROM deliveries WHERE id = ?", (delivery_id,)).fetchone()
    if not row:
        return ["no such delivery"]
    channel = next((c for c in load_channels(conn, only_active=False) if c["id"] == row["channel_id"]), None)
    others = [t for t in channel_times(conn, row["channel_id"])]
    mine = conn.execute("SELECT planned_at FROM deliveries WHERE id = ?", (delivery_id,)).fetchone()
    own = parse_iso(mine["planned_at"])
    others = [t for t in others if t != own]
    return schedule.problems(channel, when, others)


MOVABLE = ("planned", "skipped", "failed")


def _try_swap(conn: sqlite3.Connection, d, channel: dict, own: _dt.datetime | None, *,
              planned_at: _dt.datetime | None, on_or_after: _dt.date | None, now: _dt.datetime,
              by: str) -> dict | None:
    """Swap two posts in one channel: when the slot asked for already holds another planned
    post, that post takes the moved post's old slot. Only for a planned post staying in its
    channel. Returns the result, or None when there is nothing to swap with."""
    if own is None or own <= now:
        return None
    if planned_at is not None:
        wanted = planned_at
    elif on_or_after is not None:
        slots = [w for w, s in schedule.slot_times(channel, on_or_after)
                 if w > now and (not s.get("streams") or d["stream"] in s["streams"])]
        if not slots:
            return None
        wanted = slots[0]
    else:
        return None
    if wanted == own:
        return {"ok": False, "error": "it is already in that slot"}
    other = conn.execute(
        "SELECT d.id, d.slot_label, i.stream, m.headline FROM deliveries d JOIN messages m ON m.id = d.message_id "
        "JOIN items i ON i.id = m.item_id WHERE d.channel_id = ? AND d.status = 'planned' AND d.planned_at = ? "
        "AND d.id != ?", (channel["id"], iso(wanted), d["id"])).fetchone()
    if other is None:
        return None
    old_slot = next((s for w, s in schedule.slot_times(channel, own.astimezone(schedule.tz_of(channel)).date())
                     if w == own), None)
    if old_slot and old_slot.get("streams") and other["stream"] not in old_slot["streams"]:
        return {"ok": False, "error": f"cannot swap: '{other['headline']}' ({other['stream']}) does not fit the "
                                      f"{old_slot['label']} slot it would take"}
    blocked = schedule.blackout_at(channel, own)
    if blocked:
        return {"ok": False, "error": f"cannot swap: the old slot is inside blackout '{blocked}'"}
    old_label = d["slot_label"]
    conn.execute("UPDATE deliveries SET planned_at = ?, slot_label = ?, error = NULL, plan_id = NULL WHERE id = ?",
                 (iso(wanted), other["slot_label"], d["id"]))
    conn.execute("UPDATE deliveries SET planned_at = ?, slot_label = ?, error = NULL, plan_id = NULL WHERE id = ?",
                 (iso(own), old_label, other["id"]))
    log_event(conn, "swapped", f"delivery:{d['id']}", {"by": by, "with": other["id"], "to": iso(wanted),
                                                       "other_to": iso(own)})
    return {"ok": True, "planned_at": iso(wanted), "channel_id": channel["id"], "slot_label": other["slot_label"],
            "swapped_with": {"delivery_id": other["id"], "headline": other["headline"], "planned_at": iso(own)}}


def reschedule(conn: sqlite3.Connection, delivery_id: int, *, channel_id: int | None = None,
               planned_at: _dt.datetime | None = None, on_or_after: _dt.date | None = None,
               now: _dt.datetime | None = None, by: str = "owner") -> dict:
    """Postpone a delivery and/or move it to another channel.

    - ``planned_at`` given: that exact time, checked against the target channel's rules.
    - otherwise: the target channel's first allowed slot for the item's stream on or
      after ``on_or_after`` (a local date in that channel), or after now.
    A skipped or failed delivery is planned again. Returns {ok, planned_at, channel_id,
    slot_label} or {ok: False, error}. The caller commits.
    """
    now = now or now_utc()
    d = conn.execute("SELECT d.*, i.stream, i.channels AS item_channels FROM deliveries d "
                     "JOIN messages m ON m.id = d.message_id JOIN items i ON i.id = m.item_id "
                     "WHERE d.id = ?", (delivery_id,)).fetchone()
    if not d:
        return {"ok": False, "error": "no such delivery"}
    if d["status"] not in MOVABLE:
        return {"ok": False, "stale": True, "error": f"this post is {d['status']} now (a newer plan replaced it); "
                                                  "the list is refreshed, pick it again"}
    target = int(channel_id or d["channel_id"])
    channel = next((c for c in load_channels(conn, only_active=False) if c["id"] == target), None)
    if channel is None:
        return {"ok": False, "error": "no such channel"}
    if not channel["active"]:
        return {"ok": False, "error": f"channel '{channel['name']}' is not active"}
    if target != d["channel_id"]:
        allowed = json.loads(d["item_channels"]) if d["item_channels"] else None
        if allowed and target not in allowed:
            return {"ok": False, "error": f"this content is not allowed in '{channel['name']}'"}
        if channel["streams"] and d["stream"] not in channel["streams"]:
            return {"ok": False, "error": f"'{channel['name']}' does not take the {d['stream']} stream"}
        dup = conn.execute("SELECT 1 FROM deliveries WHERE message_id = ? AND channel_id = ? AND id != ? "
                           "AND status IN ('planned','posted','dry-posted')",
                           (d["message_id"], target, delivery_id)).fetchone()
        if dup:
            return {"ok": False, "error": f"this message is already planned or sent in '{channel['name']}'"}
    own = parse_iso(d["planned_at"]) if d["status"] == "planned" and target == d["channel_id"] else None
    swap = _try_swap(conn, d, channel, own, planned_at=planned_at, on_or_after=on_or_after, now=now, by=by)
    if swap is not None:
        return swap
    others = [t for t in channel_times(conn, target) if t != own]
    if planned_at is not None:
        if planned_at <= now:
            return {"ok": False, "error": "the new time is in the past"}
        bad = schedule.problems(channel, planned_at, others)
        if bad:
            return {"ok": False, "error": "; ".join(bad)}
        when, label = planned_at, "manual"
    else:
        after = now
        if on_or_after is not None:
            midnight = _dt.datetime.combine(on_or_after, _dt.time(0, 0), tzinfo=schedule.tz_of(channel))
            after = max(now, midnight - _dt.timedelta(seconds=1))
        nxt = schedule.next_allowed(channel, after, others, stream=d["stream"])
        if nxt is None:
            return {"ok": False, "error": f"no allowed slot in '{channel['name']}' in the next 3 weeks"}
        when, label = nxt
    conn.execute("UPDATE deliveries SET channel_id = ?, planned_at = ?, slot_label = ?, status = 'planned', "
                 "error = NULL, plan_id = NULL WHERE id = ?", (target, iso(when), label, delivery_id))
    log_event(conn, "rescheduled", f"delivery:{delivery_id}",
              {"by": by, "from_channel": d["channel_id"], "to_channel": target,
               "from": d["planned_at"], "to": iso(when)})
    return {"ok": True, "planned_at": iso(when), "channel_id": target, "slot_label": label}


def queue(conn: sqlite3.Connection, message_id: int, channel_id: int, *, planned_at: _dt.datetime | None = None,
          on_or_after: _dt.date | None = None, now: _dt.datetime | None = None, by: str = "owner") -> dict:
    """Add a message to a channel: the channel's next free slot for its stream (on or after
    ``on_or_after`` when given) or the exact ``planned_at``. Same checks as reschedule."""
    now = now or now_utc()
    m = conn.execute("SELECT m.id, m.status, i.stream, i.channels FROM messages m JOIN items i ON i.id = m.item_id "
                     "WHERE m.id = ?", (message_id,)).fetchone()
    if not m:
        return {"ok": False, "error": "no such message"}
    if m["status"] == "rejected":
        return {"ok": False, "error": "this message was rejected; send it back to draft first"}
    channel = next((c for c in load_channels(conn, only_active=False) if c["id"] == int(channel_id)), None)
    if channel is None:
        return {"ok": False, "error": "no such channel"}
    if not channel["active"]:
        return {"ok": False, "error": f"channel '{channel['name']}' is not active"}
    allowed = json.loads(m["channels"]) if m["channels"] else None
    if allowed and channel["id"] not in allowed:
        return {"ok": False, "error": f"this content is not allowed in '{channel['name']}'"}
    if channel["streams"] and m["stream"] not in channel["streams"]:
        return {"ok": False, "error": f"'{channel['name']}' does not take the {m['stream']} stream"}
    if conn.execute("SELECT 1 FROM deliveries WHERE message_id = ? AND channel_id = ? "
                    "AND status IN ('planned','posted','dry-posted')", (message_id, channel["id"])).fetchone():
        return {"ok": False, "error": f"this message is already planned or sent in '{channel['name']}'"}
    others = channel_times(conn, channel["id"])
    if planned_at is not None:
        if planned_at <= now:
            return {"ok": False, "error": "the time is in the past"}
        bad = schedule.problems(channel, planned_at, others)
        if bad:
            return {"ok": False, "error": "; ".join(bad)}
        when, label = planned_at, "manual"
    else:
        after = now
        if on_or_after is not None:
            midnight = _dt.datetime.combine(on_or_after, _dt.time(0, 0), tzinfo=schedule.tz_of(channel))
            after = max(now, midnight - _dt.timedelta(seconds=1))
        nxt = schedule.next_allowed(channel, after, others, stream=m["stream"])
        if nxt is None:
            return {"ok": False, "error": f"no allowed slot in '{channel['name']}' in the next 3 weeks"}
        when, label = nxt
    cur = conn.execute("INSERT INTO deliveries (message_id, channel_id, planned_at, slot_label, status, created_at) "
                       "VALUES (?, ?, ?, ?, 'planned', ?)", (message_id, channel["id"], iso(when), label, now_iso()))
    log_event(conn, "queued", f"delivery:{cur.lastrowid}", {"by": by, "channel": channel["id"], "at": iso(when)})
    return {"ok": True, "delivery_id": cur.lastrowid, "planned_at": iso(when), "channel_id": channel["id"],
            "slot_label": label}


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)
