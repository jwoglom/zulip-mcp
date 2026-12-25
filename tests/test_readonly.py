import inspect

import httpx
import pytest
from conftest import SITE, make_tools

from zulip_mcp import zulipapi
from zulip_mcp.config import Settings
from zulip_mcp.zulipapi import ReadOnlyZulip, ZulipError


@pytest.mark.parametrize("path", ["/messages/flags", "/messages/5/reactions", "/events", "/register", "/users/me/presence",
                                  "/messages/render", "/users/me/apikey", "/fetch_api_key", "/messages/5/../../x"])
async def test_other_paths_are_refused_before_any_request(fake, path):
    z = ReadOnlyZulip(SITE, "a@example.com", "k", transport=httpx.MockTransport(fake))
    with pytest.raises(ZulipError, match="not a read"):
        await z.get(path)
    assert not fake.requests


def test_the_client_has_no_way_to_send_anything_but_get():
    src = inspect.getsource(zulipapi)
    assert src.count("self._http.") == 2 and "self._http.get(" in src and "self._http.aclose(" in src


async def test_redirects_are_not_followed():
    seen = []

    def handler(req):
        seen.append(req.url.host)
        return httpx.Response(302, headers={"location": "https://elsewhere.example.net/"})
    z = ReadOnlyZulip(SITE, "a@example.com", "k", transport=httpx.MockTransport(handler))
    with pytest.raises(ZulipError):
        await z.get("/users/me")
    assert seen == ["chat.example.com"]


async def test_rate_limit_waits_then_retries(fake, monkeypatch):
    slept = []

    async def sleep(s):
        slept.append(s)
    monkeypatch.setattr("asyncio.sleep", sleep)
    fake.fail = [httpx.Response(429, json={"result": "error", "msg": "x", "code": "RATE_LIMIT_HIT", "retry-after": 2.5})]
    z = ReadOnlyZulip(SITE, "a@example.com", "k", transport=httpx.MockTransport(fake))
    assert (await z.get("/users/me"))["user_id"] == 9
    assert slept == [2.5] and z.rate_limited == 1


async def test_a_long_rate_limit_is_reported_not_waited_out(fake):
    fake.fail = [httpx.Response(429, json={"result": "error", "msg": "x", "retry-after": 50})]
    z = ReadOnlyZulip(SITE, "a@example.com", "k", transport=httpx.MockTransport(fake))
    with pytest.raises(ZulipError, match="try again in 50s"):
        await z.get("/users/me")


async def test_own_budget_stops_before_zulips_limit(fake, tmp_path):
    t = make_tools(fake, tmp_path, per_minute=5)
    await t.d.ensure()
    with pytest.raises(ZulipError, match="own limit of 5"):
        await t.snapshot_unread(False, True, False, mode="counts", per_topic=1, max_topics=5, max_chars=100)


async def test_errors_never_carry_the_key(fake):
    fake.fail = [httpx.Response(401, json={"result": "error", "msg": "Invalid API key", "code": "INVALID_API_KEY"})]
    z = ReadOnlyZulip(SITE, "a@example.com", "secretsecret", transport=httpx.MockTransport(fake))
    with pytest.raises(ZulipError) as e:
        await z.get("/users/me")
    assert e.value.bad_credentials and "secretsecret" not in str(e.value)


ENV = {"ZULIP_SITE": SITE + "/", "ZULIP_EMAIL": "a@example.com", "ZULIP_API_KEY": "k", "MCP_AUTH_TOKEN": "t" * 32}


def test_settings():
    s = Settings.from_env(ENV)
    assert s.site == SITE and not s.public_only
    for change in ({"ZULIP_SITE": "http://chat.example.com"}, {"ZULIP_SITE": SITE + "/api"}, {"ZULIP_API_KEY": ""},
                   {"MCP_AUTH_TOKEN": "short"}):
        with pytest.raises(SystemExit):
            Settings.from_env({**ENV, **change})
