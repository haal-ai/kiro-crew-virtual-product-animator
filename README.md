# Virtual Product Animator (Kiro Crew app)

> **v0.1.0 proof of concept.** It needs more work before it can be deployed and maintained.

Publishes short AI news to Microsoft Teams channels and chats. It never reads a channel.

- **Communication plan lives OUTSIDE the code.** Where VPA posts (Teams channels/chats,
  schedules, blackouts, limits, dry-run) and the topic ("stream") list it may carry are
  **not in this repo** — they live in a separate, versioned **communication-plan repo**
  (see "Communication-plan repo" below). The code no longer hardcodes any channel or topic.
- **Content**: a catalog of decks, Confluence pages and vendor blogs, tagged by topic.
  Topics come from the plan repo (seeded with `kiro-crew`, `engineering-enablement`, `market-news`,
  `faq`, plus `trainings` and `innovations`).
- **Agenda**: each plan has its own slots, blackout windows (Friday afternoon and the
  weekend by default), max posts per day and per 7 days, and a minimum gap between posts.
- **Review**: a human approves every message. An unapproved message is skipped once it is 2 hours late.
- **Publishing**: decks go to `<SharePoint folder>/<YYYY-MM-DD>-<name>/` as PPTX plus HTML
  (a narrated PPTX is rendered when missing), with a video only on request. The deck JSON is never copied.
- **Plumbing**: Teams sign-in, Graph posting with the chatsvc fallback, and SharePoint come
  from the Virtual Support Engineer. The app reuses the VSE sign-in when it has none of its own.

## Communication-plan repo

Set its local path in **Settings → Communication-plan repo**. The repo holds a
`manifest.json`, a `topics.json` (the topic list), and one file per channel/communication
plan under `plans/`. VPA reads it to learn where to post and what topics exist; it keeps
only **runtime state** (post history, counters, last-posted times, the content catalog,
approvals) in its own owner-only data store.

- When a plan repo is configured, channels are **read-only in the UI** — edit the plan
  files in the repo (and commit them) to change where VPA posts. Repo channels are mirrored
  into VPA's DB as shadow rows only so delivery history can hang off them.
- When **no** plan repo is configured, VPA uses built-in default topics and **does not post**;
  the Settings screen says so.
- A plan with a placeholder link, or no Teams link yet, is forced to dry-run and kept inactive.
- **No secrets** (tokens, Graph credentials, sign-in state) ever go in the plan repo.

Install: `kirocrew app install .`, then enable it in the dashboard (Apps). Tests: `python -m pytest tests -q`.

## Local configuration and release checks

Keep deployment-specific URLs, tenant identifiers, credentials, and personal paths outside this repository.
Use the app configuration or documented environment settings. Keep local configuration in an ignored file or in the host credential store.
Do not place access tokens or passwords in `app.json`, sample data, tests, screenshots, or generated reports.

Before installation, install the declared dependencies and run the repository tests and manifest validation.
Use Kiro Crew's normal app update command so the host preserves application data and reloads its backend safely.
Keep runtime `data/`, browser profiles, account databases, and generated evidence separate from source code.

The release process publishes reviewed file snapshots with independent distribution history.
Only `latest` and `next` are maintained release branches. Do not mirror development history or private configuration into a distribution repository.

## Private integration settings

Set `M365_TENANT_ID` before a new Microsoft sign-in. Or store the value as
`m365.tenant_id` in `~/.config/kiro-crew/private-integrations.json`. Set
`KIRO_CREW_PRIVATE_CONFIG` to use another private JSON file. An environment
value takes priority. Restart the app after a tenant change.

The app does not assume a tenant. Without this setting, a valid saved
credential remains available. A new acquisition or forced renewal stops
before opening Chrome or deleting a saved credential. Existing Microsoft
permissions and consent requirements still apply. Keep the private file
outside the repository and limit file access to its owner.

Set `PRESENTATION_THEME` to choose a Presentation Forge theme. The default is
`light`. The selected theme must be available in the installed Forge toolchain.

The bundled fallback topic uses the neutral name `engineering-enablement`.
External plan-repository topics and saved channel schedules remain deployment
data and are not renamed by this release.

## Content series and local catalog import

An optional `series` slug groups related catalog items. After a channel starts a series, the planner selects the oldest unused eligible part before returning to normal stream rotation. Channel rules, permitted streams, blackouts, rhythm limits, and human message approval still apply. Database setup adds the optional column to older databases without replacing jobs, messages, deliveries, or account state.

Use `python3 scripts/add_item.py item.json` to import catalog objects, a list, or an object with an `items` list. Use `-` to read JSON from standard input. This is an explicit local catalog write; it does not post a Teams message. Re-import preserves an existing item's publication status, package, and published link. Keep real content and local import files outside source Git.

The optional writer uses the item facts to state the intended audience, the news, the exact content link, and how it works. It may adapt the language for technical or business readers. It must not invent facts. Its result remains subject to human review.
