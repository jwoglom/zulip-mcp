import json

import pytest
from conftest import ANN, BEN, DEV, FEED, GENERAL, HOOK, ME, NOW, TEAM, make_tools

from zulip_mcp import tools as tools_mod
from zulip_mcp.tools import ToolFailure
from zulip_mcp.watches import Watches

SHAPE = {"mode": "counts", "per_topic": 1, "max_topics": 10, "max_chars": 140}


def shape(**kw):
    return {**SHAPE, **kw}


async def activity(t, since="1h", channels=None, scope=None, dms=True, no_bots=False, **kw):
    return await t.snapshot_activity(since, channels, scope, dms, no_bots, **shape(**kw))


async def watch(t, name="daily", channels=None, scope=None, dms=None, since=None, advance=True, delete=False,
                no_bots=False, **kw):
    return await t.snapshot_watch(name, channels, scope, dms, since, advance, delete, no_bots, **shape(**kw))


# ------------------------------------------------------------------ activity
async def test_activity_covers_every_channel_in_two_requests(fake, tools):
    for _ in range(3):
        fake.say(GENERAL, topic="builds")
    fake.say(DEV, BEN, topic="pumps")
    fake.say(TEAM, ANN)
    fake.say((ME, ANN), ANN)
    fake.say(GENERAL, ME, "my own message")
    fake.say(GENERAL, ago=7200)
    r = await activity(tools, scope="all")
    assert {c["channel"]: c["count"] for c in r["channels"]} == {"general": 3, "dev talk": 1, "team": 1}
    assert r["dms"][0]["dm"] == "Ann Example"
    assert r["count"] == 6 and not r["more_newer"]
    assert fake.fetches() == 2


async def test_default_scope_is_subscribed_channels(fake, tools):
    fake.say(GENERAL)
    fake.say(DEV)
    r = await activity(tools)
    assert [c["channel"] for c in r["channels"]] == ["general"]


async def test_an_account_with_no_subscriptions_sees_all_public_channels(fake, tmp_path):
    fake.subs = set()
    fake.say(DEV)
    assert (await activity(make_tools(fake, tmp_path)))["count"] == 1


async def test_nothing_new_after_a_time(fake, tools):
    fake.say(GENERAL, ago=9000)
    r = await activity(tools)
    assert r["count"] == 0 and r["channels"] == [] and not r["more_newer"]


async def test_empty_zulip(tools):
    assert (await activity(tools))["count"] == 0


async def test_topics_mentions_and_headlines(fake, tools):
    fake.say(GENERAL, topic="quiet")
    fake.say(GENERAL, topic="✔ done", text="first")
    last = fake.say(GENERAL, topic="✔ done", text="@**Me Myself|9** look", flags=["mentioned"])
    r = await activity(tools, mode="headlines")
    top = r["channels"][0]["topics"][0]
    assert top["topic"] == "✔ done" and top["mentions"] == 1 and top["count"] == 2
    assert [m["text"] for m in top["messages"]] == ["@Me Myself look"]
    assert top["messages"][0]["id"] == last and top["messages"][0]["mention"] == "direct"


async def test_exclude_bots_and_named_channels(fake, tools):
    fake.say(FEED, HOOK)
    fake.say(FEED, ANN)
    fake.say(GENERAL)
    r = await activity(tools, channels=["#commits"], no_bots=True)
    assert r["count"] == 1 and r["channels"][0]["topics"][0]["authors"] == {"Ann Example": 1}
    r = await activity(tools, channels=["commits", "team", "general"])
    assert r["count"] == 3


async def test_paging_past_one_page(fake, tools, monkeypatch):
    monkeypatch.setattr(tools_mod, "PAGE", 10)
    for _ in range(35):
        fake.say(GENERAL)
    assert (await activity(tools))["count"] == 35


async def test_truncation_keeps_the_oldest_and_loses_nothing(fake, tools, monkeypatch):
    monkeypatch.setattr(tools_mod, "PAGE", 4)
    monkeypatch.setattr(tools_mod, "MAX_SCAN", 8)
    sent = [fake.say(GENERAL if i % 3 else (ME, ANN)) for i in range(30)]
    seen, since = [], "1h"
    for _ in range(20):
        r = await activity(tools, since=str(since), mode="messages")
        for row in [t for c in r["channels"] for t in c["topics"]] + r.get("dms", []):
            seen += [m["id"] for m in row["messages"]]
        since = r["next_after"]
        if not r["more_newer"]:
            break
    assert sorted(seen) == sent


# --------------------------------------------------------------------- watch
async def test_watch_reports_each_message_once_and_survives_a_restart(fake, tools, tmp_path):
    fake.say(GENERAL, text="before the watch")
    assert (await watch(tools))["created"]
    assert (await watch(tools))["count"] == 0
    await watch(tools, since=str(fake.messages[-1]["id"]))
    fake.say(GENERAL, text="new")
    fake.say(DEV, text="not subscribed")
    again = make_tools(fake, tmp_path)
    assert (await watch(again))["count"] == 1
    assert (await watch(again))["count"] == 0


async def test_watch_waits_for_very_fresh_messages(fake, tools):
    await watch(tools, since="1h")
    fake.say(GENERAL, ago=10)
    fresh = fake.say(GENERAL, ago=1)
    r = await watch(tools)
    assert r["count"] == 1
    fake.messages[-1]["timestamp"] = NOW - 60
    r = await watch(tools, mode="headlines")
    assert r["channels"][0]["topics"][0]["messages"][0]["id"] == fresh


async def test_watch_without_advance_doesnt_move(fake, tools):
    fake.say(GENERAL)
    await watch(tools, since="2h", advance=False)
    assert (await watch(tools, advance=False))["count"] == 1
    assert (await watch(tools))["count"] == 1
    assert (await watch(tools))["count"] == 0


async def test_watch_remembers_what_to_look_at(fake, tools):
    fake.say(DEV)
    fake.say(GENERAL)
    assert (await watch(tools, channels=["dev talk"], since="1h"))["looked_at"] == "#dev talk"
    fake.say(DEV)
    fake.say(GENERAL)
    r = await watch(tools)
    assert r["count"] == 1 and r["channels"][0]["channel"] == "dev talk"


async def test_watch_file_holds_no_message_text_or_names(fake, tools, tmp_path):
    fake.say(GENERAL, text="something private", topic="secret topic")
    await watch(tools, since="1h", mode="messages")
    saved = (tmp_path / "watches.json").read_text()
    assert "private" not in saved and "secret" not in saved and "Example" not in saved


async def test_watch_delete_and_bad_names(tools):
    await watch(tools)
    assert (await watch(tools, delete=True))["deleted"]
    assert not (await watch(tools, delete=True))["deleted"]
    with pytest.raises(ToolFailure):
        await watch(tools, name="../x")


async def test_watch_whose_channels_are_gone_says_so(fake, tools):
    await watch(tools, channels=["dev talk"])
    del fake.channels[DEV]
    tools.d.refreshed_at = None
    with pytest.raises(ToolFailure, match="can be read any more"):
        await watch(tools)


def test_an_unreadable_watch_file_is_kept(tmp_path):
    (tmp_path / "watches.json").write_text("{broken")
    assert Watches(str(tmp_path)).data == {}
    assert (tmp_path / "watches.json.bad").read_text() == "{broken"


# -------------------------------------------------------- unread and mentions
async def test_unread(fake, tools):
    fake.muted = {TEAM}
    fake.say(GENERAL, flags=[])
    fake.say(GENERAL, flags=["mentioned"], topic="asks")
    fake.say(GENERAL)
    fake.say(TEAM, flags=[])
    fake.say((ME, ANN, BEN), ANN, flags=[])
    r = await tools.snapshot_unread(False, True, False, **SHAPE)
    assert r["totals"] == {"messages": 3, "mentions": 1, "dms": 1}
    assert r["channels"][0]["topics"][0]["topic"] == "asks"
    assert r["dms"][0]["dm"] == "Ann Example, Ben Example"
    assert (await tools.snapshot_unread(False, False, True, **SHAPE))["totals"]["messages"] == 3
    r = await tools.snapshot_unread(True, True, False, **SHAPE)
    assert r["totals"] == {"messages": 2, "mentions": 1, "dms": 1}


async def test_mentions(fake, tools):
    fake.say(GENERAL, flags=["mentioned", "read"], text="direct")
    fake.say(GENERAL, flags=["stream_wildcard_mentioned", "read"], text="everyone")
    fake.say((ME, ANN), ANN, text="a dm")
    fake.say((ME, ANN), ME, text="mine")
    fake.say(GENERAL)
    r = await tools.snapshot_mentions(None, 25, False, False, True, 160)
    assert [m["kind"] for m in r["mentions"]] == ["dm", "everyone", "direct"]
    r = await tools.snapshot_mentions(None, 25, True, False, False, 160)
    assert [m["text"] for m in r["mentions"]] == ["direct"]
    r = await tools.snapshot_mentions(str(fake.messages[0]["id"]), 25, False, False, True, 160)
    assert r["count"] == 2


# ----------------------------------------------------------------- base tools
async def test_read_pages_backwards_and_forwards(fake, tools):
    ids = [fake.say(GENERAL) for _ in range(10)]
    r = await tools.messages_read("general", None, None, None, None, 4, 500)
    assert [m["id"] for m in r["messages"]] == ids[-4:] and r["more_older"]
    r = await tools.messages_read("general", None, None, None, str(ids[-4]), 4, 500)
    assert [m["id"] for m in r["messages"]] == ids[2:6]
    r = await tools.messages_read("general", None, None, str(ids[1]), str(ids[5]), 25, 500)
    assert [m["id"] for m in r["messages"]] == ids[2:5] and not r["more_newer"]
    r = await tools.messages_read("general", None, None, str(ids[1]), None, 3, 500)
    assert [m["id"] for m in r["messages"]] == ids[2:5] and r["more_newer"]


async def test_read_up_to_a_time(fake, tools):
    old = [fake.say(GENERAL, ago=9000 - i) for i in range(5)]
    fake.say(GENERAL, ago=60)
    r = await tools.messages_read("general", None, None, None, "1h", 3, 500)
    assert [m["id"] for m in r["messages"]] == old[-3:] and r["more_older"]
    r = await tools.messages_read("general", None, None, None, "10s", 25, 500)
    assert r["count"] == 6 and not r["more_older"]


async def test_read_a_topic_that_was_resolved_since(fake, tools):
    fake.say(GENERAL, topic="✔ install help")
    r = await tools.messages_read("general", "install help", None, None, None, 25, 500)
    assert r["count"] == 1 and r["topic"] == "✔ install help"


async def test_read_a_dm(fake, tools):
    fake.say((ME, ANN), ANN, text="hi")
    fake.say((ME, BEN), BEN, text="other")
    r = await tools.messages_read(None, None, ["Ann Example"], None, None, 25, 500)
    assert [m["text"] for m in r["messages"]] == ["hi"]
    with pytest.raises(ToolFailure):
        await tools.messages_read("general", None, ["Ann Example"], None, None, 25, 500)


async def test_message_by_link_with_context(fake, tools):
    ids = [fake.say(DEV, topic="pump (beta) v1.2", text=f"m{i}") for i in range(5)]
    fake.say(DEV, topic="other")
    link = (await tools.topics_list("dev talk", "pump", 5))["topics"][0]["link"]
    assert link.endswith(f"#narrow/channel/2-dev-talk/topic/pump.20.28beta.29.20v1.2E2/near/{ids[-1]}")
    r = await tools.message_get(link.replace(str(ids[-1]), str(ids[2])), 1)
    assert r["message"]["text"] == "m2"
    assert [m["id"] for m in r["before"] + r["after"]] == [ids[1], ids[3]]


async def test_search(fake, tools):
    fake.say(DEV, text="battery drain on the phone", ago=9000)
    fake.say(DEV, BEN, text="battery again")
    fake.say((ME, ANN), ANN, text="battery, privately")
    r = await tools.search_messages("battery", None, None, None, None, None, "public", 20, 300)
    assert [m["text"] for m in r["messages"]] == ["battery again", "battery drain on the phone"]
    assert r["messages"][0]["channel"] == "dev talk"
    assert (await tools.search_messages("battery", None, None, None, "1h", None, "public", 20, 300))["count"] == 1
    assert (await tools.search_messages("battery", None, None, "Ann Example", None, None, "mine", 20, 300))["count"] == 1
    with pytest.raises(ToolFailure):
        await tools.search_messages(" ", None, None, None, None, None, "public", 20, 300)


async def test_snapshot_messages(fake, tools):
    a = fake.say(GENERAL, topic="x", text="one")
    fake.say(GENERAL, HOOK, topic="x", text="two")
    c = fake.say(GENERAL, BEN, topic="y", text="three")
    r = await tools.snapshot_messages("general", str(a), None, None, 25, None, True, None, 200, "messages")
    assert [m["id"] for m in r["messages"]] == [c] and r["scanned"] == 2 and r["next_after"] == c
    r = await tools.snapshot_messages("general", "1h", None, "x", 25, None, False, None, 200, "count")
    assert r["count"] == 2
    r = await tools.snapshot_messages("general", str(c), None, None, 25, None, False, None, 200, "messages")
    assert r["count"] == 0 and r["next_after"] == c


async def test_names(fake, tools):
    r = await tools.channels_list(None, False, 200)
    assert [c["name"] for c in r["channels"]] == ["team", "general", "commits", "dev talk"]
    assert "example.com" not in json.dumps(await tools.users_search("example", 20, True))
    with pytest.raises(ToolFailure, match="close names: general"):
        await tools.messages_read("generall", None, None, None, None, 5, 100)
    fake.users[13] = ("Ann Example", False)
    tools.d.refreshed_at = None
    with pytest.raises(ToolFailure, match="2 people"):
        await tools.messages_read(None, None, ["Ann Example"], None, None, 5, 100)


# ---------------------------------------------------------------- public only
async def test_public_only_never_shows_dms_or_private_channels(fake, tmp_path):
    t = make_tools(fake, tmp_path, public_only=True)
    fake.say(GENERAL, flags=[])
    private = fake.say(TEAM, flags=["mentioned"])
    dm = fake.say((ME, ANN), ANN, flags=[])
    assert (await activity(t, scope="all"))["count"] == 1
    assert (await t.snapshot_unread(False, True, True, **SHAPE))["totals"]["messages"] == 1
    assert (await t.snapshot_unread(True, True, True, **SHAPE))["totals"]["messages"] == 0
    assert (await t.snapshot_mentions(None, 25, False, False, True, 100))["count"] == 0
    assert (await t.search_messages("hello", None, None, None, None, None, "mine", 20, 100))["count"] == 1
    assert "team" not in json.dumps(await t.channels_list(None, False, 200))
    for call in (t.message_get(str(private), 0), t.message_get(str(dm), 0),
                 t.messages_read(None, None, ["Ann Example"], None, None, 5, 100),
                 t.messages_read("team", None, None, None, None, 5, 100)):
        with pytest.raises(ToolFailure):
            await call


async def test_status_reports_a_problem_instead_of_failing(fake, tools):
    import httpx
    fake.fail = [httpx.Response(401, json={"result": "error", "msg": "Invalid API key", "code": "INVALID_API_KEY"})]
    r = await tools.snapshot_status()
    assert not r["ok"] and "Invalid API key" in r["problem"]
    assert (await tools.snapshot_status())["ok"]
