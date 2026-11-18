"""Write one announcement for one catalog item.

House style (for engineers, not marketing): three short parts.
1. The news, in one or two sentences.
2. Where to look to check it: one link that opens in a browser with the
   normal company sign-in only (a deck on SharePoint, a Confluence page,
   a public vendor blog).
3. How it works, in one or two technical sentences.

The body is the Markdown subset ``teams_post.markdown_to_html`` renders.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

MAX_HEADLINE = 120
MAX_BODY = 1500

STREAM_TAGS = {
    "kiro-crew": "Kiro Crew",
    "engineering-enablement": "Engineering",
    "market-news": "AI market news",
    "faq": "Kiro Crew FAQ",
    "innovations": "Innovation",
    "trainings": "Training",
    "applications": "Kiro Crew app",
    "practice": "Try it",
}

# Words the reviewer would strike anyway: hype, not information.
_HYPE = re.compile(r"\b(revolutionary|game[- ]changer|groundbreaking|amazing|incredible|"
                   r"cutting[- ]edge|best[- ]in[- ]class|unleash)\b", re.I)

DO_NOT_POST = re.compile(r"do not post", re.I)

# Every app we built is a v0.1.0 proof of concept; a message about one says so in one line.
POC_LINE = "**Status:** v0.1.0 proof of concept. It needs more work before it can be deployed and maintained."


def link_label(url: str, kind: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if host.endswith(".sharepoint.com"):
        return "Open the deck (PowerPoint for the web)" if kind == "presentation" else "Open on SharePoint"
    if host.endswith("atlassian.net"):
        return "Read the Confluence page"
    if kind == "video":
        return "Watch the video"
    return f"Read it on {host.removeprefix('www.')}" if host else "Open it"


def publishable(item: dict) -> tuple[bool, str]:
    """Whether a message can be planned for this item now, and why not."""
    if item.get("status") == "retired":
        return False, "retired"
    if DO_NOT_POST.search(item.get("notes") or ""):
        return False, "marked do not post"
    if item.get("personal_space"):
        return False, "page is in a personal Confluence space"
    if item.get("url"):
        return True, ""
    local = item.get("local") or {}
    if any(local.get(k) for k in ("pptx", "html", "json", "video")):
        return True, "will be published to SharePoint first"
    return False, "no link and no local file to publish"


def _sentence(text: str, limit: int) -> str:
    """At most `limit` characters, cut after a full sentence; a word cut gets an ellipsis."""
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    head = text[:limit + 1]
    end = max(head.rfind(". "), head.rfind(".\n"))
    if end >= limit // 3:
        return head[:end + 1]
    return head[:limit].rsplit(" ", 1)[0].rstrip(",;:") + "\u2026"


def headline_for(item: dict) -> str:
    """'<stream tag>: <title>', without a stutter when the title already names it."""
    title = _sentence(item.get("title") or "News", MAX_HEADLINE).rstrip(".")
    tag = STREAM_TAGS.get(item.get("stream") or "", "AI news")
    words = {tag.lower(), tag.split()[0].lower(), "faq"}
    if any(title.lower().startswith(w) for w in words):
        return title
    return f"{tag}: {title}"


def compose(item: dict, url: str | None = None) -> dict:
    """{headline, body} for an item. `url` overrides item['url'] (fresh SharePoint link).
    The headline is the post subject (channel) or its first bold line (chat), so the
    body does not repeat it."""
    url = url or item.get("url") or ""
    headline = headline_for(item)
    news = _sentence(item.get("summary") or "", 320)
    how = _sentence(item.get("how_it_works") or "", 360)
    parts = [news]
    if url:
        parts.append(f"**Check it:** {link_label(url, item.get('kind') or '')}: {url}")
    else:
        parts.append("**Check it:** link added when the content is published.")
    if how:
        parts.append(f"**How it works:** {how}")
    if item.get("poc"):
        parts.append(POC_LINE)
    body = "\n\n".join(p for p in parts if p)
    return {"headline": headline, "body": body}


def lint(headline: str, body: str, item: dict | None = None) -> list[str]:
    """Warnings a reviewer sees next to the draft. Never blocks."""
    out = []
    if item and item.get("poc") and "proof of concept" not in body.lower():
        out.append("this is a v0.1.0 app: add the proof-of-concept status line")
    if len(headline) > MAX_HEADLINE:
        out.append(f"headline is {len(headline)} characters (aim for {MAX_HEADLINE} or fewer)")
    if len(body) > MAX_BODY:
        out.append(f"body is {len(body)} characters (aim for {MAX_BODY} or fewer)")
    if "https://" not in body:
        out.append("no link: every message must point at something to read or watch")
    if _HYPE.search(body):
        out.append("contains marketing words; engineers want the facts")
    if "Check it" not in body:
        out.append("no 'Check it' part")
    if "How it works" not in body:
        out.append("no 'How it works' part")
    return out
