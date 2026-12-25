"""People and channels, cached and refreshed when a tool needs them."""

from __future__ import annotations

import asyncio
import difflib
import logging
import time

from .zulipapi import ReadOnlyZulip

log = logging.getLogger("zulip_mcp")

ROLES = {100: "owner", 200: "administrator", 300: "moderator", 400: "member", 600: "guest"}
MIN_FEATURE_LEVEL = 445   # Zulip 12: fetching from a date


class Directory:
    def __init__(self, zulip: ReadOnlyZulip, *, public_only: bool = False, ttl: float = 900):
        self.zulip = zulip
        self.public_only = public_only
        self.ttl = ttl
        self.me: dict = {}
        self.server: dict = {}
        self.users: dict[int, dict] = {}
        self.channels: dict[int, dict] = {}
        self.refreshed_at: float | None = None
        self._lock = asyncio.Lock()

    async def ensure(self) -> None:
        async with self._lock:
            if self.refreshed_at is None or time.time() - self.refreshed_at > self.ttl:
                await self.refresh()

    async def identify(self) -> None:
        """Who this key belongs to, and whether the server is new enough."""
        s = await self.zulip.get("/server_settings")
        me = await self.zulip.get("/users/me")
        self.server = {"name": s.get("realm_name"), "version": s.get("zulip_version"),
                       "feature_level": s.get("zulip_feature_level") or 0}
        self.me = {"id": me["user_id"], "name": me["full_name"], "is_bot": bool(me.get("is_bot")),
                   "role": ROLES.get(me.get("role"), "member")}

    async def refresh(self) -> None:
        if not self.me:
            await self.identify()
        users = (await self.zulip.get("/users", client_gravatar=True))["members"]
        subs = (await self.zulip.get("/users/me/subscriptions"))["subscriptions"]
        streams = (await self.zulip.get("/streams"))["streams"]
        # Email addresses are left out: no tool returns them.
        self.users = {u["user_id"]: {"id": u["user_id"], "name": u["full_name"], "bot": bool(u.get("is_bot")),
                                     "role": ROLES.get(u.get("role"), "member"), "active": u.get("is_active", True)}
                      for u in users}
        mine = {s["stream_id"]: s for s in subs}
        self.channels = {}
        for c in [*streams, *subs]:
            if self.public_only and c.get("invite_only"):
                continue
            sub = mine.get(c["stream_id"])
            self.channels[c["stream_id"]] = {
                "id": c["stream_id"], "name": c["name"], "private": bool(c.get("invite_only")),
                "subscribed": sub is not None, "muted": bool(sub and sub.get("is_muted")),
                "description": c.get("description") or "", "weekly_messages": c.get("stream_weekly_traffic"),
            }
        self.refreshed_at = time.time()
        log.info("directory: %d users, %d channels (%d subscribed)", len(self.users), len(self.channels), len(mine))

    def is_bot(self, user_id: int) -> bool:
        return bool((self.users.get(user_id) or {}).get("bot"))

    def channel(self, ref: str | int) -> dict:
        s = str(ref).strip().lstrip("#")
        if s.isdigit() and int(s) in self.channels:
            return self.channels[int(s)]
        for c in self.channels.values():
            if c["name"].lower() == s.lower():
                return c
        near = difflib.get_close_matches(s.lower(), [c["name"].lower() for c in self.channels.values()], n=3)
        raise ValueError(f"no channel {ref!r}" + (f"; close names: {', '.join(near)}" if near else ""))

    def user(self, ref: str | int) -> dict:
        s = str(ref).strip().lstrip("@")
        if s.isdigit() and int(s) in self.users:
            return self.users[int(s)]
        hits = [u for u in self.users.values() if u["name"].lower() == s.lower()]
        if len(hits) == 1:
            return hits[0]
        if hits:
            raise ValueError(f"{len(hits)} people are called {s!r}; use an ID: {', '.join(str(u['id']) for u in hits)}")
        raise ValueError(f"no person {ref!r}; find them with users_search")
