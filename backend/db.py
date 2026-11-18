"""SQLite storage for the Kiro Crew 'virtual-product-animator' app.

The database lives at ~/.kiro/crew/apps/virtual-product-animator/data/vpa.db.
The data directory is owner-only (chmod 700): it holds the Teams sign-in.

Tables
- channels:   a Teams channel or chat the app publishes to, with its own
              agenda (slots), blackout windows and rhythm limits.
- items:      the content catalog (a deck, a Confluence page, a vendor blog...).
- messages:   one announcement written for one item. A human approves it.
- deliveries: one message planned into one channel at one time. Several
              deliveries may share one message (one news, several channels).
- events:     an audit trail (planned, approved, posted, failed, uploaded...).
- settings:   key/value app settings (SharePoint folder, sign-in source...).
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

APP_NAME = "virtual-product-animator"
DATA_DIR = Path(os.path.expanduser(f"~/.kiro/crew/apps/{APP_NAME}/data"))
DB_PATH = DATA_DIR / "vpa.db"
# Local copy of every content package before (or instead of, in dry run) upload.
STAGING_DIR = DATA_DIR / "staging"

# Topics ("streams") are NOT hardcoded anymore: they come from the external
# communication-plan repo (see backend/plan_repo.py). DEFAULT_STREAMS is only a
# fallback for an install that has no plan repo configured yet, so the app keeps
# working. STREAMS stays as an alias for that fallback for backward compatibility.
DEFAULT_STREAMS = ("kiro-crew", "engineering-enablement", "market-news", "faq")
STREAMS = DEFAULT_STREAMS

# Setting key: absolute path to the checked-out communication-plan repo. A git URL
# seam is left for later (clone-on-demand) but not built here.
PLAN_REPO_PATH_KEY = "plan_repo_path"

SCHEMA = """
CREATE TABLE IF NOT EXISTS channels (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT CHECK(kind IN ('channel','chat')) NOT NULL DEFAULT 'channel',
    teams_link TEXT,
    team_id TEXT,
    thread_id TEXT,
    timezone TEXT NOT NULL DEFAULT 'Europe/Paris',
    slots TEXT,            -- JSON [{label, time "HH:MM", days [0..6], streams [..]}]
    blackouts TEXT,        -- JSON [{label, days [0..6], from "HH:MM", to "HH:MM"}]
    max_per_day INTEGER NOT NULL DEFAULT 2,
    max_per_week INTEGER NOT NULL DEFAULT 8,
    min_gap_hours REAL NOT NULL DEFAULT 3,
    streams TEXT,          -- JSON list of streams this channel accepts
    dry_run INTEGER NOT NULL DEFAULT 1,
    active INTEGER NOT NULL DEFAULT 1,
    disclosure TEXT,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY,
    slug TEXT UNIQUE NOT NULL,
    stream TEXT NOT NULL,
    series TEXT,            -- optional thread slug for ordered content delivery
    kind TEXT NOT NULL,     -- presentation | confluence | vendor-blog | video | other
    title TEXT NOT NULL,
    summary TEXT,
    how_it_works TEXT,
    url TEXT,               -- public link used in messages (NULL until published)
    local TEXT,             -- JSON {html, pptx, video, json}
    item_date TEXT,
    kiro_crew INTEGER DEFAULT 0,
    personal_space INTEGER DEFAULT 0,
    priority INTEGER DEFAULT 50,
    make_video INTEGER DEFAULT 0,
    poc INTEGER DEFAULT 0,  -- a home-made app at v0.1.0: every message says it is a proof of concept
    channels TEXT,          -- JSON list of channel ids this item may go to; NULL = every channel
    notes TEXT,
    status TEXT CHECK(status IN ('new','ready','retired')) DEFAULT 'new',
    package TEXT,           -- JSON {folder, files:[{name, web_url, staged}], dry_run, at}
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    item_id INTEGER REFERENCES items(id),
    headline TEXT NOT NULL,
    body TEXT NOT NULL,     -- Markdown subset (see teams_post.markdown_to_html)
    status TEXT CHECK(status IN ('draft','approved','rejected')) DEFAULT 'draft',
    reviewer TEXT,
    review_note TEXT,
    approved_at TEXT,
    created_at TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY,
    message_id INTEGER REFERENCES messages(id),
    channel_id INTEGER REFERENCES channels(id),
    planned_at TEXT NOT NULL,     -- UTC ISO
    slot_label TEXT,
    plan_id TEXT,
    status TEXT CHECK(status IN ('planned','posted','dry-posted','failed','skipped','cancelled'))
        DEFAULT 'planned',
    posted_at TEXT,
    posted_message_id TEXT,
    error TEXT,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    kind TEXT,
    ref TEXT,
    payload TEXT,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE INDEX IF NOT EXISTS idx_deliveries_due ON deliveries(status, planned_at);
CREATE INDEX IF NOT EXISTS idx_deliveries_channel ON deliveries(channel_id, planned_at);
"""

_MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("items", "poc", "INTEGER DEFAULT 0"),
    ("items", "series", "TEXT"),
)


def _ensure_data_dir(data_dir: Path = DATA_DIR) -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(data_dir, 0o700)
    return data_dir


def get_db(db_path: Path | str | None = None) -> sqlite3.Connection:
    """Open a connection with Row access and foreign keys on. Tests pass a temp path."""
    path = Path(db_path) if db_path is not None else DB_PATH
    if db_path is None:
        _ensure_data_dir()
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(db_path: Path | str | None = None) -> None:
    conn = get_db(db_path)
    try:
        conn.executescript(SCHEMA)
        for table, column, ctype in _MIGRATIONS:
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            if column not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ctype}")
        conn.commit()
    finally:
        conn.close()


def get_setting(conn: sqlite3.Connection, key: str, default=None):
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if row is None:
        return default
    try:
        return json.loads(row["value"])
    except (TypeError, ValueError):
        return row["value"]


def set_setting(conn: sqlite3.Connection, key: str, value) -> None:
    conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                 (key, json.dumps(value)))


def log_event(conn: sqlite3.Connection, kind: str, ref: str, payload: dict | None = None) -> None:
    from .util import now_iso

    conn.execute("INSERT INTO events (kind, ref, payload, created_at) VALUES (?, ?, ?, ?)",
                 (kind, str(ref), json.dumps(payload or {}), now_iso()))


def plan_repo_path(conn: sqlite3.Connection) -> str:
    """The configured communication-plan repo path, or "" when none is set."""
    return str(get_setting(conn, PLAN_REPO_PATH_KEY, "") or "")


def saved_streams(conn: sqlite3.Connection) -> tuple[str, ...]:
    """Keep existing deployment topics available when bundled defaults change."""
    values = set()
    for row in conn.execute("SELECT DISTINCT stream FROM items WHERE stream IS NOT NULL"):
        if isinstance(row[0], str) and row[0]:
            values.add(row[0])
    for row in conn.execute("SELECT streams FROM channels WHERE streams IS NOT NULL"):
        try:
            streams = json.loads(row[0])
        except (ValueError, TypeError):
            continue
        if isinstance(streams, list):
            values.update(value for value in streams if isinstance(value, str) and value)
    return tuple(sorted(values))


def active_streams(conn: sqlite3.Connection) -> tuple[str, ...]:
    """The topics VPA may use: from the plan repo when one is configured, else the
    DEFAULT_STREAMS fallback. A broken plan repo falls back too (its error surfaces in
    the overview), so validation never crashes on a bad topics.json."""
    from . import plan_repo

    root = plan_repo.resolve_root(plan_repo_path(conn))
    if root is None:
        return tuple(dict.fromkeys((*DEFAULT_STREAMS, *saved_streams(conn))))
    try:
        return plan_repo.topic_ids(root)
    except plan_repo.PlanRepoError:
        return DEFAULT_STREAMS
