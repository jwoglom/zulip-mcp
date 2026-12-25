"""Tool logic. Every method returns a JSON-able dict or raises ToolFailure.

Nothing is cached but names: each answer is read from Zulip when it is asked
for. One narrow covers every public channel and another covers private
channels and DMs, so "what's new anywhere since X" takes two requests however
many channels there are.
"""

from __future__ import annotations

import asyncio
import collections
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from .cursor import Cursor, iso, parse_cursor
from .directory import Directory
from .text import RESOLVED, clip, dm_link, message_id_from, readable, topic_link
from .watches import Watches
from .zulipapi import ReadOnlyZulip, ZulipError

PAGE = 1000          # Zulip asks clients to stay at or under this
MAX_SCAN = 5000      # per narrow
MAX_MESSAGES = 200   # returned by one call
# Message IDs are handed out before the message is committed, so for a moment a
# lower ID can appear after a higher one. A watch doesn't move past messages this fresh.
SETTLE_SECONDS = 5
PUBLIC = {"operator": "channels", "operand": "public"}
NOT_PUBLIC = {**PUBLIC, "negated": True}
_WATCH_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")


class ToolFailure(Exception):
    pass


def _clip_int(v: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, int(v)))


def _is(operand: str, negated: bool = False) -> dict:
    return {"operator": "is", "operand": operand, **({"negated": True} if negated else {})}


def _mention(msg: dict) -> str | None:
    flags = set(msg.get("flags") or [])
    if "mentioned" in flags:
        return "direct"
    if flags & {"stream_wildcard_mentioned", "topic_wildcard_mentioned", "wildcard_mentioned"}:
        return "everyone"
    return None


def _is_dm(msg: dict) -> bool:
    return msg["type"] != "stream"


@dataclass
class Selection:
    narrows: list[list[dict]]
    keep: Callable[[dict], bool]
    label: str


@dataclass
class Found:
    messages: list[dict]     # selected, oldest first
    next_after: int | None   # newest ID looked at; None when there was nothing
    more: bool               # newer messages exist past next_after
    history_limited: bool = False


class Tools:
    def __init__(self, zulip: ReadOnlyZulip, directory: Directory, watches: Watches, site: str):
        self.zulip = zulip
        self.d = directory
        self.watches = watches
        self.site = site.rstrip("/")
        self.started = time.time()
        self._watch_lock = asyncio.Lock()

    # ----------------------------------------------------------- fetching
    async def _page(self, narrow: list[dict], *, before: int = 0, after: int = 0, include_anchor: bool = False,
                    **anchor: Any) -> dict:
        if self.d.public_only and PUBLIC not in narrow:
            narrow = [*narrow, PUBLIC]
        return await self.zulip.get("/messages", narrow=narrow, num_before=before, num_after=after,
                                    include_anchor=include_anchor, apply_markdown=False, client_gravatar=True, **anchor)

    async def _forward(self, narrow: list[dict], after: Cursor, before: Cursor | None, limit: int,
                       newest_time: float | None = None) -> tuple[list[dict], bool, bool]:
        """Oldest first from a cursor. Returns (messages, more exist, history was cut by the plan)."""
        out: list[dict] = []
        at, limited = after, False
        while True:
            want = min(PAGE, limit - len(out))
            data = await self._page(narrow, after=want, include_anchor=at.message_id is None, **at.anchor())
            limited |= bool(data.get("history_limited"))
            # When nothing is that recent, a date anchor lands on an older message; drop it.
            fresh = [m for m in data["messages"] if after.is_before(m)]
            got = [m for m in fresh if (before is None or before.is_after(m))
                   and (newest_time is None or m["timestamp"] <= newest_time)]
            room = limit - len(out)
            out += got[:room]
            if len(got) > room:
                return out, True, limited
            if not fresh or len(got) < len(fresh) or data.get("found_newest"):
                return out, False, limited
            if len(out) >= limit:
                return out, True, limited
            at = Cursor(message_id=out[-1]["id"])

    async def _backward(self, narrow: list[dict], before: Cursor | None, limit: int,
                        after: Cursor | None = None) -> tuple[list[dict], bool]:
        """The newest `limit` messages, optionally up to a cursor, oldest first. Returns (messages, more_older)."""
        out: list[dict] = []
        at = before.anchor() if before else {"anchor": "newest"}
        by_time = before is None or before.message_id is None
        while True:
            want = min(PAGE, limit - len(out))
            data = await self._page(narrow, before=want, include_anchor=by_time, **at)
            page = [m for m in data["messages"] if before is None or before.is_after(m)]
            got = [m for m in page if after is None or after.is_before(m)]
            room = limit - len(out)
            out = got[-room:] + out
            if len(got) > room:
                return out, True
            if not page or len(got) < len(page) or data.get("found_oldest"):
                return out, False
            if len(out) >= limit:
                return out, True
            at, by_time = {"anchor": str(out[0]["id"])}, False

    async def _find(self, sel: Selection, after: Cursor, limit: int, newest_time: float | None = None) -> Found:
        parts = await asyncio.gather(*(self._forward(n, after, None, MAX_SCAN, newest_time) for n in sel.narrows))
        # If one part was cut short, stop every part there, so the next run picks up all of them.
        ends = [msgs[-1]["id"] for msgs, more, _ in parts if more]
        horizon = min(ends) if ends else None
        seen = {m["id"]: m for msgs, _, _ in parts for m in msgs if horizon is None or m["id"] <= horizon}
        ids = sorted(seen)
        cut = any(c for _, _, c in parts)
        kept = [seen[i] for i in ids if sel.keep(seen[i])]
        if len(kept) > limit:
            return Found(kept[:limit], kept[limit - 1]["id"], True, cut)
        return Found(kept, ids[-1] if ids else None, horizon is not None, cut)

    # ---------------------------------------------------------- selecting
    def _channel(self, ref: str | int) -> dict:
        try:
            return self.d.channel(ref)
        except ValueError as exc:
            raise ToolFailure(str(exc)) from None

    def _user(self, ref: str | int) -> dict:
        try:
            return self.d.user(ref)
        except ValueError as exc:
            raise ToolFailure(str(exc)) from None

    def _select(self, channels: list[str] | None, scope: str | None, include_dms: bool) -> Selection:
        if channels:
            chosen = {c["id"]: c for c in map(self._channel, channels)}
            if len(chosen) == 1:
                narrows = [[{"operator": "channel", "operand": next(iter(chosen))}]]
            else:
                narrows = [[n] for n, wanted in ((PUBLIC, any(not c["private"] for c in chosen.values())),
                                                 (NOT_PUBLIC, any(c["private"] for c in chosen.values()))) if wanted]
            return Selection(narrows, lambda m: m.get("stream_id") in chosen,
                             ", ".join(sorted("#" + c["name"] for c in chosen.values())))
        subscribed = {c["id"] for c in self.d.channels.values() if c["subscribed"]}
        if scope is None:
            scope = "subscribed" if subscribed else "all"
        if scope not in ("subscribed", "all"):
            raise ToolFailure("scope must be subscribed or all")
        dms = include_dms and not self.d.public_only
        private = any(c["private"] for c in self.d.channels.values()) and not self.d.public_only

        def keep(m: dict) -> bool:
            if _is_dm(m):
                return dms
            return scope == "all" or m["stream_id"] in subscribed
        return Selection([[PUBLIC]] + ([[NOT_PUBLIC]] if dms or private else []), keep,
                         ("every channel" if scope == "all" else "subscribed channels") + (" and DMs" if dms else ""))

    # ------------------------------------------------------------ shaping
    def _place(self, m: dict) -> dict:
        """Where a message is: channel and topic, or the people in the DM."""
        if _is_dm(m):
            people = [p for p in m["display_recipient"] if p["id"] != self.d.me["id"]] or m["display_recipient"]
            return {"dm": ", ".join(p["full_name"] for p in people),
                    "link": dm_link(self.site, [p["id"] for p in people], m["id"])}
        name = m["display_recipient"]
        return {"channel": name, "topic": m["subject"],
                "link": topic_link(self.site, m["stream_id"], name, m["subject"], m["id"])}

    def _compact(self, m: dict, max_chars: int) -> dict:
        row: dict[str, Any] = {"id": m["id"], "at": iso(m["timestamp"]), "author": m["sender_full_name"],
                               "text": clip(readable(m["content"]), max_chars)}
        if self.d.is_bot(m["sender_id"]):
            row["bot"] = True
        if _mention(m):
            row["mention"] = _mention(m)
        if m.get("last_edit_timestamp"):
            row["edited"] = True
        if m.get("reactions"):
            row["reactions"] = len(m["reactions"])
        return row

    def _rows(self, msgs: list[dict], *, mode: str, per_topic: int, max_topics: int, max_chars: int) -> dict:
        """Messages grouped by channel and topic, busiest conversations with mentions first."""
        channels: dict[int, dict[str, list[dict]]] = collections.defaultdict(lambda: collections.defaultdict(list))
        dms: dict[tuple, list[dict]] = collections.defaultdict(list)
        for m in msgs:
            if _is_dm(m):
                dms[tuple(sorted(p["id"] for p in m["display_recipient"]))].append(m)
            else:
                channels[m["stream_id"]][m["subject"]].append(m)

        def summary(ms: list[dict]) -> dict:
            row: dict[str, Any] = {"count": len(ms), "latest_at": iso(ms[-1]["timestamp"])}
            mentions = sum(1 for m in ms if _mention(m))
            if mentions:
                row["mentions"] = mentions
            return row

        def order(row: dict) -> tuple:
            return row.get("mentions", 0), row["latest_at"]

        def conversation(ms: list[dict]) -> dict:
            row = summary(ms)
            row["authors"] = dict(collections.Counter(m["sender_full_name"] for m in ms).most_common(5))
            row["link"] = self._place(ms[0])["link"]
            if mode != "counts":
                row["messages"] = [self._compact(m, max_chars) for m in (ms if mode == "messages" else ms[-per_topic:])]
            return row

        out: dict[str, Any] = {"channels": []}
        for cid, topics in channels.items():
            everything = sorted((m for ms in topics.values() for m in ms), key=lambda m: m["id"])
            row = {"id": cid, "channel": everything[-1]["display_recipient"], **summary(everything)}
            if (self.d.channels.get(cid) or {}).get("muted"):
                row["muted"] = True
            trows = sorted(({"topic": t, **conversation(ms)} for t, ms in topics.items()), key=order, reverse=True)
            shown = trows if mode == "messages" else trows[:max_topics]
            row["topics"] = shown
            if len(trows) > len(shown):
                row["more_topics"] = len(trows) - len(shown)
            out["channels"].append(row)
        out["channels"].sort(key=order, reverse=True)
        if dms:
            out["dms"] = sorted(({"dm": self._place(ms[0])["dm"], **conversation(ms)} for ms in dms.values()),
                                key=order, reverse=True)
        return out

    @staticmethod
    def _shape_args(mode: str, per_topic: int, max_topics: int, max_chars: int) -> dict:
        if mode not in ("counts", "headlines", "messages"):
            raise ToolFailure("mode must be counts, headlines or messages")
        return {"mode": mode, "per_topic": _clip_int(per_topic, 1, 20), "max_topics": _clip_int(max_topics, 1, 100),
                "max_chars": _clip_int(max_chars, 20, 10000)}

    def _wanted(self, m: dict, exclude_bots: bool) -> bool:
        return m["sender_id"] != self.d.me["id"] and not (exclude_bots and self.d.is_bot(m["sender_id"]))

    # --------------------------------------------------------- base tools
    async def channels_list(self, query: str | None, subscribed_only: bool, limit: int) -> dict:
        await self.d.ensure()
        q = (query or "").lower().lstrip("#")
        rows = [c for c in self.d.channels.values()
                if (c["subscribed"] or not subscribed_only) and (q in c["name"].lower() or q in c["description"].lower())]
        rows.sort(key=lambda c: (not c["subscribed"], -(c["weekly_messages"] or 0), c["name"].lower()))
        lim = _clip_int(limit, 1, 1000)
        out: dict[str, Any] = {"count": len(rows), "channels": [
            {k: (clip(v, 160) if k == "description" else v) for k, v in c.items()
             if v or k in ("id", "name", "subscribed")} for c in rows[:lim]]}
        if len(rows) > lim:
            out["more"] = len(rows) - lim
        return out

    async def topics_list(self, channel: str, query: str | None, limit: int) -> dict:
        await self.d.ensure()
        c = self._channel(channel)
        topics = (await self.zulip.get(f"/users/me/{c['id']}/topics"))["topics"]
        q = (query or "").lower()
        rows = [t for t in topics if q in t["name"].lower()]
        lim = _clip_int(limit, 1, 500)
        out: dict[str, Any] = {"channel_id": c["id"], "channel": c["name"], "count": len(rows), "topics": [
            {"topic": t["name"], "resolved": t["name"].startswith(RESOLVED), "latest_id": t["max_id"],
             "link": topic_link(self.site, c["id"], c["name"], t["name"], t["max_id"])} for t in rows[:lim]]}
        if len(rows) > lim:
            out["more"] = len(rows) - lim
        return out

    async def messages_read(self, channel: str | None, topic: str | None, dm_with: list[str] | None,
                            after: str | None, before: str | None, limit: int, max_chars: int) -> dict:
        await self.d.ensure()
        a, b = parse_cursor(after, "after"), parse_cursor(before, "before")
        lim, mc = _clip_int(limit, 1, MAX_MESSAGES), _clip_int(max_chars, 20, 10000)
        where: dict[str, Any]
        if dm_with:
            if channel or topic:
                raise ToolFailure("give channel (and topic) or dm_with, not both")
            if self.d.public_only:
                raise ToolFailure("this server only reads public channels")
            people = [self._user(u) for u in dm_with]
            narrow = [{"operator": "dm", "operand": sorted(p["id"] for p in people)}]
            where = {"dm": ", ".join(p["name"] for p in people)}
        elif channel:
            c = self._channel(channel)
            narrow = [{"operator": "channel", "operand": c["id"]}]
            where = {"channel_id": c["id"], "channel": c["name"]}
        else:
            raise ToolFailure("give channel or dm_with")

        async def read(narrow: list[dict]) -> tuple[list[dict], bool]:
            if a:
                msgs, more, _ = await self._forward(narrow, a, b, lim)
                return msgs, more
            return await self._backward(narrow, b, lim)

        if topic:
            msgs, more = await read([*narrow, {"operator": "topic", "operand": topic}])
            if not msgs and not topic.startswith(RESOLVED):
                # Resolving a topic renames it.
                msgs, more = await read([*narrow, {"operator": "topic", "operand": RESOLVED + topic}])
            where["topic"] = msgs[0]["subject"] if msgs else topic
        else:
            msgs, more = await read(narrow)
        rows = []
        for m in msgs:
            row = self._compact(m, mc)
            if channel and not topic:
                row["topic"] = m["subject"]
            rows.append(row)
        out = {**where, "count": len(rows), "more_newer" if a else "more_older": more, "messages": rows}
        if msgs:
            out["link"] = self._place(msgs[0])["link"]
        return out

    async def message_get(self, message: str, context: int) -> dict:
        await self.d.ensure()
        try:
            mid = message_id_from(message)
        except ValueError as exc:
            raise ToolFailure(str(exc)) from None
        m = (await self.zulip.get(f"/messages/{mid}", apply_markdown=False))["message"]
        if self.d.public_only and (_is_dm(m) or m["stream_id"] not in self.d.channels):
            raise ToolFailure("this server only reads public channels")
        out = {**self._place(m), "message": {**self._compact(m, 10000), "text": m["content"]}}
        n = _clip_int(context, 0, 50)
        if n:
            if _is_dm(m):
                narrow = [{"operator": "dm", "operand": [p["id"] for p in m["display_recipient"]]}]
            else:
                narrow = [{"operator": "channel", "operand": m["stream_id"]}, {"operator": "topic", "operand": m["subject"]}]
            around = (await self._page(narrow, before=n, after=n, include_anchor=True, anchor=str(mid)))["messages"]
            out["before"] = [self._compact(x, 500) for x in around if x["id"] < mid]
            out["after"] = [self._compact(x, 500) for x in around if x["id"] > mid]
        return out

    async def search_messages(self, query: str | None, channel: str | None, topic: str | None, sender: str | None,
                              after: str | None, before: str | None, scope: str, limit: int, max_chars: int) -> dict:
        await self.d.ensure()
        a, b = parse_cursor(after, "after"), parse_cursor(before, "before")
        if scope not in ("public", "mine"):
            raise ToolFailure("scope must be public or mine")
        narrow: list[dict] = []
        if channel:
            narrow.append({"operator": "channel", "operand": self._channel(channel)["id"]})
        elif scope == "public":
            narrow.append(PUBLIC)
        if topic:
            narrow.append({"operator": "topic", "operand": topic})
        if sender:
            narrow.append({"operator": "sender", "operand": self._user(sender)["id"]})
        if query and query.strip():
            narrow.append({"operator": "search", "operand": query.strip()})
        elif not (topic or sender):
            raise ToolFailure("give query, topic or sender")
        msgs, more = await self._backward(narrow, b, _clip_int(limit, 1, 100), after=a)
        mc = _clip_int(max_chars, 20, 10000)
        return {"count": len(msgs), "more_older": more,
                "messages": [{**self._compact(m, mc), **self._place(m)} for m in reversed(msgs)]}

    async def users_search(self, query: str, limit: int, include_bots: bool) -> dict:
        await self.d.ensure()
        q = query.lower().strip().lstrip("@")
        rows = sorted((u for u in self.d.users.values()
                       if (q in u["name"].lower() or q == str(u["id"])) and (include_bots or not u["bot"])),
                      key=lambda u: (not u["active"], u["name"].lower()))
        lim = _clip_int(limit, 1, 200)
        return {"count": len(rows), "users": [
            {"id": u["id"], "name": u["name"], "role": u["role"], **({"bot": True} if u["bot"] else {}),
             **({} if u["active"] else {"deactivated": True})} for u in rows[:lim]]}

    # ----------------------------------------------------- snapshot tools
    async def snapshot_unread(self, mentions_only: bool, include_dms: bool, include_muted: bool, **shape: Any) -> dict:
        await self.d.ensure()
        args = self._shape_args(**shape)
        narrow = [_is("unread")] + ([_is("mentioned")] if mentions_only else []) + \
            ([] if include_muted else [_is("muted", negated=True)])
        msgs, more = await self._backward(narrow, None, MAX_MESSAGES if args["mode"] == "messages" else MAX_SCAN)
        if mentions_only and include_dms and not self.d.public_only:
            dms, more_dms = await self._backward([_is("unread"), _is("dm")], None, MAX_MESSAGES)
            msgs = sorted({m["id"]: m for m in [*msgs, *dms]}.values(), key=lambda m: m["id"])
            more = more or more_dms
        if not include_dms:
            msgs = [m for m in msgs if not _is_dm(m)]
        out = {"as_of": iso(time.time()), "totals": {
            "messages": f"{len(msgs)}+" if more else len(msgs), "mentions": sum(1 for m in msgs if _mention(m)),
            "dms": sum(1 for m in msgs if _is_dm(m))}, "oldest_at": iso(msgs[0]["timestamp"]) if msgs else None,
            **self._rows(msgs, **args)}
        if self.d.me["is_bot"]:
            out["note"] = "this is a bot's account, so these are the bot's unread messages, not a person's"
        return out

    async def snapshot_messages(self, channel: str, after: str, before: str | None, topic: str | None, limit: int,
                                authors: list[str] | None, exclude_bots: bool, contains: str | None, max_chars: int,
                                mode: str) -> dict:
        await self.d.ensure()
        if mode not in ("messages", "count"):
            raise ToolFailure("mode must be messages or count")
        a = parse_cursor(after, "after")
        if a is None:
            raise ToolFailure("after is required")
        c = self._channel(channel)
        narrow = [{"operator": "channel", "operand": c["id"]}] + ([{"operator": "topic", "operand": topic}] if topic else [])
        scan = MAX_SCAN if mode == "count" else _clip_int(limit, 1, MAX_MESSAGES)
        found, more, _ = await self._forward(narrow, a, parse_cursor(before, "before"), scan)
        ids = {self._user(u)["id"] for u in authors or []}
        text = (contains or "").lower()
        kept = [m for m in found if (not ids or m["sender_id"] in ids) and text in m["content"].lower()
                and not (exclude_bots and self.d.is_bot(m["sender_id"]))]
        out: dict[str, Any] = {"channel_id": c["id"], "channel": c["name"], "count": len(kept), "scanned": len(found),
                               "next_after": found[-1]["id"] if found else a.shown(), "more_newer": more}
        if mode == "count":
            out["newest_at"] = iso(kept[-1]["timestamp"]) if kept else None
        else:
            mc = _clip_int(max_chars, 20, 10000)
            out["messages"] = [{**self._compact(m, mc), "topic": m["subject"]} for m in kept]
        return out

    async def _activity(self, sel: Selection, after: Cursor, exclude_bots: bool, shape: dict,
                        newest_time: float | None = None) -> tuple[dict, Found]:
        wanted = replace(sel, keep=lambda m: sel.keep(m) and self._wanted(m, exclude_bots))
        found = await self._find(wanted, after, MAX_MESSAGES if shape["mode"] == "messages" else MAX_SCAN, newest_time)
        msgs = found.messages
        out = {"looked_at": sel.label, "count": len(msgs), "more_newer": found.more,
               "next_after": found.next_after or after.shown(), **self._rows(msgs, **shape)}
        if found.history_limited:
            out["note"] = "this Zulip's plan hides older messages, so the start of this range may be missing"
        return out, found

    async def snapshot_activity(self, since: str, channels: list[str] | None, scope: str | None, include_dms: bool,
                                exclude_bots: bool, **shape: Any) -> dict:
        await self.d.ensure()
        s = parse_cursor(since, "since")
        if s is None:
            raise ToolFailure("since is required")
        out, _ = await self._activity(self._select(channels, scope, include_dms), s, exclude_bots,
                                      self._shape_args(**shape))
        return {"as_of": iso(time.time()), "since": s.shown(), **out}

    async def snapshot_watch(self, watch: str, channels: list[str] | None, scope: str | None, include_dms: bool | None,
                             since: str | None, advance: bool, delete: bool, exclude_bots: bool, **shape: Any) -> dict:
        name = str(watch or "")
        if not _WATCH_NAME.fullmatch(name):
            raise ToolFailure("watch must be lowercase letters, digits, - or _, up to 40 characters")
        async with self._watch_lock:
            store = self.watches
            if delete:
                existed = store.data.pop(name, None) is not None
                store.save()
                return {"watch": name, "deleted": existed}
            await self.d.ensure()
            args = self._shape_args(**shape)
            s = parse_cursor(since, "since")
            old = store.data.get(name)
            now = time.time()
            entry = dict(old or {"channels": None, "scope": None, "include_dms": True, "cursor": {"time": now},
                                 "created_at": iso(now)})
            if channels:
                entry["channels"], entry["scope"] = [self._channel(c)["id"] for c in channels], None
            elif scope:
                entry["channels"], entry["scope"] = None, scope
            if include_dms is not None:
                entry["include_dms"] = include_dms
            if s:
                entry["cursor"] = {"id": s.message_id} if s.message_id is not None else {"time": s.time}
            gone = [c for c in entry["channels"] or [] if c not in self.d.channels]
            present = [str(c) for c in entry["channels"] or [] if c not in gone]
            if gone and not present:
                raise ToolFailure(f"none of the channels in watch {name!r} can be read any more; pass channels to change it")
            sel = self._select(present or None, entry["scope"], entry["include_dms"])
            cur = Cursor(message_id=entry["cursor"].get("id"), time=entry["cursor"].get("time"))
            if old is None and s is None:
                out: dict[str, Any] = {"looked_at": sel.label, "count": 0, "channels": [],
                                       "created": "reports what's new from now on"}
            else:
                out, found = await self._activity(sel, cur, exclude_bots, args, newest_time=now - SETTLE_SECONDS)
                if advance and found.next_after:
                    entry["cursor"] = {"id": found.next_after}
            previous = entry.get("last_run")
            if advance or old is None:
                entry["last_run"] = iso(now)
                store.data[name] = entry
                store.save()
            result = {"watch": name, "as_of": iso(now), "previous_run": previous, **out}
            if gone:
                result["channels_gone"] = gone
            if not store.persistent:
                result["warning"] = "state dir not writable: the watch is lost when the server restarts"
            return result

    async def snapshot_mentions(self, after: str | None, limit: int, direct_only: bool, unread_only: bool,
                                include_dms: bool, max_chars: int) -> dict:
        await self.d.ensure()
        a = parse_cursor(after, "after")
        lim, mc = _clip_int(limit, 1, 100), _clip_int(max_chars, 20, 10000)
        unread = [_is("unread")] if unread_only else []
        narrows = [[_is("mentioned"), *unread]]
        if include_dms and not self.d.public_only:
            narrows.append([_is("dm"), *unread])
        parts = await asyncio.gather(*(self._backward(n, None, lim, after=a) for n in narrows))
        found = {m["id"]: m for msgs, _ in parts for m in msgs}
        rows = []
        for i in sorted(found, reverse=True):
            m = found[i]
            kind = _mention(m) or "dm"
            if m["sender_id"] == self.d.me["id"] or (direct_only and kind == "everyone"):
                continue
            row = {**self._compact(m, mc), "kind": kind, **self._place(m)}
            row.pop("mention", None)
            rows.append(row)
        return {"count": len(rows[:lim]), "more_older": any(more for _, more in parts) or len(rows) > lim,
                "next_after": max(found) if found else (a.shown() if a else None), "mentions": rows[:lim]}

    async def snapshot_status(self) -> dict:
        problem = None
        try:
            await self.d.ensure()
        except ZulipError as exc:
            problem = str(exc)
        z, d = self.zulip, self.d
        out = {
            "ok": problem is None, "site": self.site, "server": d.server,
            "account": d.me, "public_only": d.public_only,
            "channels": len(d.channels), "subscribed": sum(1 for c in d.channels.values() if c["subscribed"]),
            "users": len(d.users), "names_refreshed_at": iso(d.refreshed_at),
            "requests": {"sent": dict(z.calls), "own_limit_per_minute": z.per_minute, "rate_limited": z.rate_limited,
                         "zulip_says_remaining": z.last_remaining},
            "watches": {k: {"last_run": v.get("last_run"), "channels": v.get("channels") or v.get("scope") or "subscribed"}
                        for k, v in self.watches.data.items()},
            "watches_persistent": self.watches.persistent, "uptime_s": int(time.time() - self.started),
        }
        if problem:
            out["problem"] = problem
        return out
