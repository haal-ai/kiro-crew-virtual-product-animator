---
inclusion: always
---

# Structure — virtual-product-animator

> Orientation to the real layout. Checked 2026-10-05; updated 2026-10-21 for the comms-plan split.
> Remote: `organization`. Feature branch for the split: `feature/external-comms-plans`.

## Top-level layout

```
virtual-product-animator/
├─ app.json        # manifest: permissions, agent, backend hooks, page, onInstall
├─ README.md       # overview (incl. the communication-plan repo), install and test commands
├─ icon.svg        # page icon
├─ agents/         # vpa-writer.json (rewrite agent, no tools)
├─ backend/        # Python modules; vendor/ holds teams_auth.py + requirements
├─ knowledge/      # empty at check time
├─ scripts/        # install.sh (data dir chmod 700, pip install vendor requirements)
├─ tests/          # test_vpa.py + fixtures/plan-repo/ (small fixture comms-plan repo)
└─ ui/             # index.mjs (Product Animator page)
```

> The communication plan (channels + topics) is NOT in this repo. It lives in a separate
> git repo (see README → "Communication-plan repo"); its path is the `plan_repo_path` setting.

## Where to look

| Capability | Entry file |
|---|---|
| Route table (overview, settings, plan-repo, channels, items, messages, deliveries, plan, dispatch, events, Teams sign-in) | `backend/routes.py` → `register_routes` |
| Read the external communication-plan repo (topics + channels) | `backend/plan_repo.py` |
| Startup / shutdown, 60 s background loop | `backend/hooks.py` |
| Send due approved messages | `backend/dispatcher.py` |
| Build the communication plan; load channels (repo→shadow sync, else DB) | `backend/planner.py` |
| Slots, blackouts, rhythm limits (pure functions) | `backend/schedule.py` |
| Import content catalog JSON | `backend/catalog.py` |
| Write one announcement (house style) | `backend/compose.py` |
| AI rewrite by `vpa-writer` | `backend/rewrite.py` |
| Publish a package to SharePoint folder | `backend/content.py`, `backend/sharepoint.py` |
| Post to a Teams channel or chat | `backend/teams_post.py` → `post_message` |
| Parse a Teams channel / chat link | `backend/links.py` |
| Sign-in (own store, else VSE store) | `backend/auth.py`, `backend/vendor/teams_auth.py` |
| SQLite schema | `backend/db.py` |
| Page UI | `ui/index.mjs` |

## Conventions

- Every Teams write goes through `teams_post.post_message`. The app never reads a channel.
- Routes avoid names the gateway mounts itself (config, enable, disable, manifest, token, ...).
- `sharepoint.py` and `teams_post.py` are adapted copies of the VSE modules; keep them in step deliberately.
- `data/` is runtime state and is git-ignored.
