"""Microsoft sign-in for the app: one place that returns the Teams/Graph credential.

The app has its own sign-in store (its data dir, same capture code as the VSE:
``vendor.teams_auth.TeamsBearerProvider``). When it has no usable sign-in and
the Virtual Support Engineer app on this machine has one, that one is used:
same user, same tenant, so one browser sign-in serves both apps.
A token is never logged, stored elsewhere or returned by a route.
"""

from __future__ import annotations

import datetime as _dt
from pathlib import Path

from .db import DATA_DIR

VSE_DATA_DIR = Path.home() / ".kiro" / "crew" / "apps" / "virtual-support-engineer" / "data"


def _provider(path: Path):
    from .vendor.teams_auth import TeamsBearerProvider

    return TeamsBearerProvider(path)


def _saved_valid(path: Path) -> bool:
    try:
        cred = _provider(path)._load_saved()
    except Exception:
        return False
    if not cred:
        return False
    try:
        exp = _dt.datetime.fromisoformat(str(cred.get("expires_at")))
    except (TypeError, ValueError):
        return False
    return exp > _dt.datetime.now(_dt.timezone.utc).replace(tzinfo=None)


def source_dir() -> Path:
    """The store to use: the app's own, else the VSE's when only that one is valid."""
    if not _saved_valid(DATA_DIR) and _saved_valid(VSE_DATA_DIR):
        return VSE_DATA_DIR
    return DATA_DIR


def get_credential(*, interactive: bool = False) -> dict:
    """Credential dict {tokens: {graph, chatsvc, ...}, expires_at, source}. May raise."""
    if interactive:
        return _provider(DATA_DIR).get_credential(interactive=True)
    return _provider(source_dir()).get_credential()


def status() -> dict:
    """Sign-in state for the UI. Reads saved files only; never returns a token."""
    out = {}
    for name, path in (("own", DATA_DIR), ("vse", VSE_DATA_DIR)):
        try:
            cred = _provider(path)._load_saved()
        except Exception:
            cred = None
        tokens = (cred or {}).get("tokens") or {}
        out[name] = {"signed_in": bool(cred), "valid": _saved_valid(path),
                     "expires_at": (cred or {}).get("expires_at"),
                     "has_graph": bool(tokens.get("graph")),
                     "has_chatsvc": bool(tokens.get("chatsvc"))}
    out["using"] = "vse" if source_dir() == VSE_DATA_DIR else "own"
    return out
