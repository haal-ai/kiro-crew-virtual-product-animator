---
inclusion: always
---

# Technology — virtual-product-animator

> Orientation summary; verify facts against `app.json`, `scripts/install.sh`,
> `backend/vendor/requirements-teams-auth.txt` and the source. Facts are **declared**, not tested here.

## Stack

- **App:** `virtual-product-animator` ("Virtual Product Animator"), version `0.1.0`, author `maintainer`.
  No license key in `app.json`.
- **Backend:** Python, in-process external-app style. Hooks under `backend.hooks`:
  `routes = backend.routes:register_routes`, `on_startup` / `on_shutdown = backend.hooks:*`.
  Routes are relative to `/api/apps/virtual-product-animator`.
- **Background loop:** `backend/hooks.py` runs the dispatcher every `TICK_SECS = 60`.
- **UI:** `ui/index.mjs`, one page `/virtual-product-animator` ("Product Animator"), `icon.svg`.
- **Agent:** `agents/vpa-writer.json`: tools `thinking` only, no MCP servers; returns one JSON object.
- **Storage:** SQLite `vpa.db` (tables `channels`, `items`, `messages`, `deliveries`, `events`, `settings`).
- **Communication plan:** channels + topic list live in an EXTERNAL git repo (path in the
  `plan_repo_path` setting), loaded by `backend/plan_repo.py`. When set, channels are read-only
  in the UI and mirrored into `channels` as shadow rows; topics come from the repo's `topics.json`.
  `db.DEFAULT_STREAMS` is only a fallback for an install with no plan repo configured (which does not post).

## Key dependencies (declared in `backend/vendor/requirements-teams-auth.txt`)

- `playwright>=1.40,<2`: optional, imported lazily (Teams browser login via CDP / Chromium).
- `requests>=2.31,<3`: required by `teams_auth.py`.
- `websockets>=12,<16`: tooling only; not imported by `teams_auth.py`.
- `scripts/install.sh` (`setup.onInstall`) pip-installs this file; failure is only a warning.
  Chromium binaries are a separate manual step (`python -m playwright install chromium`).

## External services

- **Microsoft Teams / Graph:** posts new messages; chatsvc fallback (`backend/teams_post.py`).
- **SharePoint (Graph):** uploads; files over 4 MB use an upload session (5 MiB chunks, up to 250 MB).
- **Azure AD sign-in** via `backend/vendor/teams_auth.py` (browser capture). Reuses the VSE sign-in when needed.
- AI rewrite uses `ctx.spawn` and reads the result file from the host run folder
  (internal API pinned to Kiro Crew 0.9.0, per `backend/rewrite.py`).

## Permissions (from `app.json`)

- `network: true`, `storage: true`, `spawn: true`.
- `api`: `/api/apps/virtual-product-animator`, `/api/apps/virtual-product-animator/*`.

## Persistence

- Data dir `~/.kiro/crew/apps/virtual-product-animator/data/`, created by `install.sh`
  with `chmod 700` because it **holds the Teams sign-in** (tokens). Contains `vpa.db` and `staging/`.
  Token files are written `0600` by `teams_auth.py`. Treat as credentials; do not commit or echo.
- `data/` is git-ignored.

## Tests

- `tests/test_vpa.py` (single file). README command: `python -m pytest tests -q`. Not run for this document.
