"""Parse the link Teams copies for a channel or a chat into an address.

Accepted (all on https://teams.microsoft.com):
- channel   /l/channel/<19:...@thread.tacv2>/<name>?groupId=<team GUID>   ("Get link to channel")
- message   /l/message/<19:...@thread.tacv2>/<id>?groupId=<GUID>...        (a channel post link)
- chat      /l/chat/<19:...@thread.v2 | ...@unq.gbl.spaces>/conversations   (group chat link)
- message   /l/message/<19:...@thread.v2>/<id>?...                          (a chat message link)
A raw chat id (19:...@thread.v2) is accepted too.
Returns {"kind", "team_id", "thread_id", "name"}; raises ValueError saying what is wrong.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qs, unquote, urlsplit

TEAMS_HOSTS = ("teams.microsoft.com", "teams.cloud.microsoft")
_GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_CHANNEL_ID = re.compile(r"^19:[^\s/@]+@thread\.(?:tacv2|skype)$")
_CHAT_ID = re.compile(r"^19:[^\s/@]+@(?:thread\.v2|unq\.gbl\.spaces)$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def _name(text: str, fallback: str) -> str:
    text = " ".join(unquote(text or "").split())
    return (text[:200] if text and not _CONTROL.search(text) else "") or fallback


def parse_teams_link(url) -> dict:
    if not isinstance(url, str) or not url.strip():
        raise ValueError("the Teams link is empty")
    text = url.strip()
    if len(text) > 3000:
        raise ValueError("the Teams link is too long")
    if _CHAT_ID.match(text):
        return {"kind": "chat", "team_id": None, "thread_id": text, "name": "Teams chat"}
    parts = urlsplit(text)
    if parts.scheme != "https" or (parts.hostname or "").lower() not in TEAMS_HOSTS:
        raise ValueError("not a Teams link: it must start with https://teams.microsoft.com/l/")
    seg = [s for s in parts.path.split("/") if s]
    if len(seg) < 3 or seg[0] != "l" or seg[1] not in ("channel", "chat", "message"):
        raise ValueError("not a channel or chat link: use 'Get link to channel' or copy the chat link")
    thread = unquote(seg[2]).strip()
    query = parse_qs(parts.query)
    group = ((query.get("groupId") or [""])[0]).strip()
    if _CHANNEL_ID.match(thread):
        if not group:
            raise ValueError("the channel link has no groupId (the team id); copy it with 'Get link to channel'")
        if not _GUID.match(group):
            raise ValueError("the link's groupId is not a team id (expected a GUID)")
        label = seg[3] if seg[1] == "channel" and len(seg) > 3 else (query.get("channelName") or [""])[0]
        return {"kind": "channel", "team_id": group, "thread_id": thread, "name": _name(label, "Teams channel")}
    if _CHAT_ID.match(thread):
        topic = (query.get("topicName") or [""])[0]
        return {"kind": "chat", "team_id": None, "thread_id": thread, "name": _name(topic, "Teams chat")}
    raise ValueError("the link has no valid channel or chat id (19:...@thread.tacv2 or 19:...@thread.v2)")
