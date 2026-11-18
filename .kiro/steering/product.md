---
inclusion: always
---

# Product — virtual-product-animator (Virtual Product Animator app)

> Orientation summary. Authoritative detail lives in `README.md` and `app.json`.
> Written 2026-10-05 from commit `ff3bdcb` plus **uncommitted** changes on `master`.

## What it is

A Kiro Crew app. It **publishes** short AI news to Microsoft Teams channels and chats.
It never reads a channel and never replies in a thread. It also publishes decks to a
shared SharePoint folder.

## Who uses it

- **A product owner / communicator** who plans, reviews and approves news posts for
  engineering audiences (inferred from README and `agents/vpa-writer.json`).
- **Engineers** who read the posts in Teams.

## Major capability areas

- **Content catalog:** import decks, Confluence pages and vendor blogs (JSON) in four
  streams: `kiro-crew`, `engineering-enablement`, `market-news`, `faq`.
- **Agenda:** per channel: time slots, blackout windows (Friday afternoon and the
  weekend by default), max posts per day and per 7 days, a minimum gap between posts.
- **Plan:** builds which item goes to which channel and when (`backend/planner.py`).
- **Compose and rewrite:** writes a three-part message (news, "Check it" link, "How it
  works"); an optional AI rewrite by the `vpa-writer` agent (no tools). The result stays a draft.
- **Review:** a human approves every message. An unapproved message is skipped once it is 2 hours late.
- **Dispatch:** a background loop sends due, approved messages every 60 s.
- **SharePoint publishing:** decks go to `<folder>/<YYYY-MM-DD>-<name>/` as PPTX plus HTML;
  video only on request. The deck JSON is never copied.

## Dependency on Virtual Support Engineer

- Teams sign-in, Graph posting (with chatsvc fallback) and SharePoint code are adapted
  from VSE. When this app has no sign-in of its own, it uses the VSE sign-in
  (`backend/auth.py` reads the VSE data dir). VSE is a soft runtime dependency.

## Status

- **v0.1.0 proof of concept** (from `app.json`): needs more work before it can be
  deployed and maintained.
- Young repo: 4 commits. Uncommitted work exists in 11 files (see structure.md).
- `app.json` declares no `defaultEnabled` and no `platform` key.
