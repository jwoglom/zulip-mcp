"""GET-only access to the Zulip REST API.

A Zulip API key has no scopes: whoever holds it can do anything the account
can. Read-only is therefore enforced here. This module only ever sends GET,
and only to the paths in READ_PATHS; Zulip changes nothing on those.
"""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import re
import time
from typing import Any

import httpx

from . import __version__

log = logging.getLogger("zulip_mcp")

READ_PATHS = re.compile(r"/(server_settings|users/me|users|streams|users/me/subscriptions|messages|messages/\d+"
                        r"|users/me/\d+/topics)")
MAX_RETRY_WAIT = 15.0


class ZulipError(Exception):
    def __init__(self, message: str, *, status: int | None = None, code: str | None = None):
        super().__init__(message)
        self.status = status
        self.code = code

    @property
    def bad_credentials(self) -> bool:
        return self.status == 401 or self.code in ("INVALID_API_KEY", "UNAUTHORIZED", "USER_DEACTIVATED",
                                                   "REALM_DEACTIVATED")


class ReadOnlyZulip:
    def __init__(self, site: str, email: str, api_key: str, *, requests_per_minute: int = 60,
                 transport: httpx.AsyncBaseTransport | None = None):
        # Redirects stay off so the key is only ever sent to ZULIP_SITE.
        self._http = httpx.AsyncClient(base_url=site.rstrip("/") + "/api/v1", auth=(email, api_key),
                                       headers={"User-Agent": f"zulip-mcp/{__version__}"},
                                       timeout=30.0, follow_redirects=False, transport=transport)
        self.per_minute = max(1, requests_per_minute)
        self._sent: collections.deque[float] = collections.deque()
        self._gate = asyncio.Lock()
        self.calls: collections.Counter = collections.Counter()
        self.rate_limited = 0
        self.last_remaining: int | None = None

    async def close(self) -> None:
        await self._http.aclose()

    async def _slot(self) -> None:
        # Zulip counts these against the account, which its owner's own apps share.
        async with self._gate:
            while True:
                now = time.monotonic()
                while self._sent and now - self._sent[0] >= 60:
                    self._sent.popleft()
                if len(self._sent) < self.per_minute:
                    self._sent.append(now)
                    return
                wait = 60 - (now - self._sent[0])
                if wait > MAX_RETRY_WAIT:
                    raise ZulipError(f"this server's own limit of {self.per_minute} requests a minute is used up; "
                                     f"try again in {wait:.0f}s")
                await asyncio.sleep(wait)

    async def get(self, path: str, **params: Any) -> dict:
        if not READ_PATHS.fullmatch(path):
            raise ZulipError(f"{path} is not a read this server allows")
        query = {k: v if isinstance(v, str) else json.dumps(v) for k, v in params.items() if v is not None}
        for attempt in range(3):
            await self._slot()
            self.calls[re.sub(r"\d+", "{id}", path)] += 1
            try:
                resp = await self._http.get(path, params=query)
            except httpx.HTTPError as exc:
                if attempt < 2:
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                raise ZulipError(f"could not reach Zulip ({type(exc).__name__})") from None
            remaining = resp.headers.get("x-ratelimit-remaining")
            if remaining and remaining.isdigit():
                self.last_remaining = int(remaining)
            try:
                data = resp.json()
            except ValueError:
                data = {}
            if not isinstance(data, dict):
                data = {}
            if resp.status_code == 429:
                self.rate_limited += 1
                wait = _retry_after(resp, data)
                if attempt < 2 and wait <= MAX_RETRY_WAIT:
                    await asyncio.sleep(wait)
                    continue
                raise ZulipError(f"Zulip's rate limit is used up; try again in {wait:.0f}s", status=429,
                                 code="RATE_LIMIT_HIT")
            if resp.status_code >= 500 and attempt < 2:
                await asyncio.sleep(0.5 * (attempt + 1))
                continue
            if resp.status_code != 200 or data.get("result") != "success":
                raise ZulipError(f"Zulip: {data.get('msg') or f'HTTP {resp.status_code}'}",
                                 status=resp.status_code, code=data.get("code"))
            return data
        raise AssertionError("unreachable")


def _retry_after(resp: httpx.Response, data: dict) -> float:
    for v in (data.get("retry-after"), resp.headers.get("retry-after")):
        try:
            return max(0.0, float(v))
        except (TypeError, ValueError):
            continue
    return 5.0
