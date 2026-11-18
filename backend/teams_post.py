"""Post NEW messages to a Teams channel or chat for the 'virtual-product-animator' app.

Every Teams write of the app goes through ``post_message``. The app only
publishes: it never reads a channel, never replies in a thread.

Adapted from the Virtual Support Engineer's teams_post.py (same Markdown
subset, same token, same Graph-first / chatsvc-fallback order), but it starts a
new conversation instead of replying under a root message:

- channel: Graph ``POST /teams/{team}/channels/{thread}/messages`` (with subject)
- chat:    Graph ``POST /chats/{thread}/messages``
- fallback (Graph refused the token with 401/403 only, so nothing was posted):
  the internal Teams chatsvc ``POST .../conversations/{thread}/messages``.
  chatsvc is outside Microsoft's documented API and can change without notice.

The target is ALWAYS the channel row passed in. There is no default channel.
A token is never logged, stored or returned.
"""

from __future__ import annotations

import html
import logging
import re
import time
from typing import Any

logger = logging.getLogger(__name__)

GRAPH = "https://graph.microsoft.com/v1.0"
CHATSVC_URL = ("https://teams.microsoft.com/api/chatsvc/emea/v1/users/ME/"
               "conversations/{thread_id}/messages")
HTTP_TIMEOUT_SECS = 30
DEFAULT_DISCLOSURE = "Kiro Crew Product Animator (AI-assisted, reviewed by a human)"

_SAFE_ID = re.compile(r"^[A-Za-z0-9:@._=-]+$")


def _result(ok: bool, message_id: str | None = None, error: str | None = None, path: str = "") -> dict:
    return {"ok": ok, "message_id": message_id, "error": error, "path": path}


_LINK_RE = re.compile(r"https://[^\s<()]+[^\s<().,;:!?]")
_OL_RE = re.compile(r"^\s*(\d+)[.)]\s+(.*)$")
_UL_RE = re.compile(r"^\s*[-*\u2022]\s+(.*)$")


def _inline(escaped: str) -> str:
    """Inline markup on ALREADY-ESCAPED text: `code`, **bold**, https links."""
    parts = re.split(r"(`[^`\n]+`)", escaped)
    out = []
    for part in parts:
        if len(part) > 1 and part.startswith("`") and part.endswith("`"):
            out.append(f"<code>{part[1:-1]}</code>")
            continue
        part = re.sub(r"\*\*([^*\n]+)\*\*", r"<b>\1</b>", part)
        part = _LINK_RE.sub(lambda m: f'<a href="{m.group(0)}">{m.group(0)}</a>', part)
        out.append(part)
    return "".join(out)


def markdown_to_html(text: str) -> str:
    """The small Markdown subset the answer agent writes, as safe Teams HTML.

    Paragraphs, "1." numbered and "-" bullet lists, ``` code blocks, `code`,
    **bold** and https links. Everything is HTML-escaped FIRST, so no tag in the
    text survives; only the tags built here reach Teams.
    """
    lines = html.escape(str(text or "").replace("\r\n", "\n"), quote=True).split("\n")
    blocks: list[str] = []
    para: list[str] = []
    items: list[str] = []
    kind = ""

    def flush_para():
        if para:
            blocks.append("<p>" + "<br>".join(_inline(x) for x in para) + "</p>")
            para.clear()

    def flush_list():
        nonlocal kind
        if items:
            tag = "ol" if kind == "ol" else "ul"
            blocks.append(f"<{tag}>" + "".join(f"<li>{_inline(x)}</li>" for x in items) + f"</{tag}>")
            items.clear()
        kind = ""

    i = 0
    while i < len(lines):
        line = lines[i]
        if line.strip().startswith("```"):
            flush_para(); flush_list()
            code = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code.append(lines[i])
                i += 1
            blocks.append("<pre><code>" + "\n".join(code) + "</code></pre>")
            i += 1
            continue
        m_ol, m_ul = _OL_RE.match(line), _UL_RE.match(line)
        if m_ol or m_ul:
            flush_para()
            new_kind = "ol" if m_ol else "ul"
            if kind and kind != new_kind:
                flush_list()
            kind = new_kind
            items.append(m_ol.group(2) if m_ol else m_ul.group(1))
        elif not line.strip():
            flush_para(); flush_list()
        elif items and line.startswith(("  ", "\t")):
            items[-1] += "<br>" + line.strip()     # continuation of a list item
        else:
            flush_list()
            para.append(line.strip())
        i += 1
    flush_para(); flush_list()
    return "".join(blocks)


def to_html(text: str, disclosure: str | None) -> str:
    """The answer (Markdown subset) plus a final disclosure line (none when None), as safe HTML."""
    body = markdown_to_html(text.strip())
    if disclosure is not None:
        body += f"<p><i>-- {html.escape(disclosure.strip(), quote=True)}</i></p>"
    return body


def to_html(text: str, disclosure: str | None) -> str:
    """The message (Markdown subset) plus a final disclosure line, as safe HTML."""
    body = markdown_to_html(str(text or "").strip())
    if disclosure:
        body += f"<p><i>-- {html.escape(disclosure.strip(), quote=True)}</i></p>"
    return body


def _load_tokens() -> tuple[str | None, str | None]:
    """(graph_token, chatsvc_token); either may be None. May raise."""
    from .auth import get_credential

    tokens = (get_credential() or {}).get("tokens") or {}
    return tokens.get("graph") or None, tokens.get("chatsvc") or None


def _http_error(resp: Any) -> str:
    reason = str(getattr(resp, "reason", "") or "")[:80]
    return f"HTTP {resp.status_code}" + (f": {reason}" if reason else "")


def _post(url: str, token: str, payload: dict) -> tuple[Any, str | None]:
    import requests

    resp = requests.post(url, json=payload, timeout=HTTP_TIMEOUT_SECS,
                         headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    if resp.status_code not in (200, 201):
        return resp, _http_error(resp)
    return resp, None


def _graph(token: str, channel: dict, subject: str, body_html: str) -> dict:
    if channel["kind"] == "chat":
        url = f"{GRAPH}/chats/{channel['thread_id']}/messages"
        payload = {"body": {"contentType": "html",
                            "content": f"<p><b>{html.escape(subject)}</b></p>{body_html}" if subject else body_html}}
    else:
        url = f"{GRAPH}/teams/{channel['team_id']}/channels/{channel['thread_id']}/messages"
        payload = {"subject": subject[:250] or None, "body": {"contentType": "html", "content": body_html}}
    resp, err = _post(url, token, payload)
    if err:
        return _result(False, error=err, path="graph")
    try:
        mid = (resp.json() or {}).get("id")
    except Exception:
        mid = None
    return _result(True, message_id=str(mid) if mid else None, path="graph")


def _chatsvc(token: str, channel: dict, subject: str, body_html: str) -> dict:
    url = CHATSVC_URL.format(thread_id=channel["thread_id"])
    if channel["kind"] == "chat" and subject:
        body_html = f"<p><b>{html.escape(subject)}</b></p>{body_html}"
    payload = {"content": body_html, "messagetype": "RichText/Html", "contenttype": "text",
               "amsreferences": [], "clientmessageid": str(int(time.time() * 1000)),
               "properties": {"importance": "", "subject": subject[:250]}}
    resp, err = _post(url, token, payload)
    if err:
        return _result(False, error=err, path="chatsvc")
    mid = None
    try:
        data = resp.json() or {}
        mid = data.get("id") or data.get("OriginalArrivalTime")
    except Exception:
        pass
    return _result(True, message_id=str(mid) if mid else None, path="chatsvc")


def render(channel: dict, body: str, subject: str = "") -> str:
    """The HTML Teams receives (plus the subject as a bold first line when given:
    that is how a chat shows it, and how previews and dry runs show it)."""
    disclosure = channel.get("disclosure")
    out = to_html(body, DEFAULT_DISCLOSURE if disclosure is None else disclosure)
    return (f"<p><b>{html.escape(subject)}</b></p>" + out) if subject else out


def post_message(channel: dict, subject: str, body: str) -> dict:
    """Post `body` (Markdown subset) as a NEW message in `channel` (a dict with kind,
    team_id, thread_id, disclosure). Returns {ok, message_id, error, path}. Never raises."""
    try:
        kind = str(channel.get("kind") or "channel")
        thread_id = str(channel.get("thread_id") or "").strip()
        team_id = str(channel.get("team_id") or "").strip()
        if kind not in ("channel", "chat"):
            return _result(False, error="unknown channel kind")
        if not thread_id or not _SAFE_ID.match(thread_id):
            return _result(False, error="channel has no valid thread id")
        if kind == "channel" and (not team_id or not _SAFE_ID.match(team_id)):
            return _result(False, error="channel has no valid team id")
        if not str(body or "").strip():
            return _result(False, error="empty message")
        target = {"kind": kind, "thread_id": thread_id, "team_id": team_id}
        body_html = render(channel, body)
        subject = " ".join(str(subject or "").split())
        try:
            graph_token, chatsvc_token = _load_tokens()
        except Exception as exc:
            return _result(False, error=f"no Teams sign-in: {type(exc).__name__}")
        result = None
        if graph_token:
            result = _graph(graph_token, target, subject, body_html)
        refused = result is not None and not result["ok"] and str(result["error"]).startswith(("HTTP 401", "HTTP 403"))
        if (result is None or refused) and chatsvc_token:
            first = result["error"] if result else None
            result = _chatsvc(chatsvc_token, target, subject, body_html)
            if not result["ok"] and first:
                result["error"] = f"graph: {first}; chatsvc: {result['error']}"
        if result is None:
            return _result(False, error="no Teams token available: sign in first")
        log = logger.info if result["ok"] else logger.warning
        log("Teams post via %s: %s", result["path"], "ok" if result["ok"] else result["error"])
        return result
    except Exception as exc:
        logger.warning("Teams post failed: %s", type(exc).__name__)
        return _result(False, error=f"post failed: {type(exc).__name__}")
