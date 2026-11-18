"""HTTP routes of the 'virtual-product-animator' app (in-process external-app style).

register_routes(ctx) returns AppRoute objects with paths RELATIVE to
/api/apps/virtual-product-animator; handlers take (request, ctx). No route uses a
name the gateway mounts itself (config, dev, disable, enable, manifest,
migrate-cleanup, open, token, uninstall, update).

Every DB call runs off the event loop in a worker thread with its own connection.
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import json
import logging
import sqlite3
import threading
from pathlib import Path
from typing import Any, Callable

from aiohttp import web

from kiro_crew.apps.route_registry import AppRoute  # type: ignore

from . import auth, catalog, compose, content, planner, schedule, teams_post
from .db import STREAMS, get_db, get_setting, init_db, log_event, set_setting
from .links import parse_teams_link
from .util import iso, now_iso, now_utc, parse_iso, row_dict

logger = logging.getLogger("kirocrew.app.virtual-product-animator.routes")

ITEM_JSON = ("local", "package", "channels")
CHANNEL_JSON = ("slots", "blackouts", "streams")
_READY = False
_LOCK = threading.Lock()
_BUSY: set[str] = set()


# ── plumbing ──────────────────────────────────────────────────────────────────

def _ensure() -> None:
    global _READY
    if not _READY:
        with _LOCK:
            if not _READY:
                init_db()
                _READY = True


def _tx(fn: Callable[[sqlite3.Connection], tuple[Any, int]]) -> tuple[Any, int]:
    _ensure()
    conn = get_db()
    try:
        payload, status = fn(conn)
        conn.commit() if status < 400 else conn.rollback()
        return payload, status
    except (ValueError, sqlite3.IntegrityError) as exc:
        conn.rollback()
        return {"ok": False, "error": str(exc)}, 400
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


async def _db(fn) -> web.Response:
    try:
        payload, status = await asyncio.to_thread(_tx, fn)
    except Exception as exc:
        logger.exception("vpa route failed")
        payload, status = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}, 500
    return web.json_response(payload, status=status)


async def _body(request) -> dict:
    if not request.can_read_body:
        return {}
    try:
        data = await request.json()
    except (ValueError, UnicodeDecodeError):
        raise web.HTTPBadRequest(text=json.dumps({"ok": False, "error": "invalid JSON"}),
                                 content_type="application/json")
    return data if isinstance(data, dict) else {}


def _id(request, key: str = "id") -> int:
    try:
        return int(request.match_info[key])
    except (KeyError, ValueError):
        raise web.HTTPBadRequest(text='{"ok": false, "error": "bad id"}', content_type="application/json")


def _user(request) -> str:
    user = request.get("user")
    if isinstance(user, dict):
        return str(user.get("name") or user.get("id") or "owner")[:80]
    return str(user or "owner")[:80]


def _channel(conn, cid: int) -> dict | None:
    c = row_dict(conn.execute("SELECT * FROM channels WHERE id = ?", (cid,)).fetchone(), CHANNEL_JSON)
    if c:
        c["slots"], c["blackouts"], c["streams"] = c["slots"] or [], c["blackouts"] or [], c["streams"] or []
        c["rules"] = schedule.describe(c)
        return c
    # Repo mode: no DB rows exist; resolve the channel from the plan repo by synthetic id.
    for rc in planner.load_channels(conn, only_active=False):
        if rc["id"] == cid:
            rc["rules"] = schedule.describe(rc)
            return rc
    return None


def _item(conn, iid: int) -> dict | None:
    return row_dict(conn.execute("SELECT * FROM items WHERE id = ?", (iid,)).fetchone(), ITEM_JSON)


# ── settings / overview ──────────────────────────────────────────────────────

async def get_overview(request, ctx):
    def fn(conn):
        q = lambda sql, *a: conn.execute(sql, a).fetchone()[0]  # noqa: E731
        now = iso(now_utc())
        from . import db, plan_repo
        repo_path = db.plan_repo_path(conn)
        root = plan_repo.resolve_root(repo_path)
        if root is None:
            plan = {"configured": False,
                    "notice": "No communication-plan repo is configured. Set its path in Settings. "
                              "Until then VPA uses the built-in default topics and will not post."}
            streams = list(db.active_streams(conn))
        else:
            plan = {"configured": True, **plan_repo.summary(root)}
            streams = plan.get("topics", list(db.DEFAULT_STREAMS))
        return {
            "ok": True,
            "settings": {"sharepoint_url": get_setting(conn, "sharepoint_url", ""),
                         "dry_run": bool(get_setting(conn, "dry_run", True)),
                         "plan_repo_path": repo_path},
            "plan": plan,
            "counts": {
                "channels": len([c for c in planner.load_channels(conn, only_active=True)]),
                "items": q("SELECT COUNT(*) FROM items WHERE status != 'retired'"),
                "drafts": q("SELECT COUNT(*) FROM messages WHERE status = 'draft'"),
                "approved": q("SELECT COUNT(*) FROM messages WHERE status = 'approved'"),
                "planned": q("SELECT COUNT(*) FROM deliveries WHERE status = 'planned'"),
                "awaiting_review_due_24h": q(
                    "SELECT COUNT(*) FROM deliveries d JOIN messages m ON m.id = d.message_id WHERE d.status = "
                    "'planned' AND m.status = 'draft' AND d.planned_at <= ?",
                    iso(now_utc() + _dt.timedelta(hours=24))),
                "posted": q("SELECT COUNT(*) FROM deliveries WHERE status IN ('posted','dry-posted')"),
            },
            "now": now, "streams": streams,
        }, 200
    return await _db(fn)


async def save_settings(request, ctx):
    body = await _body(request)

    def fn(conn):
        if "sharepoint_url" in body:
            url = str(body["sharepoint_url"] or "").strip()
            if url:
                from .sharepoint import validate_url
                err = validate_url(url)
                if err:
                    raise ValueError(err)
            set_setting(conn, "sharepoint_url", url)
        if "dry_run" in body:
            set_setting(conn, "dry_run", bool(body["dry_run"]))
        if "plan_repo_path" in body:
            from . import db, plan_repo
            path = str(body["plan_repo_path"] or "").strip()
            if path:
                root = plan_repo.resolve_root(path)
                if root is None or not (root / plan_repo.MANIFEST).is_file():
                    raise ValueError(f"no {plan_repo.MANIFEST} found at {path!r}")
                plan_repo.load_manifest(root)  # raises PlanRepoError (a ValueError) if malformed
            set_setting(conn, db.PLAN_REPO_PATH_KEY, path)
        log_event(conn, "settings", "app", {k: body[k] for k in ("dry_run", "plan_repo_path") if k in body})
        return {"ok": True}, 200
    return await _db(fn)


async def check_plan_repo(request, ctx):
    """GET /plan-repo: health of the configured communication-plan repo."""
    def read(conn):
        from . import db
        return db.plan_repo_path(conn), 200
    path, _ = await asyncio.to_thread(_tx, read)
    from . import plan_repo
    root = plan_repo.resolve_root(path)
    if root is None:
        return web.json_response({"ok": False, "configured": False,
                                  "error": "no communication-plan repo configured"}, status=200)
    res = await asyncio.to_thread(plan_repo.summary, root)
    res["configured"] = True
    return web.json_response(res, status=200 if res.get("ok") else 400)


async def check_sharepoint(request, ctx):
    def read(conn):
        return get_setting(conn, "sharepoint_url", ""), 200
    url, _ = await asyncio.to_thread(_tx, read)
    if not url:
        return web.json_response({"ok": False, "error": "no SharePoint folder set"}, status=400)
    from .sharepoint import check_folder
    res = await asyncio.to_thread(check_folder, url)
    res.pop("drive_id", None)
    res.pop("item_id", None)
    return web.json_response(res, status=200 if res.get("ok") else 502)


# ── channels ──────────────────────────────────────────────────────────────────

def _channel_values(body: dict, creating: bool, allowed_streams=None) -> dict:
    out: dict[str, Any] = {}
    allowed_streams = tuple(allowed_streams) if allowed_streams is not None else STREAMS
    if body.get("teams_link"):
        addr = parse_teams_link(body["teams_link"])
        out.update(kind=addr["kind"], team_id=addr["team_id"], thread_id=addr["thread_id"],
                   teams_link=str(body["teams_link"]).strip())
        if not body.get("name"):
            out["name"] = addr["name"]
    if "name" in body and body["name"]:
        out["name"] = " ".join(str(body["name"]).split())[:120]
    if "timezone" in body:
        from zoneinfo import ZoneInfo
        ZoneInfo(str(body["timezone"]))  # raises for an unknown zone
        out["timezone"] = str(body["timezone"])
    if "slots" in body:
        out["slots"] = json.dumps(schedule.validate_slots(body["slots"]))
    if "blackouts" in body:
        out["blackouts"] = json.dumps(schedule.validate_blackouts(body["blackouts"]))
    if "streams" in body:
        streams = [s for s in body["streams"] or [] if s in allowed_streams]
        out["streams"] = json.dumps(streams)
    for key, lo, hi in (("max_per_day", 0, 20), ("max_per_week", 0, 100)):
        if key in body:
            v = int(body[key])
            if not lo <= v <= hi:
                raise ValueError(f"{key} must be {lo} to {hi}")
            out[key] = v
    if "min_gap_hours" in body:
        v = float(body["min_gap_hours"])
        if not 0 <= v <= 72:
            raise ValueError("min_gap_hours must be 0 to 72")
        out["min_gap_hours"] = v
    for key in ("dry_run", "active"):
        if key in body:
            out[key] = int(bool(body[key]))
    if "disclosure" in body:
        d = body["disclosure"]
        out["disclosure"] = None if d is None else " ".join(str(d).split())[:200]
    if creating:
        out.setdefault("name", "Unnamed channel")
        out.setdefault("slots", json.dumps(schedule.DEFAULT_SLOTS))
        out.setdefault("blackouts", json.dumps(schedule.DEFAULT_BLACKOUTS))
        out.setdefault("streams", json.dumps(list(STREAMS)))
        out.setdefault("dry_run", 1)
        out["created_at"] = now_iso()
    return out


async def list_channels(request, ctx):
    def fn(conn):
        from . import db, plan_repo
        root = plan_repo.resolve_root(db.plan_repo_path(conn))
        if root is not None:
            # Repo-sourced channels: read-only view, shaped like a DB channel for the UI.
            try:
                chans = plan_repo.load_channels(root)
            except plan_repo.PlanRepoError as exc:
                return {"ok": False, "source": "plan-repo", "read_only": True,
                        "error": str(exc), "channels": []}, 200
            for c in chans:
                c["rules"] = schedule.describe(c)
            return {"ok": True, "source": "plan-repo", "read_only": True, "channels": chans}, 200
        rows = conn.execute("SELECT id FROM channels ORDER BY active DESC, id").fetchall()
        return {"ok": True, "source": "db", "read_only": False,
                "channels": [_channel(conn, r["id"]) for r in rows]}, 200
    return await _db(fn)


def _refuse_if_repo(conn) -> tuple[dict, int] | None:
    """When a plan repo is configured, channels are read-only (they live in the repo)."""
    from . import db, plan_repo

    if plan_repo.resolve_root(db.plan_repo_path(conn)) is not None:
        return {"ok": False, "read_only": True,
                "error": "channels come from the communication-plan repo; edit the plan files there, "
                         "not in the app"}, 409
    return None


async def create_channel(request, ctx):
    body = await _body(request)

    def fn(conn):
        refused = _refuse_if_repo(conn)
        if refused:
            return refused
        from .db import active_streams
        vals = _channel_values(body, creating=True, allowed_streams=active_streams(conn))
        cur = conn.execute(f"INSERT INTO channels ({', '.join(vals)}) VALUES ({', '.join('?' for _ in vals)})",
                           tuple(vals.values()))
        log_event(conn, "channel_added", f"channel:{cur.lastrowid}", {"name": vals["name"]})
        return {"ok": True, "channel": _channel(conn, cur.lastrowid)}, 201
    return await _db(fn)


async def delete_channel(request, ctx):
    """DELETE /channels/{id}: removes the channel and its deliveries (planned ones are dropped,
    messages stay in the backlog). Refused when it holds real Teams posts: deactivate it instead,
    so the post history is kept."""
    cid = _id(request)

    def fn(conn):
        refused = _refuse_if_repo(conn)
        if refused:
            return refused
        c = _channel(conn, cid)
        if not c:
            return {"ok": False, "error": "no such channel"}, 404
        posted = conn.execute("SELECT COUNT(*) FROM deliveries WHERE channel_id = ? AND status = 'posted'",
                              (cid,)).fetchone()[0]
        if posted:
            return {"ok": False, "error": f"{posted} real post(s) went to this channel; untick Active instead "
                                           "to keep their history"}, 409
        dropped = conn.execute("DELETE FROM deliveries WHERE channel_id = ?", (cid,)).rowcount
        conn.execute("DELETE FROM channels WHERE id = ?", (cid,))
        log_event(conn, "channel_deleted", f"channel:{cid}", {"name": c["name"], "deliveries_dropped": dropped,
                                                            "by": _user(request)})
        return {"ok": True, "deliveries_dropped": dropped}, 200
    return await _db(fn)


async def update_channel(request, ctx):
    cid, body = _id(request), await _body(request)

    def fn(conn):
        refused = _refuse_if_repo(conn)
        if refused:
            return refused
        if not _channel(conn, cid):
            return {"ok": False, "error": "no such channel"}, 404
        from .db import active_streams
        vals = _channel_values(body, creating=False, allowed_streams=active_streams(conn))
        if vals:
            conn.execute(f"UPDATE channels SET {', '.join(f'{k} = ?' for k in vals)} WHERE id = ?",
                         (*vals.values(), cid))
            log_event(conn, "channel_changed", f"channel:{cid}", {"fields": sorted(vals)})
        return {"ok": True, "channel": _channel(conn, cid)}, 200
    return await _db(fn)


async def parse_link(request, ctx):
    body = await _body(request)
    try:
        return web.json_response({"ok": True, **parse_teams_link(body.get("teams_link"))})
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)


# ── items ─────────────────────────────────────────────────────────────────────

def _item_view(conn, item: dict) -> dict:
    ok, why = compose.publishable(item)
    item["publishable"], item["publishable_note"] = ok, why
    item["deliveries"] = conn.execute(
        "SELECT COUNT(*) FROM deliveries d JOIN messages m ON m.id = d.message_id WHERE m.item_id = ? "
        "AND d.status IN ('planned','posted','dry-posted')", (item["id"],)).fetchone()[0]
    return item


async def list_items(request, ctx):
    stream, q = request.query.get("stream", ""), request.query.get("q", "").strip().lower()

    def fn(conn):
        sql, args = "SELECT * FROM items WHERE 1=1", []
        if stream:
            sql, args = sql + " AND stream = ?", args + [stream]
        if q:
            sql, args = sql + " AND (lower(title) LIKE ? OR lower(summary) LIKE ?)", args + [f"%{q}%"] * 2
        rows = conn.execute(sql + " ORDER BY priority DESC, item_date DESC LIMIT 500", args).fetchall()
        return {"ok": True, "items": [_item_view(conn, row_dict(r, ITEM_JSON)) for r in rows]}, 200
    return await _db(fn)


async def import_items(request, ctx):
    body = await _body(request)
    items = body.get("items")
    if items is None and body.get("path"):
        path = Path(str(body["path"])).expanduser()
        if path.suffix != ".json" or not path.is_file():
            return web.json_response({"ok": False, "error": "path must be an existing .json file"}, status=400)
        items = json.loads(await asyncio.to_thread(path.read_text)).get("items")
    if not isinstance(items, list):
        return web.json_response({"ok": False, "error": "send {items: [...]} or {path}"}, status=400)
    return await _db(lambda conn: (catalog.import_items(conn, items), 200))


async def update_item(request, ctx):
    iid, body = _id(request), await _body(request)
    allowed = {"title", "summary", "how_it_works", "url", "priority", "make_video", "status", "notes",
               "stream", "channels", "personal_space", "poc"}

    def fn(conn):
        if not _item(conn, iid):
            return {"ok": False, "error": "no such item"}, 404
        from .db import active_streams
        valid_streams = active_streams(conn)
        vals = {}
        for k, v in body.items():
            if k not in allowed:
                continue
            if k == "url" and v and not str(v).startswith("https://"):
                raise ValueError("url must be https")
            if k == "stream" and v not in valid_streams:
                raise ValueError("unknown stream")
            if k == "status" and v not in ("new", "ready", "retired"):
                raise ValueError("status is new, ready or retired")
            vals[k] = json.dumps(v) if k == "channels" and v is not None else v
        if vals:
            conn.execute(f"UPDATE items SET {', '.join(f'{k} = ?' for k in vals)} WHERE id = ?",
                         (*vals.values(), iid))
        return {"ok": True, "item": _item_view(conn, _item(conn, iid))}, 200
    return await _db(fn)


async def package_item(request, ctx):
    """POST /items/{id}/package {dry_run?: bool} -- build (and upload) the SharePoint package."""
    iid, body = _id(request), await _body(request)
    key = f"package:{iid}"
    if key in _BUSY:
        return web.json_response({"ok": False, "error": "already packaging this item"}, status=409)
    item, _ = await asyncio.to_thread(_tx, lambda conn: (_item(conn, iid), 200))
    if not item:
        return web.json_response({"ok": False, "error": "no such item"}, status=404)
    settings, _ = await asyncio.to_thread(_tx, lambda conn: ({
        "url": get_setting(conn, "sharepoint_url", ""), "dry": bool(get_setting(conn, "dry_run", True))}, 200))
    dry = bool(body.get("dry_run", settings["dry"]))
    if not dry and not settings["url"]:
        return web.json_response({"ok": False, "error": "set the SharePoint folder first"}, status=400)
    _BUSY.add(key)
    try:
        pkg = await asyncio.to_thread(content.build_package, item, day=body.get("day"))
        if not dry and pkg["files"]:
            pkg = await asyncio.to_thread(content.upload_package, settings["url"], pkg)
        pkg["dry_run"] = dry
        pkg["at"] = now_iso()

        def save(conn):
            link = pkg.get("link")
            conn.execute("UPDATE items SET package = ?, url = COALESCE(?, url), status = CASE WHEN ? THEN "
                         "'ready' ELSE status END WHERE id = ?", (json.dumps(pkg), link, 1 if link else 0, iid))
            if link:  # put the fresh link into drafts that still wait for it
                conn.execute("UPDATE messages SET body = replace(body, 'link added when the content is published.', ?) "
                             "WHERE item_id = ? AND status = 'draft'",
                             (f"{compose.link_label(link, item['kind'])}: {link}", iid))
            log_event(conn, "packaged", f"item:{iid}", {"folder": pkg["folder"], "dry_run": dry,
                                                       "files": [f["name"] for f in pkg["files"]],
                                                       "errors": pkg["errors"]})
            return {"ok": not pkg["errors"] and bool(pkg["files"]), "package": pkg}, 200
        return await _db(save)
    finally:
        _BUSY.discard(key)


async def package_plan(request, ctx):
    iid = _id(request)

    def fn(conn):
        item = _item(conn, iid)
        if not item:
            return {"ok": False, "error": "no such item"}, 404
        return {"ok": True, "folder": content.folder_name(item), **content.plan_files(item)}, 200
    return await _db(fn)


# ── messages ──────────────────────────────────────────────────────────────────

def _message_view(conn, mid: int) -> dict | None:
    m = row_dict(conn.execute("SELECT * FROM messages WHERE id = ?", (mid,)).fetchone())
    if not m:
        return None
    m["item"] = _item(conn, m["item_id"])
    m["warnings"] = compose.lint(m["headline"], m["body"], m["item"])
    m["deliveries"] = [dict(r) for r in conn.execute(
        "SELECT d.*, c.name AS channel_name FROM deliveries d JOIN channels c ON c.id = d.channel_id "
        "WHERE d.message_id = ? ORDER BY d.planned_at", (mid,))]
    return m


async def list_messages(request, ctx):
    status = request.query.get("status", "")

    def fn(conn):
        sql, args = "SELECT m.id, MIN(CASE WHEN d.status='planned' THEN d.planned_at END) AS next_at FROM messages m " \
                    "LEFT JOIN deliveries d ON d.message_id = m.id", []
        if status == "unplanned":  # the backlog: nothing planned or sent anywhere
            sql += (" WHERE m.status != 'rejected' AND NOT EXISTS (SELECT 1 FROM deliveries x WHERE x.message_id = m.id "
                    "AND x.status IN ('planned','posted','dry-posted'))")
        elif status:
            sql, args = sql + " WHERE m.status = ?", [status]
        rows = conn.execute(sql + " GROUP BY m.id ORDER BY next_at IS NULL, next_at, m.id DESC LIMIT 300",
                            args).fetchall()
        return {"ok": True, "messages": [_message_view(conn, r["id"]) for r in rows]}, 200
    return await _db(fn)


async def create_message(request, ctx):
    """POST /messages {item_id, headline?, body?} -- a draft from the template or given text."""
    body = await _body(request)

    def fn(conn):
        item = _item(conn, int(body.get("item_id") or 0))
        if not item:
            return {"ok": False, "error": "no such item"}, 404
        draft = compose.compose(item)
        headline = str(body.get("headline") or draft["headline"])[:160]
        text = str(body.get("body") or draft["body"])[:3000]
        cur = conn.execute("INSERT INTO messages (item_id, headline, body, status, created_at, updated_at) "
                           "VALUES (?, ?, ?, 'draft', ?, ?)", (item["id"], headline, text, now_iso(), now_iso()))
        return {"ok": True, "message": _message_view(conn, cur.lastrowid)}, 201
    return await _db(fn)


async def edit_message(request, ctx):
    """PATCH /messages/{id} {headline?, body?} -- an edit sends an approved message back to draft."""
    mid, body = _id(request), await _body(request)

    def fn(conn):
        m = _message_view(conn, mid)
        if not m:
            return {"ok": False, "error": "no such message"}, 404
        headline = str(body.get("headline", m["headline"])).strip()[:160]
        text = str(body.get("body", m["body"])).strip()[:3000]
        if not headline or not text:
            raise ValueError("headline and body must not be empty")
        changed = headline != m["headline"] or text != m["body"]
        conn.execute("UPDATE messages SET headline = ?, body = ?, updated_at = ?, status = CASE WHEN ? THEN "
                     "'draft' ELSE status END, approved_at = CASE WHEN ? THEN NULL ELSE approved_at END WHERE id = ?",
                     (headline, text, now_iso(), int(changed), int(changed), mid))
        if changed:
            log_event(conn, "edited", f"message:{mid}", {"by": _user(request)})
        return {"ok": True, "message": _message_view(conn, mid)}, 200
    return await _db(fn)


async def approve_message(request, ctx):
    mid, body = _id(request), await _body(request)

    def fn(conn):
        m = _message_view(conn, mid)
        if not m:
            return {"ok": False, "error": "no such message"}, 404
        if "https://" not in m["body"]:
            return {"ok": False, "error": "the message has no link yet: publish the content first"}, 400
        conn.execute("UPDATE messages SET status = 'approved', reviewer = ?, review_note = ?, approved_at = ?, "
                     "updated_at = ? WHERE id = ?",
                     (_user(request), str(body.get("note") or "")[:500], now_iso(), now_iso(), mid))
        log_event(conn, "approved", f"message:{mid}", {"by": _user(request)})
        return {"ok": True, "message": _message_view(conn, mid)}, 200
    return await _db(fn)


async def reject_message(request, ctx):
    mid, body = _id(request), await _body(request)

    def fn(conn):
        if not _message_view(conn, mid):
            return {"ok": False, "error": "no such message"}, 404
        conn.execute("UPDATE messages SET status = 'rejected', reviewer = ?, review_note = ?, updated_at = ? "
                     "WHERE id = ?", (_user(request), str(body.get("note") or "")[:500], now_iso(), mid))
        conn.execute("UPDATE deliveries SET status = 'cancelled', error = 'message rejected' "
                     "WHERE message_id = ? AND status = 'planned'", (mid,))
        log_event(conn, "rejected", f"message:{mid}", {"by": _user(request), "note": body.get("note")})
        return {"ok": True, "message": _message_view(conn, mid)}, 200
    return await _db(fn)


async def unapprove_message(request, ctx):
    mid = _id(request)

    def fn(conn):
        conn.execute("UPDATE messages SET status = 'draft', approved_at = NULL, updated_at = ? WHERE id = ? "
                     "AND status IN ('approved','rejected')", (now_iso(), mid))
        return {"ok": True, "message": _message_view(conn, mid)}, 200
    return await _db(fn)


async def rewrite_message(request, ctx):
    from .hooks import get_app_ctx
    from .rewrite import rewrite

    mid, body = _id(request), await _body(request)
    m, _ = await asyncio.to_thread(_tx, lambda conn: (_message_view(conn, mid), 200))
    if not m:
        return web.json_response({"ok": False, "error": "no such message"}, status=404)
    res = await rewrite(get_app_ctx() or ctx, m["item"] or {}, m["headline"], m["body"],
                        str(body.get("instruction") or ""))
    if not res.get("ok"):
        return web.json_response(res, status=502)

    def save(conn):
        conn.execute("UPDATE messages SET headline = ?, body = ?, status = 'draft', approved_at = NULL, "
                     "updated_at = ? WHERE id = ?", (res["headline"], res["body"], now_iso(), mid))
        log_event(conn, "rewritten", f"message:{mid}", {"instruction": body.get("instruction")})
        return {"ok": True, "message": _message_view(conn, mid)}, 200
    return await _db(save)


async def preview_message(request, ctx):
    mid = _id(request)

    def fn(conn):
        m = _message_view(conn, mid)
        if not m:
            return {"ok": False, "error": "no such message"}, 404
        cid = request.query.get("channel")
        channel = _channel(conn, int(cid)) if cid and cid.isdigit() else {"disclosure": None}
        return {"ok": True, "headline": m["headline"], "html": teams_post.render(channel or {}, m["body"], m["headline"])}, 200
    return await _db(fn)


# ── deliveries / plan ─────────────────────────────────────────────────────────

async def list_deliveries(request, ctx):
    start = parse_iso(request.query.get("from")) or (now_utc() - _dt.timedelta(days=1))
    end = parse_iso(request.query.get("to")) or (start + _dt.timedelta(days=14))

    def fn(conn):
        rows = conn.execute(
            "SELECT d.*, c.name AS channel_name, c.timezone, c.dry_run AS channel_dry_run, m.headline, "
            "m.status AS message_status, i.stream, i.title AS item_title, i.id AS item_id FROM deliveries d "
            "LEFT JOIN channels c ON c.id = d.channel_id JOIN messages m ON m.id = d.message_id "
            "JOIN items i ON i.id = m.item_id WHERE d.planned_at >= ? AND d.planned_at < ? "
            "AND d.status != 'cancelled' ORDER BY d.planned_at, d.channel_id", (iso(start), iso(end))).fetchall()
        out = [dict(r) for r in rows]
        # Repo mode: fill channel display fields from the plan repo for rows with no DB channel.
        if any(r["channel_name"] is None for r in out):
            repo = {c["id"]: c for c in planner.load_channels(conn, only_active=False)}
            for r in out:
                if r["channel_name"] is None and r["channel_id"] in repo:
                    rc = repo[r["channel_id"]]
                    r["channel_name"], r["timezone"], r["channel_dry_run"] = rc["name"], rc["timezone"], int(rc["dry_run"])
        return {"ok": True, "deliveries": out}, 200
    return await _db(fn)


async def add_delivery(request, ctx):
    """POST /deliveries {message_id, channel_id, planned_at? ISO | date? 'YYYY-MM-DD' + time? 'HH:MM'}
    Nothing = the channel's next free slot; date alone = first free slot on or after it;
    date + time = that exact time in the channel's timezone."""
    body = await _body(request)

    def fn(conn):
        mid, cid = int(body.get("message_id") or 0), int(body.get("channel_id") or 0)
        c = _channel(conn, cid)
        if not c:
            return {"ok": False, "error": "no such channel"}, 404
        when = parse_iso(body.get("planned_at")) if body.get("planned_at") else None
        day = _dt.date.fromisoformat(str(body["date"])) if body.get("date") else None
        if day and body.get("time"):
            minutes = schedule.parse_hhmm(str(body["time"]))
            when = _dt.datetime.combine(day, _dt.time(minutes // 60, minutes % 60), tzinfo=schedule.tz_of(c))
        res = planner.queue(conn, mid, cid, planned_at=when, on_or_after=day, by=_user(request))
        return res, (201 if res["ok"] else 409)
    return await _db(fn)


async def move_delivery(request, ctx):
    """PATCH /deliveries/{id} {channel_id?, planned_at? (ISO), date? 'YYYY-MM-DD', time? 'HH:MM'}

    Postpone and/or move to another channel. ``date`` + ``time`` are read in the
    target channel's timezone; ``date`` alone = first allowed slot on or after it;
    nothing = next allowed slot from now."""
    did, body = _id(request), await _body(request)

    def fn(conn):
        cid = int(body["channel_id"]) if body.get("channel_id") else None
        when = parse_iso(body.get("planned_at")) if body.get("planned_at") else None
        day = None
        if body.get("date"):
            day = _dt.date.fromisoformat(str(body["date"]))
            if body.get("time"):
                row = conn.execute("SELECT channel_id FROM deliveries WHERE id = ?", (did,)).fetchone()
                target = _channel(conn, cid or (row["channel_id"] if row else 0))
                if not target:
                    return {"ok": False, "error": "no such delivery or channel"}, 404
                minutes = schedule.parse_hhmm(str(body["time"]))
                when = _dt.datetime.combine(day, _dt.time(minutes // 60, minutes % 60),
                                            tzinfo=schedule.tz_of(target))
        res = planner.reschedule(conn, did, channel_id=cid, planned_at=when, on_or_after=day, by=_user(request))
        return res, (200 if res["ok"] else 409)
    return await _db(fn)


async def cancel_delivery(request, ctx):
    did = _id(request)

    def fn(conn):
        conn.execute("UPDATE deliveries SET status = 'cancelled', error = 'cancelled by reviewer' "
                     "WHERE id = ? AND status IN ('planned','failed')", (did,))
        log_event(conn, "cancelled", f"delivery:{did}", {"by": _user(request)})
        return {"ok": True}, 200
    return await _db(fn)


async def retry_delivery(request, ctx):
    """POST /deliveries/{id}/retry -- send a dry-posted, failed or skipped delivery again, now."""
    did = _id(request)

    def fn(conn):
        from .dispatcher import retry
        res = retry(conn, did, by=_user(request))
        return res, (200 if res["ok"] else 409)
    return await _db(fn)


async def make_plan(request, ctx):
    """POST /plan {start: 'YYYY-MM-DD' (local), days: 1..30, replace?: true, channel_ids?: [...]}"""
    body = await _body(request)

    def fn(conn):
        try:
            start = _dt.date.fromisoformat(str(body.get("start") or ""))
        except ValueError:
            start = (now_utc() + _dt.timedelta(days=1)).date()
        days = int(body.get("days") or 5)
        if not 1 <= days <= 30:
            raise ValueError("days must be 1 to 30")
        ids = [int(x) for x in body.get("channel_ids") or []] or None
        return planner.build_plan(conn, start, days, replace=bool(body.get("replace", True)), channel_ids=ids), 200
    return await _db(fn)


async def run_dispatch(request, ctx):
    from .hooks import tick
    try:
        return web.json_response({"ok": True, **(await asyncio.to_thread(tick))})
    except Exception as exc:
        return web.json_response({"ok": False, "error": type(exc).__name__}, status=500)


async def list_events(request, ctx):
    def fn(conn):
        rows = conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT 200").fetchall()
        return {"ok": True, "events": [row_dict(r, ("payload",)) for r in rows]}, 200
    return await _db(fn)


# ── Teams sign-in ─────────────────────────────────────────────────────────────

async def teams_status(request, ctx):
    try:
        return web.json_response({"ok": True, **(await asyncio.to_thread(auth.status))})
    except Exception as exc:
        return web.json_response({"ok": False, "error": type(exc).__name__}, status=500)


async def teams_signin(request, ctx):
    if "signin" in _BUSY:
        return web.json_response({"ok": False, "error": "a sign-in is already in progress"}, status=409)
    _BUSY.add("signin")
    try:
        cred = await asyncio.to_thread(lambda: auth.get_credential(interactive=True))
        return web.json_response({"ok": True, "expires_at": cred.get("expires_at"), "source": cred.get("source")})
    except Exception as exc:
        return web.json_response({"ok": False, "error": str(exc)[:300]}, status=502)
    finally:
        _BUSY.discard("signin")


RESERVED = ("config", "dev", "disable", "enable", "manifest", "migrate-cleanup", "open", "token",
            "uninstall", "update")


def register_routes(ctx):
    return [
        AppRoute("GET", "/overview", get_overview),
        AppRoute("POST", "/settings", save_settings),
        AppRoute("POST", "/sharepoint/check", check_sharepoint),
        AppRoute("GET", "/plan-repo", check_plan_repo),
        AppRoute("GET", "/channels", list_channels),
        AppRoute("POST", "/channels", create_channel),
        AppRoute("POST", "/channels/parse-link", parse_link),
        AppRoute("PATCH", "/channels/{id}", update_channel),
        AppRoute("DELETE", "/channels/{id}", delete_channel),
        AppRoute("GET", "/items", list_items),
        AppRoute("POST", "/items/import", import_items),
        AppRoute("PATCH", "/items/{id}", update_item),
        AppRoute("GET", "/items/{id}/package", package_plan),
        AppRoute("POST", "/items/{id}/package", package_item),
        AppRoute("GET", "/messages", list_messages),
        AppRoute("POST", "/messages", create_message),
        AppRoute("PATCH", "/messages/{id}", edit_message),
        AppRoute("POST", "/messages/{id}/approve", approve_message),
        AppRoute("POST", "/messages/{id}/reject", reject_message),
        AppRoute("POST", "/messages/{id}/unapprove", unapprove_message),
        AppRoute("POST", "/messages/{id}/rewrite", rewrite_message),
        AppRoute("GET", "/messages/{id}/preview", preview_message),
        AppRoute("GET", "/deliveries", list_deliveries),
        AppRoute("POST", "/deliveries", add_delivery),
        AppRoute("PATCH", "/deliveries/{id}", move_delivery),
        AppRoute("POST", "/deliveries/{id}/cancel", cancel_delivery),
        AppRoute("POST", "/deliveries/{id}/retry", retry_delivery),
        AppRoute("POST", "/plan", make_plan),
        AppRoute("POST", "/dispatch/run", run_dispatch),
        AppRoute("GET", "/events", list_events),
        AppRoute("GET", "/teams/status", teams_status),
        AppRoute("POST", "/teams/signin", teams_signin),
    ]
