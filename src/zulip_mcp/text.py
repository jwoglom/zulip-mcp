"""Zulip Markdown -> short readable text, and links back into Zulip."""

from __future__ import annotations

import re
import urllib.parse

RESOLVED = "✔ "
_MENTION = re.compile(r"@(_?)\*\*([^*|]+)(?:\|\d+)?\*\*")
_GROUP = re.compile(r"@(_?)\*([^*\n]+)\*")
_CHANNEL = re.compile(r"#\*\*([^*]+)\*\*")
_UPLOAD = re.compile(r"!?\[([^\]]*)\]\((?:https?://[^)\s]*)?/?user_uploads/[^)]*\)")
_QUOTE = re.compile(r"^(`{3,}|~{3,})\s*quote\s*\n(.*?)(?:^\1\s*$|\Z)", re.S | re.M)
_QUOTE_CHARS = 80


def readable(content: str) -> str:
    def quote(m: re.Match) -> str:
        body = " ".join(m.group(2).split())
        return "> " + (body if len(body) <= _QUOTE_CHARS else body[: _QUOTE_CHARS - 1] + "…") + "\n"

    s = _QUOTE.sub(quote, content or "")
    s = _MENTION.sub(r"@\2", s)
    s = _GROUP.sub(r"@\2", s)
    s = _CHANNEL.sub(r"#\1", s)
    s = _UPLOAD.sub(lambda m: f"[file: {m.group(1) or 'upload'}]", s)
    return s.strip()


def clip(s: str, max_chars: int) -> str:
    return s if len(s) <= max_chars else s[: max_chars - 1] + "…"


# Zulip's own URL encoding (zerver/lib/url_encoding.py).
def _hash_encode(s: str) -> str:
    return "".join({"%": ".", "(": ".28", ")": ".29", ".": ".2E"}.get(c, c) for c in urllib.parse.quote(s, safe=""))


def topic_link(site: str, channel_id: int, channel: str, topic: str, near: int | None = None) -> str:
    url = f"{site}/#narrow/channel/{channel_id}-{_hash_encode(channel.replace(' ', '-'))}/topic/{_hash_encode(topic)}"
    return f"{url}/near/{near}" if near else url


def dm_link(site: str, user_ids: list[int], near: int) -> str:
    ids = ",".join(str(i) for i in sorted(user_ids))
    return f"{site}/#narrow/dm/{ids}{'-group' if len(user_ids) >= 3 else ''}/near/{near}"


def message_id_from(ref: str) -> int:
    """A message ID, or a Zulip link that points at a message."""
    s = str(ref).strip()
    if s.isdigit():
        return int(s)
    m = re.search(r"#narrow/.*/(?:near|with)/(\d+)", s)
    if not m:
        raise ValueError("message: expected a message ID or a Zulip link ending in /near/<id> or /with/<id>")
    return int(m.group(1))
