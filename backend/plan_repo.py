"""Read the external communication-plan repo.

The communication plan — WHERE VPA posts (Teams channels/chats) and WHAT topics it
may carry — lives in its OWN git repo, so it is versioned and not tied to one PC. This
module is the only place that knows the repo's file format. It is pure and synchronous:
async route handlers must call it through ``asyncio.to_thread`` with their own timeout.

Repo layout (see the repo's README):
    manifest.json   {format, version, topics_file, plans_dir, plans: [<path>...]}
    topics.json     {topics: [{id, label, color, notes}]}
    plans/<x>.json  {format, version, name, kind, teams_link, timezone, slots,
                     blackouts, max_per_day, max_per_week, min_gap_hours, streams,
                     dry_run, active, disclosure}

Nothing secret lives in the repo: no tokens, no Graph credentials, no sign-in state.
This module reads config only; it never writes the repo and never touches the live DB.
"""

from __future__ import annotations

import json
from pathlib import Path

from .links import parse_teams_link

MANIFEST = "manifest.json"
# Used only when no plan repo is configured, to keep an un-migrated install working.
DEFAULT_TOPICS = ("kiro-crew", "engineering-enablement", "market-news", "faq")


class PlanRepoError(ValueError):
    """The configured plan repo is missing, malformed, or inconsistent."""


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise PlanRepoError(f"missing file: {path}")
    except (ValueError, UnicodeDecodeError) as exc:
        raise PlanRepoError(f"{path.name} is not valid JSON: {exc}")
    if not isinstance(data, dict):
        raise PlanRepoError(f"{path.name} must be a JSON object")
    return data


def resolve_root(plan_repo_path: str | None) -> Path | None:
    """The repo root as a Path, or None when no path is configured."""
    if not plan_repo_path or not str(plan_repo_path).strip():
        return None
    return Path(str(plan_repo_path).strip()).expanduser()


def load_manifest(root: Path) -> dict:
    manifest = _read_json(root / MANIFEST)
    if manifest.get("format") != "vpa-comms-plan":
        raise PlanRepoError("manifest.json: 'format' must be 'vpa-comms-plan'")
    if not isinstance(manifest.get("plans"), list):
        raise PlanRepoError("manifest.json: 'plans' must be a list of plan file paths")
    return manifest


def load_topics(root: Path, manifest: dict | None = None) -> list[dict]:
    manifest = manifest or load_manifest(root)
    data = _read_json(root / str(manifest.get("topics_file") or "topics.json"))
    topics = data.get("topics")
    if not isinstance(topics, list) or not topics:
        raise PlanRepoError("topics.json: 'topics' must be a non-empty list")
    out = []
    seen = set()
    for n, t in enumerate(topics):
        if not isinstance(t, dict):
            raise PlanRepoError(f"topics.json: topic {n} must be an object")
        tid = str(t.get("id") or "").strip()
        if not tid:
            raise PlanRepoError(f"topics.json: topic {n} has no 'id'")
        if tid in seen:
            raise PlanRepoError(f"topics.json: duplicate topic id {tid!r}")
        seen.add(tid)
        out.append({"id": tid, "label": str(t.get("label") or tid),
                    "color": str(t.get("color") or "muted"), "notes": str(t.get("notes") or "")})
    return out


def topic_ids(root: Path, manifest: dict | None = None) -> tuple[str, ...]:
    return tuple(t["id"] for t in load_topics(root, manifest))


def _channel_from_plan(raw: dict, source: str, valid_topics: set[str]) -> dict:
    from . import schedule  # local import: schedule has no plan_repo dependency

    if raw.get("format") not in (None, "vpa-comms-channel"):
        raise PlanRepoError(f"{source}: 'format' must be 'vpa-comms-channel'")
    name = " ".join(str(raw.get("name") or "").split())[:120] or "Unnamed channel"
    link = str(raw.get("teams_link") or "").strip()
    placeholder = link.upper().startswith("PLACEHOLDER")
    team_id = thread_id = None
    kind = str(raw.get("kind") or "channel")
    if link and not placeholder:
        addr = parse_teams_link(link)  # raises ValueError for a bad link
        kind, team_id, thread_id = addr["kind"], addr["team_id"], addr["thread_id"]
    streams = [s for s in (raw.get("streams") or []) if isinstance(s, str)]
    unknown = [s for s in streams if s not in valid_topics]
    if unknown:
        raise PlanRepoError(f"{source}: unknown topic(s) {unknown} (not in topics.json)")
    slots = schedule.validate_slots(raw.get("slots"))
    blackouts = schedule.validate_blackouts(raw.get("blackouts"))
    return {
        "source": source,
        "name": name,
        "kind": kind if kind in ("channel", "chat") else "channel",
        "teams_link": link or None,
        "team_id": team_id,
        "thread_id": thread_id,
        "timezone": str(raw.get("timezone") or "Europe/Paris"),
        "slots": slots,
        "blackouts": blackouts,
        "max_per_day": int(raw.get("max_per_day") or 0),
        "max_per_week": int(raw.get("max_per_week") or 0),
        "min_gap_hours": float(raw.get("min_gap_hours") or 0),
        "streams": streams,
        # A plan with no real link (placeholder) is forced to dry-run so nothing posts.
        "dry_run": bool(raw.get("dry_run", True)) or placeholder or not thread_id,
        "active": bool(raw.get("active", True)) and not placeholder,
        "disclosure": (str(raw["disclosure"])[:200] if raw.get("disclosure") else None),
        "placeholder": placeholder,
    }


def load_channels(root: Path, manifest: dict | None = None) -> list[dict]:
    """Every channel/communication plan listed in the manifest, as channel dicts shaped
    like the planner expects (team_id/thread_id derived from teams_link).

    Each dict gets a synthetic integer ``id`` (1-based, in manifest order) so the rest of
    the app, which keys channels by id, keeps working without a DB row. A ``source`` field
    carries the plan file path for messages.
    """
    manifest = manifest or load_manifest(root)
    valid = set(topic_ids(root, manifest))
    out = []
    for n, rel in enumerate(manifest["plans"], start=1):
        path = root / str(rel)
        raw = _read_json(path)
        chan = _channel_from_plan(raw, str(rel), valid)
        chan["id"] = n
        out.append(chan)
    return out


def summary(root: Path) -> dict:
    """A quick, non-throwing health read for the overview/settings screen."""
    try:
        manifest = load_manifest(root)
        topics = load_topics(root, manifest)
        channels = load_channels(root, manifest)
    except PlanRepoError as exc:
        return {"ok": False, "root": str(root), "error": str(exc)}
    return {
        "ok": True,
        "root": str(root),
        "topics": [t["id"] for t in topics],
        "channels": [{"id": c["id"], "name": c["name"], "kind": c["kind"], "active": c["active"],
                      "dry_run": c["dry_run"], "placeholder": c["placeholder"], "streams": c["streams"]}
                     for c in channels],
        "placeholders": [c["name"] for c in channels if c["placeholder"]],
    }
