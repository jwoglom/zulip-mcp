"""A fake Zulip for tests. Paging, anchors and found_* flags follow zerver/lib/narrow.py. All names are made up."""

from __future__ import annotations

import datetime as dt
import json

import httpx
import pytest

from zulip_mcp.directory import Directory
from zulip_mcp.tools import Tools
from zulip_mcp.watches import Watches
from zulip_mcp.zulipapi import ReadOnlyZulip

ME, ANN, BEN, HOOK = 9, 10, 11, 12
GENERAL, DEV, FEED, TEAM = 1, 2, 3, 4
SITE = "https://chat.example.com"
NOW = 1_800_000_000

ALLOWED = {
    "/server_settings": set(), "/users/me": set(), "/users/me/subscriptions": set(), "/streams": set(),
    "/users": {"client_gravatar"},
    "/messages": {"anchor", "anchor_date", "include_anchor", "num_before", "num_after", "narrow", "client_gravatar",
                  "apply_markdown"},
}


class FakeZulip:
    def __init__(self):
        self.users = {ME: ("Me Myself", False), ANN: ("Ann Example", False), BEN: ("Ben Example", False),
                      HOOK: ("Commit Feed", True)}
        self.channels = {GENERAL: ("general", False), DEV: ("dev talk", False), FEED: ("commits", False),
                         TEAM: ("team", True)}
        self.subs = {GENERAL, TEAM}
        self.muted: set[int] = set()
        self.messages: list[dict] = []
        self.requests: list[httpx.Request] = []
        self.fail: list[httpx.Response] = []
        self.me_is_bot = False
        self.next_id = 1000
        self.feature_level = 500

    # -- building ---------------------------------------------------------
    def say(self, where, sender=ANN, text="hello", topic="chat", ago=60, flags=("read",), **extra) -> int:
        self.next_id += 7
        m = {"id": self.next_id, "sender_id": sender, "sender_full_name": self.users[sender][0],
             "sender_email": f"user{sender}@chat.example.com", "sender_realm_str": "example", "content": text,
             "timestamp": NOW - ago, "flags": list(flags), "reactions": [], "client": "website", "avatar_url": None,
             "content_type": "text/x-markdown", "is_me_message": False, "submessages": [], "topic_links": [],
             "recipient_id": 1, **extra}
        if isinstance(where, tuple):
            m |= {"type": "private", "subject": "", "display_recipient": [
                {"id": u, "full_name": self.users[u][0], "email": f"user{u}@chat.example.com", "is_mirror_dummy": False}
                for u in where]}
        else:
            m |= {"type": "stream", "stream_id": where, "subject": topic, "display_recipient": self.channels[where][0]}
        self.messages.append(m)
        return m["id"]

    # -- answering --------------------------------------------------------
    def received(self, m) -> bool:
        return m["type"] == "private" or m["stream_id"] in self.subs or "mentioned" in m["flags"]

    def matches(self, m, narrow) -> bool:
        history = any(t["operator"] in ("channel", "channels") and not t.get("negated") for t in narrow) and \
            not any(t["operator"] == "is" for t in narrow)
        if not history and not self.received(m):
            return False
        stream = m["type"] == "stream"
        if stream and self.channels[m["stream_id"]][1] and m["stream_id"] not in self.subs:
            return False
        for t in narrow:
            op, val = t["operator"], t["operand"]
            if op == "channels":
                assert val == "public"
                hit = stream and not self.channels[m["stream_id"]][1]
            elif op == "channel":
                assert isinstance(val, int)
                hit = stream and m["stream_id"] == val
            elif op == "topic":
                hit = stream and m["subject"].lower() == val.lower()
            elif op == "sender":
                assert isinstance(val, int)
                hit = m["sender_id"] == val
            elif op == "dm":
                hit = not stream and {p["id"] for p in m["display_recipient"]} == {*val, ME}
            elif op == "search":
                hit = all(w in m["content"].lower() for w in val.lower().strip('"').split())
            elif op == "is":
                hit = {"unread": "read" not in m["flags"], "dm": not stream,
                       "mentioned": bool({"mentioned", "stream_wildcard_mentioned"} & set(m["flags"])),
                       "muted": stream and m["stream_id"] in self.muted}[val]
            else:
                raise AssertionError(f"unknown operator {op}")
            if hit == bool(t.get("negated")):
                return False
        return True

    def fetch(self, p) -> dict:
        nb, na, inc = json.loads(p["num_before"]), json.loads(p["num_after"]), json.loads(p["include_anchor"])
        assert nb + na <= 5000
        assert not (nb and na and not inc)
        rows = sorted((m for m in self.messages if self.matches(m, json.loads(p["narrow"]))), key=lambda m: m["id"])
        right = p["anchor"] == "newest"
        if p["anchor"] == "date":
            when = dt.datetime.fromisoformat(p["anchor_date"]).timestamp()
            first = next((m["id"] for m in rows if m["timestamp"] >= when), rows[-1]["id"] if rows else None)
            if first is None:
                return {"messages": [], "found_newest": False, "found_oldest": False, "found_anchor": False,
                        "history_limited": False, "anchor": 10**16}
            anchor = first
        else:
            anchor = 10**16 if right else int(p["anchor"])
        before = [m for m in rows if m["id"] < anchor][-nb:] if nb else []
        after = [m for m in rows if m["id"] > anchor][:na] if na else []
        at = [m for m in rows if m["id"] == anchor] if inc else []
        return {"messages": before + at + after, "found_newest": right or len(after) < na,
                "found_oldest": len(before) < nb, "found_anchor": bool(at), "history_limited": False, "anchor": anchor}

    def _channel(self, cid):
        return {"stream_id": cid, "name": self.channels[cid][0], "invite_only": self.channels[cid][1],
                "description": f"about {self.channels[cid][0]}", "stream_weekly_traffic": 10 * cid}

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        assert req.method == "GET"
        assert req.headers["authorization"].startswith("Basic ")
        if self.fail:
            return self.fail.pop(0)
        path, p = req.url.path.removeprefix("/api/v1"), dict(req.url.params)
        ok = {"result": "success", "msg": ""}
        if path in ALLOWED:
            assert set(p) <= ALLOWED[path], (path, p)
        if path == "/server_settings":
            ok |= {"realm_name": "Example", "zulip_version": "12.0", "zulip_feature_level": self.feature_level}
        elif path == "/users/me":
            ok |= {"user_id": ME, "full_name": "Me Myself", "email": "user9@chat.example.com", "role": 400,
                   "is_bot": self.me_is_bot}
        elif path == "/users":
            ok["members"] = [{"user_id": i, "full_name": n, "is_bot": b, "role": 400, "is_active": True,
                              "email": f"user{i}@chat.example.com", "delivery_email": f"private{i}@example.com"}
                             for i, (n, b) in self.users.items()]
        elif path == "/users/me/subscriptions":
            ok["subscriptions"] = [{**self._channel(c), "is_muted": c in self.muted} for c in self.subs]
        elif path == "/streams":
            ok["streams"] = [self._channel(c) for c in self.channels if not self.channels[c][1] or c in self.subs]
        elif path == "/messages":
            ok |= self.fetch(p)
        elif path.startswith("/messages/"):
            m = next((m for m in self.messages if m["id"] == int(path.split("/")[2])), None)
            if m is None:
                return httpx.Response(400, json={"result": "error", "msg": "Invalid message(s)", "code": "BAD_REQUEST"})
            ok["message"] = m
        elif path.endswith("/topics"):
            latest: dict = {}
            for m in self.messages:
                if m.get("stream_id") == int(path.split("/")[3]):
                    latest[m["subject"]] = m["id"]
            ok["topics"] = [{"name": t, "max_id": i} for t, i in sorted(latest.items(), key=lambda x: -x[1])]
        else:
            raise AssertionError(f"unexpected path {path}")
        return httpx.Response(200, json=ok, headers={"x-ratelimit-remaining": "190"})

    def fetches(self) -> int:
        return sum(r.url.path == "/api/v1/messages" for r in self.requests)


@pytest.fixture
def fake():
    return FakeZulip()


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr("time.time", lambda: float(NOW))


def make_tools(fake, tmp_path, *, public_only=False, per_minute=1000) -> Tools:
    z = ReadOnlyZulip(SITE, "user9@chat.example.com", "k" * 32, requests_per_minute=per_minute,
                      transport=httpx.MockTransport(fake))
    return Tools(z, Directory(z, public_only=public_only), Watches(str(tmp_path)), SITE)


@pytest.fixture
def tools(fake, tmp_path):
    return make_tools(fake, tmp_path)
