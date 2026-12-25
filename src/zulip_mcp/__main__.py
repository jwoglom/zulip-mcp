"""Entry point: zulip-mcp, or zulip-mcp --check to test the key and exit."""

from __future__ import annotations

import asyncio
import logging
import sys

import uvicorn

from .config import Settings
from .directory import MIN_FEATURE_LEVEL, Directory
from .server import build_app, build_mcp
from .tools import Tools
from .watches import Watches
from .zulipapi import ReadOnlyZulip, ZulipError

log = logging.getLogger("zulip_mcp")


async def startup_check(d: Directory) -> None:
    """Exit on a key Zulip refuses; carry on if Zulip is only unreachable (tools retry)."""
    try:
        await d.identify()
    except ZulipError as exc:
        if exc.bad_credentials:
            raise SystemExit(f"Zulip refused the key: {exc}") from None
        log.warning("could not check the key yet: %s", exc)
        return
    if d.server["feature_level"] < MIN_FEATURE_LEVEL:
        raise SystemExit(f"{d.server['name']} runs Zulip {d.server['version']}; this needs Zulip 12 or newer")
    log.info("key ok: %s, a %s%s in %s", d.me["name"], d.me["role"], " bot" if d.me["is_bot"] else "", d.server["name"])


async def check(tools: Tools) -> int:
    """Exercise every request shape against the live server and print counts only, never message text."""
    await startup_check(tools.d)
    try:
        await tools.d.ensure()
    except ZulipError as exc:
        raise SystemExit(f"FAILED: {exc}") from None
    print(f"channels: {len(tools.d.channels)} readable, {sum(c['subscribed'] for c in tools.d.channels.values())} subscribed")
    shape = {"mode": "counts", "per_topic": 1, "max_topics": 1, "max_chars": 20}
    failed = 0
    steps = {
        "activity, last 24h, all channels": lambda: tools.snapshot_activity("24h", None, "all", True, False, **shape),
        "unread": lambda: tools.snapshot_unread(False, True, False, **shape),
        "mentions": lambda: tools.snapshot_mentions(None, 5, False, False, True, 20),
        "search": lambda: tools.search_messages("the", None, None, None, None, None, "public", 5, 20),
    }
    busiest = max(tools.d.channels.values(), key=lambda c: c["weekly_messages"] or 0, default=None)
    if busiest:
        steps["topics of one channel"] = lambda: tools.topics_list(str(busiest["id"]), None, 5)
        steps["messages of one channel"] = lambda: tools.messages_read(str(busiest["id"]), None, None, None, None, 5, 20)
    for name, step in steps.items():
        try:
            r = await step()
            print(f"ok      {name}: {r.get('count', (r.get('totals') or {}).get('messages'))}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAILED  {name}: {exc}")
    return 1 if failed else 0


def main() -> None:
    s = Settings.from_env()
    logging.basicConfig(level=s.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # httpx logs whole request URLs, which hold search terms and names.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    zulip = ReadOnlyZulip(s.site, s.email, s.api_key, requests_per_minute=s.requests_per_minute)
    directory = Directory(zulip, public_only=s.public_only)
    tools = Tools(zulip, directory, Watches(s.state_dir), s.site)
    if "--check" in sys.argv[1:]:
        raise SystemExit(asyncio.run(check(tools)))
    app = build_app(build_mcp(tools), s.auth_token, lambda: startup_check(directory))
    log.info("starting on %s:%d for %s (auth %s)", s.host, s.port, s.site, "bearer" if s.auth_token else "DISABLED")
    # Request paths can carry the token (/<token>/mcp); never log them.
    uvicorn.run(app, host=s.host, port=s.port, log_level="info", access_log=False, server_header=False,
                proxy_headers=False, lifespan="on")


if __name__ == "__main__":
    main()
