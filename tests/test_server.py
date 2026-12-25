import json
from pathlib import Path

import httpx
import pytest
from conftest import GENERAL

from zulip_mcp.__main__ import check, startup_check
from zulip_mcp.server import build_app, build_mcp

TOKEN = "t" * 40
CALL = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


def rpc(method, **params):
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


async def test_http_auth_and_calls(fake, tools):
    fake.say(GENERAL, text="héllo")
    mcp = build_mcp(tools)
    app = build_app(mcp, TOKEN)
    async with mcp.session_manager.run(), httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                                            base_url="http://zulip-mcp") as c:
        assert (await c.get("/healthz")).status_code == 200
        for headers, path in (({}, "/mcp"), ({"authorization": "Bearer nope"}, "/mcp"), ({}, "/wrong/mcp")):
            assert (await c.post(path, headers={**CALL, **headers}, json=rpc("tools/list"))).status_code == 401
        auth = {**CALL, "authorization": f"Bearer {TOKEN}"}
        listed = (await c.post("/mcp", headers=auth, json=rpc("tools/list"))).json()["result"]["tools"]
        r = await c.post(f"/{TOKEN}/mcp", headers=CALL, json=rpc("tools/call", name="snapshot_activity",
                                                                 arguments={"since": "1h", "mode": "headlines"}))
        body = json.loads(r.json()["result"]["content"][0]["text"])
        assert body["channels"][0]["topics"][0]["messages"][0]["text"] == "héllo"
        r = await c.post("/mcp", headers=auth, json=rpc("tools/call", name="topics_list", arguments={"channel": "nope"}))
        assert r.json()["result"]["isError"] and "no channel" in r.json()["result"]["content"][0]["text"]
    assert len(listed) == 12
    assert [t["name"] for t in listed if not t["annotations"]["readOnlyHint"]] == ["snapshot_watch"]
    readme = (Path(__file__).parent.parent / "README.md").read_text()
    assert all(f"`{t['name']}`" in readme for t in listed)


async def test_startup_exits_on_a_refused_key_but_not_on_an_outage(fake, tools, monkeypatch):
    async def no_sleep(_):
        pass
    monkeypatch.setattr("asyncio.sleep", no_sleep)
    fake.fail = [httpx.Response(502)] * 3
    await startup_check(tools.d)
    fake.fail = [httpx.Response(401, json={"result": "error", "msg": "Invalid API key", "code": "INVALID_API_KEY"})]
    with pytest.raises(SystemExit, match="refused the key"):
        await startup_check(tools.d)
    fake.feature_level = 400
    with pytest.raises(SystemExit, match="Zulip 12"):
        await startup_check(tools.d)


async def test_check_prints_counts_and_no_message_text(fake, tools, capsys):
    fake.say(GENERAL, text="the private words", topic="the topic")
    assert await check(tools) == 0
    out = capsys.readouterr().out
    assert out.count("ok ") == 6 and "private words" not in out and "the topic" not in out and "Example" not in out
