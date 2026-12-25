import pytest

from zulip_mcp.cursor import parse_cursor
from zulip_mcp.text import message_id_from, readable, topic_link


@pytest.mark.parametrize("raw,shown", [
    ("@**Ann Example|10** and @_**Ben Example** hi", "@Ann Example and @Ben Example hi"),
    ("ask @*maintainers* in #**dev talk>pumps**", "ask @maintainers in #dev talk>pumps"),
    ("log: [device.txt](/user_uploads/2/ab/x/device.txt)", "log: [file: device.txt]"),
    ("![](https://chat.example.com/user_uploads/2/a.png)", "[file: upload]"),
    ("```quote\nsome\nold text\n```\nmy reply", "> some old text\n\nmy reply"),
    ("````quote\n```py\nx\n```\n````\nok", "> ```py x ```\n\nok"),
    ("```\ncode @**stays**\n```", "```\ncode @stays\n```"),
])
def test_readable(raw, shown):
    assert readable(raw) == shown


def test_long_quotes_are_cut():
    assert len(readable("```quote\n" + "word " * 100 + "\n```\nyes")) < 100


def test_cursors():
    assert parse_cursor("1234").message_id == 1234
    assert parse_cursor("2h", now=10_000).time == 2800
    assert parse_cursor("2026-01-01T00:00:00Z").time == parse_cursor("2026-01-01").time
    assert parse_cursor("") is None
    with pytest.raises(ValueError):
        parse_cursor("yesterday")


def test_links():
    url = topic_link("https://chat.example.com", 5, "a.b c", "x/y? ✔", 77)
    assert url == "https://chat.example.com/#narrow/channel/5-a.2Eb-c/topic/x.2Fy.3F.20.E2.9C.94/near/77"
    assert message_id_from(url) == 77 and message_id_from("77") == 77
    with pytest.raises(ValueError):
        message_id_from("https://chat.example.com/")
