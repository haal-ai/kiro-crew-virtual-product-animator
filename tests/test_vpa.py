"""Unit tests for the Virtual Product Animator. No network, no gateway."""

from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend import catalog, compose, content, dispatcher, planner, schedule, sharepoint, teams_post  # noqa: E402
from backend.db import get_db, init_db, set_setting  # noqa: E402
from backend.links import parse_teams_link  # noqa: E402

UTC = dt.timezone.utc
PARIS = {"timezone": "Europe/Paris", "slots": schedule.DEFAULT_SLOTS, "blackouts": schedule.DEFAULT_BLACKOUTS,
         "max_per_day": 2, "max_per_week": 8, "min_gap_hours": 3, "streams": []}
CHANNEL_LINK = ("https://teams.microsoft.com/l/channel/19%3Aabc123%40thread.tacv2/AI%20news"
                "?groupId=22222222-2222-4222-8222-222222222222&tenantId=x")


def paris(y, m, d, hh, mm=0):
    from zoneinfo import ZoneInfo
    return dt.datetime(y, m, d, hh, mm, tzinfo=ZoneInfo("Europe/Paris")).astimezone(UTC)


# ── schedule ──────────────────────────────────────────────────────────────────

def test_friday_afternoon_and_weekend_blocked():
    assert schedule.blackout_at(PARIS, paris(2026, 10, 9, 14, 30)) == "Friday afternoon"
    assert schedule.blackout_at(PARIS, paris(2026, 10, 9, 9, 30)) is None
    assert schedule.blackout_at(PARIS, paris(2026, 10, 10, 9, 30)) == "weekend"


def test_rhythm_limits():
    t = paris(2026, 10, 5, 9, 30)
    assert schedule.rhythm_problems(PARIS, t, []) == []
    assert "less than 3 h" in " ".join(schedule.rhythm_problems(PARIS, t, [paris(2026, 10, 5, 8, 0)]))
    two = [paris(2026, 10, 5, 7, 0), paris(2026, 10, 5, 18, 0)]
    assert any("that day" in p for p in schedule.rhythm_problems(PARIS, t, two))
    week = [paris(2026, 9, 29 + i, 10) for i in range(2)] + [paris(2026, 10, i, 10) for i in range(1, 5)] + \
        [paris(2026, 9, 30, 15), paris(2026, 10, 1, 15)]
    assert any("7 days" in p for p in schedule.rhythm_problems(PARIS, t, week))


def test_next_allowed_skips_friday_afternoon_to_monday():
    nxt = schedule.next_allowed(PARIS, paris(2026, 10, 9, 10, 0), [])
    assert nxt[0] == paris(2026, 10, 12, 9, 30) and nxt[1] == "morning"


def test_slot_validation():
    with pytest.raises(ValueError):
        schedule.validate_slots([{"label": "x", "time": "25:00", "days": [0]}])
    with pytest.raises(ValueError):
        schedule.validate_blackouts([{"days": [4], "from": "14:00", "to": "12:00"}])


# ── links ─────────────────────────────────────────────────────────────────────

def test_channel_link():
    a = parse_teams_link(CHANNEL_LINK)
    assert a == {"kind": "channel", "team_id": "22222222-2222-4222-8222-222222222222",
                 "thread_id": "19:abc123@thread.tacv2", "name": "AI news"}


def test_chat_link_and_raw_id():
    a = parse_teams_link("https://teams.microsoft.com/l/chat/19%3Ameeting_x%40thread.v2/conversations?context=%7B%7D")
    assert a["kind"] == "chat" and a["thread_id"] == "19:meeting_x@thread.v2" and a["team_id"] is None
    assert parse_teams_link("19:abc@thread.v2")["kind"] == "chat"


def test_bad_links():
    for bad in ("https://evil.example/l/channel/19%3Aa%40thread.tacv2/x?groupId=22222222-2222-4222-8222-222222222222",
                "https://teams.microsoft.com/l/channel/19%3Aa%40thread.tacv2/x",
                "https://teams.microsoft.com/l/app/whatever", ""):
        with pytest.raises(ValueError):
            parse_teams_link(bad)


# ── compose ───────────────────────────────────────────────────────────────────

ITEM = {"stream": "kiro-crew", "kind": "confluence", "title": "Kiro Crew: the sandbox",
        "summary": "Agents run inside OS-level process isolation.",
        "how_it_works": "Each kiro-cli child runs under a seatbelt profile that denies writes outside the workspace.",
        "url": "https://example.atlassian.net/wiki/spaces/DEMO/pages/1"}


def test_compose_has_three_parts_and_no_warnings():
    m = compose.compose(ITEM)
    assert "**Check it:** Read the Confluence page: https://" in m["body"]
    assert "**How it works:**" in m["body"]
    assert compose.lint(m["headline"], m["body"]) == []


def test_publishable_rules():
    assert compose.publishable(ITEM)[0]
    assert not compose.publishable({**ITEM, "personal_space": 1})[0]
    assert not compose.publishable({**ITEM, "notes": "draft, do not post"})[0]
    assert compose.publishable({**ITEM, "url": None, "local": {"pptx": "/x.pptx"}})[0]
    assert not compose.publishable({**ITEM, "url": None, "local": {}})[0]


def test_lint_flags_hype_and_missing_link():
    w = compose.lint("x", "A revolutionary thing.")
    assert any("marketing" in x for x in w) and any("no link" in x for x in w)


# ── planner + dispatcher on a temp DB ─────────────────────────────────────────

@pytest.fixture()
def conn(tmp_path):
    path = tmp_path / "t.db"
    init_db(path)
    c = get_db(path)
    yield c
    c.close()


def _channel(conn, name, streams=None, max_week=10):
    cur = conn.execute(
        "INSERT INTO channels (name, kind, team_id, thread_id, timezone, slots, blackouts, max_per_day, "
        "max_per_week, min_gap_hours, streams, dry_run, active) VALUES (?, 'channel', 'bc50b871-ef09-499c-b076-"
        "3a3f475738d4', '19:a@thread.tacv2', 'Europe/Paris', ?, ?, 2, ?, 3, ?, 1, 1)",
        (name, json.dumps(schedule.DEFAULT_SLOTS), json.dumps(schedule.DEFAULT_BLACKOUTS), max_week,
         json.dumps(streams or [])))
    return cur.lastrowid


def _items(conn):
    rows = []
    for stream in ("kiro-crew", "engineering-enablement", "market-news", "faq"):
        for n in range(6):
            rows.append({"id": f"{stream}-{n}", "stream": stream, "kind": "confluence", "title": f"{stream} {n}",
                         "summary": "s", "how_it_works": "h", "url": f"https://example.com/{stream}/{n}",
                         "priority": 100 - n})
    rows.append({"id": "private", "stream": "kiro-crew", "kind": "confluence", "title": "private",
                 "url": "https://example.com/p", "personal_space": True, "priority": 999})
    return catalog.import_items(conn, rows)


def test_plan_five_days_morning_mainstream_afternoon_rotation(conn):
    a = _channel(conn, "A")
    b = _channel(conn, "B", streams=["kiro-crew"])
    assert _items(conn)["added"] == 25
    now = paris(2026, 10, 4, 12)
    res = planner.build_plan(conn, dt.date(2026, 10, 5), 5, now=now)
    plan = res["deliveries"]
    a_rows = [p for p in plan if p["channel"] == "A"]
    # 5 mornings + 4 afternoons (Friday afternoon is blocked)
    assert len(a_rows) == 9
    assert all(p["stream"] == "kiro-crew" for p in a_rows if p["slot"] == "morning")
    afternoons = [p["stream"] for p in a_rows if p["slot"] == "afternoon"]
    assert len(set(afternoons)) == 3  # rotates through the three other streams
    # channel B only takes kiro-crew: gets the same morning news as A, no afternoon
    b_rows = [p for p in plan if p["channel"] == "B"]
    assert len(b_rows) == 5 and all(p["slot"] == "morning" for p in b_rows)
    assert {p["message_id"] for p in b_rows} <= {p["message_id"] for p in a_rows}
    # personal-space item never planned; no item repeated in one channel
    assert all(p["item"] != "private" for p in plan)
    assert len({p["item"] for p in a_rows}) == len(a_rows)
    # all drafts
    assert conn.execute("SELECT COUNT(*) FROM messages WHERE status != 'draft'").fetchone()[0] == 0
    # replanning replaces unapproved deliveries instead of stacking
    res2 = planner.build_plan(conn, dt.date(2026, 10, 5), 5, now=now)
    assert res2["cleared"] == len(plan)
    live = conn.execute("SELECT COUNT(*) FROM deliveries WHERE status = 'planned'").fetchone()[0]
    assert live == len(res2["deliveries"])
    assert a and b


def test_weekly_cap_limits_the_plan(conn):
    _channel(conn, "A", max_week=6)
    _items(conn)
    res = planner.build_plan(conn, dt.date(2026, 10, 5), 5, now=paris(2026, 10, 4, 12))
    assert len(res["deliveries"]) == 6
    assert any("7 days" in " ".join(s["why"]) for s in res["skipped"])


def test_dispatcher_waits_for_approval_then_dry_posts(conn):
    _channel(conn, "A")
    _items(conn)
    now = paris(2026, 10, 4, 12)
    planner.build_plan(conn, dt.date(2026, 10, 5), 1, now=now)
    first = conn.execute("SELECT * FROM deliveries ORDER BY planned_at LIMIT 1").fetchone()
    at = dt.datetime.fromisoformat(first["planned_at"].replace("Z", "+00:00")) + dt.timedelta(minutes=1)
    calls = []
    fake = lambda ch, s, b: calls.append((ch["name"], s)) or {"ok": True, "message_id": "m1", "path": "graph"}  # noqa
    assert dispatcher.run_once(conn, at, post=fake)["waiting"] == 1
    conn.execute("UPDATE messages SET status = 'approved' WHERE id = ?", (first["message_id"],))
    set_setting(conn, "dry_run", True)
    assert dispatcher.run_once(conn, at, post=fake)["dry"] == 1
    assert calls == []  # dry run never calls Teams
    status = conn.execute("SELECT status FROM deliveries WHERE id = ?", (first["id"],)).fetchone()[0]
    assert status == "dry-posted"
    # dry run turned off afterwards: Retry sends the same delivery for real
    set_setting(conn, "dry_run", False)
    conn.execute("UPDATE channels SET dry_run = 0")
    later = at + dt.timedelta(minutes=10)
    assert dispatcher.retry(conn, first["id"], later)["ok"]
    assert not dispatcher.retry(conn, first["id"], later)["ok"]  # planned: nothing to retry
    assert dispatcher.run_once(conn, later, post=fake)["sent"] == 1
    assert len(calls) == 1
    status = conn.execute("SELECT status FROM deliveries WHERE id = ?", (first["id"],)).fetchone()[0]
    assert status == "posted"


def test_dispatcher_live_posts_and_skips_late_unapproved(conn):
    cid = _channel(conn, "A")
    conn.execute("UPDATE channels SET dry_run = 0 WHERE id = ?", (cid,))
    set_setting(conn, "dry_run", False)
    _items(conn)
    planner.build_plan(conn, dt.date(2026, 10, 5), 1, now=paris(2026, 10, 4, 12))
    morning, afternoon = conn.execute("SELECT * FROM deliveries ORDER BY planned_at").fetchall()
    conn.execute("UPDATE messages SET status = 'approved' WHERE id = ?", (morning["message_id"],))
    calls = []
    fake = lambda ch, s, b: calls.append(s) or {"ok": True, "message_id": "m1", "path": "graph"}  # noqa
    late = paris(2026, 10, 5, 18)  # afternoon slot 14:30 + more than 2 h, not approved
    counts = dispatcher.run_once(conn, late, post=fake)
    assert counts["sent"] == 1 and counts["skipped"] == 1 and len(calls) == 1


def test_dispatcher_moves_out_of_a_new_blackout(conn):
    cid = _channel(conn, "A")
    _items(conn)
    planner.build_plan(conn, dt.date(2026, 10, 5), 1, now=paris(2026, 10, 4, 12))
    d = conn.execute("SELECT * FROM deliveries ORDER BY planned_at LIMIT 1").fetchone()
    conn.execute("UPDATE messages SET status = 'approved' WHERE id = ?", (d["message_id"],))
    conn.execute("UPDATE channels SET blackouts = ? WHERE id = ?",
                 (json.dumps([{"label": "all Monday", "days": [0], "from": "00:00", "to": "24:00"}]), cid))
    counts = dispatcher.run_once(conn, paris(2026, 10, 5, 9, 31), post=lambda *a: {"ok": True})
    assert counts["moved"] == 1
    moved = conn.execute("SELECT planned_at FROM deliveries WHERE id = ?", (d["id"],)).fetchone()[0]
    assert moved.startswith("2026-10-06")


def test_catalog_reimport_keeps_published_link(conn):
    catalog.import_items(conn, [{"id": "deck", "stream": "kiro-crew", "kind": "presentation", "title": "Deck",
                                 "local": {"pptx": "/x.pptx"}}])
    conn.execute("UPDATE items SET url = 'https://x.sharepoint.com/deck.pptx', package = '{}' WHERE slug = 'deck'")
    catalog.import_items(conn, [{"id": "deck", "stream": "kiro-crew", "kind": "presentation", "title": "Deck 2"}])
    row = conn.execute("SELECT title, url FROM items WHERE slug = 'deck'").fetchone()
    assert row["title"] == "Deck 2" and row["url"].endswith("deck.pptx")


# ── Teams + SharePoint (fake HTTP) ────────────────────────────────────────────

class _Resp:
    def __init__(self, status, data=None):
        self.status_code, self._data, self.reason, self.headers = status, data or {}, "", {}

    def json(self):
        return self._data


def test_post_message_channel_uses_graph_with_subject(monkeypatch):
    sent = []
    monkeypatch.setattr(teams_post, "_load_tokens", lambda: ("g", "c"))
    import requests
    monkeypatch.setattr(requests, "post", lambda url, **kw: sent.append((url, kw["json"])) or _Resp(201, {"id": "9"}))
    ch = {"kind": "channel", "team_id": "22222222-2222-4222-8222-222222222222", "thread_id": "19:a@thread.tacv2"}
    r = teams_post.post_message(ch, "Head", "**x** https://example.com")
    assert r["ok"] and r["message_id"] == "9" and r["path"] == "graph"
    url, payload = sent[0]
    assert url.endswith("/teams/22222222-2222-4222-8222-222222222222/channels/19:a@thread.tacv2/messages")
    assert payload["subject"] == "Head" and "<b>x</b>" in payload["body"]["content"]
    assert "AI-assisted" in payload["body"]["content"]


def test_post_message_falls_back_to_chatsvc_only_on_401(monkeypatch):
    seq = [_Resp(403), _Resp(201, {"OriginalArrivalTime": 5})]
    urls = []
    monkeypatch.setattr(teams_post, "_load_tokens", lambda: ("g", "c"))
    import requests
    monkeypatch.setattr(requests, "post", lambda url, **kw: urls.append(url) or seq.pop(0))
    r = teams_post.post_message({"kind": "chat", "thread_id": "19:a@thread.v2"}, "H", "b")
    assert r["ok"] and r["path"] == "chatsvc" and "/chats/" in urls[0] and "chatsvc" in urls[1]
    seq[:] = [_Resp(500)]
    urls.clear()
    r = teams_post.post_message({"kind": "chat", "thread_id": "19:a@thread.v2"}, "H", "b")
    assert not r["ok"] and len(urls) == 1  # a 500 may have posted: never retried


def test_post_message_refuses_bad_ids():
    assert not teams_post.post_message({"kind": "channel", "team_id": "x/../y", "thread_id": "19:a@thread.tacv2"},
                                       "h", "b")["ok"]
    assert not teams_post.post_message({"kind": "chat", "thread_id": ""}, "h", "b")["ok"]


def test_sharepoint_large_file_uses_upload_session(monkeypatch):
    calls = []
    monkeypatch.setattr(sharepoint, "_request", lambda m, url, tok, **kw: calls.append((m, url)) or
                        _Resp(200, {"uploadUrl": "https://up.example/s"}))
    puts = []
    monkeypatch.setattr(sharepoint, "_put_chunk", lambda url, chunk, headers: puts.append(headers["Content-Range"]) or
                        _Resp(201 if len(puts) == 2 else 202, {"webUrl": "https://x.sharepoint.com/f.mp4"}))
    data = b"x" * (sharepoint.CHUNK_BYTES + 10)
    r = sharepoint._upload_one("d", "f", "f.mp4", data, "tok")
    assert r["ok"] and r["web_url"].endswith("f.mp4")
    assert calls[0][1].endswith(":/f.mp4:/createUploadSession")
    assert puts == [f"bytes 0-{sharepoint.CHUNK_BYTES - 1}/{len(data)}",
                    f"bytes {sharepoint.CHUNK_BYTES}-{len(data) - 1}/{len(data)}"]


def test_no_reserved_route_names():
    from backend import routes
    paths = [r.path for r in routes.register_routes(SimpleNamespace())]
    assert not [p for p in paths if p.strip("/").split("/")[0] in routes.RESERVED]


def test_rewrite_parse():
    from backend.rewrite import parse
    assert parse('noise {"headline": "H", "body": "B"} tail') == {"headline": "H", "body": "B"}
    assert parse("no json") is None


def test_slug_cuts_on_word_boundary():
    from backend.util import slugify
    s = slugify("Virtual Support Engineer: a Kiro Crew app that answers in Teams", 50)
    assert s == "virtual-support-engineer-a-kiro-crew-app-that" and len(s) <= 50


def test_package_never_copies_deck_json(tmp_path, monkeypatch):
    (tmp_path / "deck.json").write_text("{}")
    (tmp_path / "deck.pptx").write_bytes(b"p")
    (tmp_path / "deck.html").write_text("<html>")
    monkeypatch.setattr(content, "STAGING_DIR", tmp_path / "staging")
    item = {"slug": "d", "title": "My deck", "kind": "presentation",
            "local": {"pptx": str(tmp_path / "deck.pptx"), "html": str(tmp_path / "deck.html"),
                      "json": str(tmp_path / "deck.json")}}
    pkg = content.build_package(item, day="2026-10-05")
    assert pkg["folder"] == "2026-10-05-my-deck"
    assert sorted(f["name"] for f in pkg["files"]) == ["my-deck.html", "my-deck.pptx"]
    assert not any(n.endswith(".json") for n in (f["name"] for f in pkg["files"]))
    # a video only when asked for
    assert not any(f["name"].endswith(".mp4") for f in content.plan_files(item)["files"])
    assert any(f["render"] == "mp4" for f in content.plan_files({**item, "make_video": 1})["files"])


def test_headline_has_tag_without_stutter_and_cut_is_clean():
    assert compose.headline_for(ITEM) == "Kiro Crew: the sandbox"
    assert compose.headline_for({**ITEM, "title": "The sandbox"}) == "Kiro Crew: The sandbox"
    assert compose.headline_for({"stream": "faq", "title": "FAQ: where do I start?"}) == "FAQ: where do I start?"
    long = "First sentence is here. " + "word " * 100
    assert compose._sentence(long, 60) == "First sentence is here."
    assert compose._sentence("word " * 100, 50).endswith("\u2026")


def test_postpone_to_a_later_date_takes_first_free_slot(conn):
    _channel(conn, "A")
    _items(conn)
    now = paris(2026, 10, 4, 12)
    planner.build_plan(conn, dt.date(2026, 10, 5), 1, now=now)
    first = conn.execute("SELECT d.*, i.stream FROM deliveries d JOIN messages m ON m.id = d.message_id "
                         "JOIN items i ON i.id = m.item_id ORDER BY planned_at LIMIT 1").fetchone()
    # postpone the Monday morning post to Friday: Friday morning slot (afternoon is blocked)
    res = planner.reschedule(conn, first["id"], on_or_after=dt.date(2026, 10, 9), now=now)
    assert res["ok"], res
    assert res["planned_at"].startswith("2026-10-09T07:30")  # 09:30 Paris
    # exact time inside the Friday-afternoon blackout is refused
    bad = planner.reschedule(conn, first["id"], planned_at=paris(2026, 10, 9, 15), now=now)
    assert not bad["ok"] and "blackout" in bad["error"]
    # a time in the past is refused
    assert not planner.reschedule(conn, first["id"], planned_at=paris(2026, 10, 1, 9), now=now)["ok"]


def test_move_to_another_channel_checks_stream_and_duplicates(conn):
    a = _channel(conn, "A")
    b = _channel(conn, "B", streams=["kiro-crew"])
    c = _channel(conn, "C")
    _items(conn)
    now = paris(2026, 10, 4, 12)
    planner.build_plan(conn, dt.date(2026, 10, 5), 1, now=now, channel_ids=[a])
    rows = conn.execute("SELECT d.id, d.message_id, i.stream FROM deliveries d JOIN messages m ON m.id = d.message_id "
                        "JOIN items i ON i.id = m.item_id WHERE d.channel_id = ? ORDER BY planned_at", (a,)).fetchall()
    morning, afternoon = rows[0], rows[1]
    # afternoon item is not kiro-crew: channel B refuses it
    refused = planner.reschedule(conn, afternoon["id"], channel_id=b, now=now)
    assert not refused["ok"] and "stream" in refused["error"]
    # morning kiro-crew item moves from A to B
    moved = planner.reschedule(conn, morning["id"], channel_id=b, now=now)
    assert moved["ok"] and moved["channel_id"] == b
    assert conn.execute("SELECT channel_id FROM deliveries WHERE id = ?", (morning["id"],)).fetchone()[0] == b
    # copy the afternoon delivery into C, then moving A's copy to C is a duplicate
    conn.execute("INSERT INTO deliveries (message_id, channel_id, planned_at, status) VALUES (?, ?, ?, 'planned')",
                 (afternoon["message_id"], c, "2026-10-06T12:30:00Z"))
    dup = planner.reschedule(conn, afternoon["id"], channel_id=c, now=now)
    assert not dup["ok"] and "already" in dup["error"]


def test_skipped_delivery_can_be_planned_again(conn):
    _channel(conn, "A")
    _items(conn)
    now = paris(2026, 10, 4, 12)
    planner.build_plan(conn, dt.date(2026, 10, 5), 1, now=now)
    did = conn.execute("SELECT id FROM deliveries ORDER BY planned_at LIMIT 1").fetchone()[0]
    conn.execute("UPDATE deliveries SET status = 'skipped', error = 'not approved in time' WHERE id = ?", (did,))
    res = planner.reschedule(conn, did, on_or_after=dt.date(2026, 10, 7), now=now)
    assert res["ok"]
    assert conn.execute("SELECT status FROM deliveries WHERE id = ?", (did,)).fetchone()[0] == "planned"


def test_video_series_package_keeps_every_video(tmp_path, monkeypatch):
    monkeypatch.setattr(content, "STAGING_DIR", tmp_path / "staging")
    vids = []
    for n in (1, 2):
        p = tmp_path / f"video{n}.mp4"
        p.write_bytes(b"x" * n)
        vids.append(str(p))
    item = {"title": "Five demo videos", "kind": "video", "local": {"videos": vids}}
    plan = content.plan_files(item)
    assert [f["name"] for f in plan["files"]] == ["video1.mp4", "video2.mp4"] and not plan["problems"]
    pkg = content.build_package(item, day="2026-10-04")
    assert pkg["folder"] == "2026-10-04-five-demo-videos" and len(pkg["files"]) == 2


def test_queue_unplanned_message_into_next_slot(conn):
    a = _channel(conn, "A")
    b = _channel(conn, "B", streams=["kiro-crew"])
    _items(conn)
    item = conn.execute("SELECT id FROM items WHERE slug = 'engineering-enablement-0'").fetchone()[0]
    d = compose.compose(planner.load_items(conn)[0])
    mid = conn.execute("INSERT INTO messages (item_id, headline, body, status) VALUES (?, ?, ?, 'draft')",
                       (item, d["headline"], d["body"])).lastrowid
    now = paris(2026, 10, 4, 12)
    # Engineering item: B does not take the stream
    assert "stream" in planner.queue(conn, mid, b, now=now)["error"]
    # next free slot in A for engineering = Monday afternoon (morning slot is kiro-crew only)
    res = planner.queue(conn, mid, a, now=now)
    assert res["ok"] and res["planned_at"] == "2026-10-05T12:30:00Z"
    # twice in the same channel is refused
    assert "already" in planner.queue(conn, mid, a, now=now)["error"]
    # from a date: first free engineering slot on or after Friday = Monday 12th afternoon (Friday afternoon blocked)
    conn.execute("UPDATE deliveries SET status = 'cancelled' WHERE id = ?", (res["delivery_id"],))
    later = planner.queue(conn, mid, a, on_or_after=dt.date(2026, 10, 9), now=now)
    assert later["planned_at"] == "2026-10-12T12:30:00Z"


def test_new_plan_keeps_hand_placed_posts(conn):
    a = _channel(conn, "A")
    _items(conn)
    now = paris(2026, 10, 4, 12)
    planner.build_plan(conn, dt.date(2026, 10, 5), 1, now=now)
    first = conn.execute("SELECT id, message_id FROM deliveries WHERE status='planned' ORDER BY planned_at").fetchone()
    planner.reschedule(conn, first["id"], planned_at=paris(2026, 10, 5, 11), now=now)  # moved by hand
    planner.build_plan(conn, dt.date(2026, 10, 5), 1, now=now)
    row = conn.execute("SELECT status, plan_id FROM deliveries WHERE id = ?", (first["id"],)).fetchone()
    assert row["status"] == "planned" and row["plan_id"] is None
    assert a


def test_moving_onto_a_taken_slot_swaps_the_two_posts(conn):
    _channel(conn, "A")
    _items(conn)
    now = paris(2026, 10, 4, 12)
    planner.build_plan(conn, dt.date(2026, 10, 5), 2, now=now)
    mon, tue = conn.execute("SELECT id, planned_at FROM deliveries WHERE slot_label='morning' AND status='planned' "
                            "ORDER BY planned_at").fetchall()[:2]
    res = planner.reschedule(conn, mon["id"], on_or_after=dt.date(2026, 10, 6), now=now)
    assert res["ok"] and res["swapped_with"]["delivery_id"] == tue["id"]
    got = dict(conn.execute("SELECT id, planned_at FROM deliveries WHERE id IN (?, ?)", (mon["id"], tue["id"])).fetchall())
    assert got[mon["id"]] == tue["planned_at"] and got[tue["id"]] == mon["planned_at"]
    # a morning (kiro-crew) post cannot swap with an afternoon engineering post: the engineering post does not fit the morning slot
    aft = conn.execute("SELECT id, planned_at FROM deliveries WHERE slot_label='afternoon' AND status='planned' "
                       "ORDER BY planned_at").fetchone()
    bad = planner.reschedule(conn, mon["id"], planned_at=dt.datetime.fromisoformat(aft["planned_at"].replace("Z", "+00:00")), now=now)
    assert not bad["ok"] and "cannot swap" in bad["error"]
    # a cancelled post says it is stale
    conn.execute("UPDATE deliveries SET status='cancelled' WHERE id=?", (tue["id"],))
    assert planner.reschedule(conn, tue["id"], on_or_after=dt.date(2026, 10, 7), now=now).get("stale")


def test_poc_app_message_says_proof_of_concept():
    item = {"title": "Team Hub", "stream": "kiro-crew", "kind": "confluence", "summary": "s.", "how_it_works": "h.",
            "url": "https://example.com/x", "poc": 1}
    d = compose.compose(item)
    assert compose.POC_LINE in d["body"] and not compose.lint(d["headline"], d["body"], item)
    bare = compose.compose({**item, "poc": 0})
    assert "proof-of-concept" in " ".join(compose.lint(bare["headline"], bare["body"], item))


def test_approved_morning_post_goes_out_when_the_machine_wakes_later(conn):
    _channel(conn, "A")
    _items(conn)
    planner.build_plan(conn, dt.date(2026, 10, 5), 1, now=paris(2026, 10, 4, 12))
    first = conn.execute("SELECT * FROM deliveries ORDER BY planned_at LIMIT 1").fetchone()
    conn.execute("UPDATE messages SET status='approved' WHERE id=?", (first["message_id"],))
    set_setting(conn, "dry_run", True)
    # planned 09:30; the Mac was asleep and the dispatcher first runs at 11:10: it still posts, once
    late = paris(2026, 10, 5, 11, 10)
    assert dispatcher.run_once(conn, late, post=lambda *a: {"ok": True})["dry"] == 1
    assert dispatcher.run_once(conn, late, post=lambda *a: {"ok": True})["dry"] == 0


def test_signin_failure_keeps_the_post_queued_then_gives_up(conn):
    ch = _channel(conn, "A")
    conn.execute("UPDATE channels SET dry_run = 0 WHERE id = ?", (ch,))
    _items(conn)
    planner.build_plan(conn, dt.date(2026, 10, 5), 1, now=paris(2026, 10, 4, 12))
    first = conn.execute("SELECT * FROM deliveries ORDER BY planned_at LIMIT 1").fetchone()
    conn.execute("UPDATE messages SET status='approved' WHERE id=?", (first["message_id"],))
    set_setting(conn, "dry_run", False)
    no_signin = lambda *a: {"ok": False, "error": "no Teams sign-in: RuntimeError"}  # noqa: E731
    assert dispatcher.run_once(conn, paris(2026, 10, 5, 9, 31), post=no_signin)["waiting"] == 1
    row = conn.execute("SELECT status, error FROM deliveries WHERE id=?", (first["id"],)).fetchone()
    assert row["status"] == "planned" and row["error"].startswith("waiting for the Teams sign-in")
    assert dispatcher.run_once(conn, paris(2026, 10, 5, 20, 0), post=no_signin)["failed"] == 1


# ── external communication-plan repo ──────────────────────────────────────────

from backend import db as _db  # noqa: E402
from backend import plan_repo  # noqa: E402

FIXTURE_REPO = Path(__file__).resolve().parent / "fixtures" / "plan-repo"


def test_plan_repo_topics_from_fixture():
    assert plan_repo.topic_ids(FIXTURE_REPO) == ("kiro-crew", "innovations")


def test_plan_repo_channels_derive_address_and_ids():
    chans = plan_repo.load_channels(FIXTURE_REPO)
    assert [c["id"] for c in chans] == [1, 2]
    product = chans[0]
    assert product["name"] == "Product" and product["kind"] == "channel"
    assert product["team_id"] == "22222222-2222-4222-8222-222222222222"
    assert product["thread_id"] == "19:abc123@thread.tacv2"
    assert product["streams"] == ["kiro-crew"]


def test_plan_repo_placeholder_is_forced_dry_run_and_inactive():
    placeholder = plan_repo.load_channels(FIXTURE_REPO)[1]
    assert placeholder["placeholder"] is True
    assert placeholder["dry_run"] is True   # forced on even if the file said false
    assert placeholder["active"] is False   # a placeholder never goes active
    assert placeholder["thread_id"] is None


def test_plan_repo_rejects_unknown_topic(tmp_path):
    (tmp_path / "manifest.json").write_text(json.dumps(
        {"format": "vpa-comms-plan", "version": 1, "plans": ["plans/x.json"]}))
    (tmp_path / "topics.json").write_text(json.dumps(
        {"format": "vpa-comms-topics", "version": 1, "topics": [{"id": "kiro-crew"}]}))
    (tmp_path / "plans").mkdir()
    (tmp_path / "plans" / "x.json").write_text(json.dumps(
        {"name": "X", "teams_link": "19:a@thread.v2", "streams": ["does-not-exist"]}))
    with pytest.raises(plan_repo.PlanRepoError):
        plan_repo.load_channels(tmp_path)


def test_plan_repo_missing_manifest(tmp_path):
    with pytest.raises(plan_repo.PlanRepoError):
        plan_repo.load_manifest(tmp_path)


def test_active_streams_uses_repo_when_configured(conn):
    assert _db.active_streams(conn) == _db.DEFAULT_STREAMS  # no repo configured yet
    set_setting(conn, _db.PLAN_REPO_PATH_KEY, str(FIXTURE_REPO))
    assert _db.active_streams(conn) == ("kiro-crew", "innovations")


def test_planner_loads_channels_from_repo(conn):
    # No DB channel rows exist, yet the planner sees the repo's channels.
    set_setting(conn, _db.PLAN_REPO_PATH_KEY, str(FIXTURE_REPO))
    active = planner.load_channels(conn, only_active=True)
    assert [c["name"] for c in active] == ["Product"]  # placeholder is inactive
    allc = planner.load_channels(conn, only_active=False)
    assert [c["name"] for c in allc] == ["Product", "Innovations (placeholder)"]


def test_catalog_validates_against_repo_topics(conn):
    set_setting(conn, _db.PLAN_REPO_PATH_KEY, str(FIXTURE_REPO))
    res = catalog.import_items(conn, [
        {"id": "a", "stream": "innovations", "title": "New topic item", "url": "https://x.example/a"},
        {"id": "b", "stream": "market-news", "title": "Old topic now gone", "url": "https://x.example/b"},
    ])
    assert res["added"] == 1  # 'innovations' accepted, 'market-news' rejected
    assert any("market-news" in e or "unknown stream" in e for e in res["errors"])


def test_no_repo_falls_back_to_db_channels(conn):
    # With no plan repo configured, the planner still reads DB channel rows.
    _channel(conn, "DB channel", streams=["kiro-crew"])
    names = [c["name"] for c in planner.load_channels(conn, only_active=False)]
    assert names == ["DB channel"]


def test_broken_repo_yields_no_channels_so_nothing_posts(conn, tmp_path):
    (tmp_path / "manifest.json").write_text("{ not json")
    set_setting(conn, _db.PLAN_REPO_PATH_KEY, str(tmp_path))
    assert planner.load_channels(conn, only_active=False) == []


def test_repo_mode_plan_and_dry_dispatch(conn):
    # Topics + the single active channel come entirely from the fixture plan repo.
    set_setting(conn, _db.PLAN_REPO_PATH_KEY, str(FIXTURE_REPO))
    catalog.import_items(conn, [
        {"id": "kc1", "stream": "kiro-crew", "kind": "confluence", "title": "KC news",
         "summary": "s", "how_it_works": "h", "url": "https://example.com/kc1", "priority": 100},
    ])
    now = paris(2026, 10, 4, 12)
    res = planner.build_plan(conn, dt.date(2026, 10, 5), 1, now=now)
    assert res["ok"] and res["deliveries"]
    assert all(p["channel"] == "Product" for p in res["deliveries"])
    first = conn.execute("SELECT * FROM deliveries ORDER BY planned_at LIMIT 1").fetchone()
    # repo channels are mirrored as shadow rows so the delivery foreign key holds; the
    # placeholder is mirrored but kept inactive. These rows are read-only in the UI.
    shadow = {r[0]: r[1] for r in conn.execute("SELECT name, active FROM channels")}
    assert shadow == {"Product": 1, "Innovations (placeholder)": 0}
    at = dt.datetime.fromisoformat(first["planned_at"].replace("Z", "+00:00")) + dt.timedelta(minutes=1)
    conn.execute("UPDATE messages SET status = 'approved' WHERE id = ?", (first["message_id"],))
    calls = []
    fake = lambda ch, s, b: calls.append(ch["name"]) or {"ok": True, "message_id": "m", "path": "x"}  # noqa
    # The Product plan has dry_run=true, so the post is rendered, never sent.
    counts = dispatcher.run_once(conn, at, post=fake)
    assert counts["dry"] == 1 and calls == []
