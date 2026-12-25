# zulip-mcp

A read-only [MCP](https://modelcontextprotocol.io) server for one Zulip organization, run as the account
whose API key it holds. It has the same kind of `snapshot_*` tools as
[slack-mcp](https://github.com/jwoglom/slack-mcp), adapted to Zulip's channels and topics.

Nothing here can post, react, edit, delete, subscribe or mark anything read. A Zulip API key has no scopes, so
the key itself could; the server is what prevents it:

- It only ever sends `GET`, and only to a fixed list of paths (`READ_PATHS` in `zulipapi.py`). Zulip changes
  nothing on those.
- It doesn't follow redirects, so the key only goes to `ZULIP_SITE`.
- It keeps no message text, in memory or on disk, and never returns email addresses.

It also stays off Zulip's event queue. An open queue counts as an open Zulip session, which can hold back the
account's own notifications.

## Tools

| Tool | What it answers | Zulip requests |
| --- | --- | --- |
| `channels_list` | Channels the account can read | none (cache) |
| `topics_list` | Topics in a channel, most recent first | 1 |
| `messages_read` | A channel, a topic or a DM conversation | 1+ |
| `message_get` | One message in full by ID or Zulip link, with what's around it | 1 or 2 |
| `search_messages` | Keyword search over every public channel's history | 1+ |
| `users_search` | People, by name or ID | none (cache) |
| `snapshot_unread` | What's unread, by channel and topic, with mention counts | 1 per 1,000 unread |
| `snapshot_activity` | What happened since a time, by channel and topic | 1 or 2 per 1,000 new messages |
| `snapshot_watch` | What's new since a named watch last ran; its place is kept in `/data` | as `snapshot_activity` |
| `snapshot_messages` | One channel after a cursor, compact, with filters | 1+ |
| `snapshot_mentions` | Messages that mention the account, and DMs | 1 or 2 |
| `snapshot_status` | Whether Zulip answers, which account this is, rate limit left | none |

Names of people and channels are cached for 15 minutes (3 requests to refresh). Everything else is read from Zulip when asked, so
edits, deletions and moved topics are always current.

Cursors (`after`, `since`, `before`) take a message ID, an ISO-8601 time, or an age like `30m`, `6h`, `2d`.
Zulip's message IDs rise across the whole organization, so one `next_after` works for every channel. When more
is new than fits in one answer, you get the oldest part with `more_newer: true`; ask again from `next_after`.

## Which key to use

| | Your own API key | A generic bot's key |
| --- | --- | --- |
| Public channels, whole history | yes | yes |
| Your unread messages and mentions | yes | no, only the bot's own |
| Your DMs and private channels | yes, unless `ZULIP_PUBLIC_ONLY=1` | no |
| If the key leaks | someone can act as you | someone can act as the bot |
| Visible to other members | no | yes, the bot is listed with you as its owner |

Incoming webhook bots can't read anything. Zulip's limit is 200 requests a minute per account by default, shared
with your own Zulip apps when you use your own key; this server stops itself at 60.

Your key is in Zulip under **Settings > Account & privacy > API key**. Generating a new one there turns the old
one off and logs you out of the mobile app.

## Configuration

| Variable | Default | |
| --- | --- | --- |
| `ZULIP_SITE` | required | `https://` address of the organization |
| `ZULIP_EMAIL` | required | The account's email as `zuliprc` has it |
| `ZULIP_API_KEY` | required | |
| `MCP_AUTH_TOKEN` | required | Bearer token clients must send, 32+ characters. Also accepted as the first path segment (`/<token>/mcp`). `MCP_AUTH_DISABLED=1` turns auth off. |
| `ZULIP_PUBLIC_ONLY` | unset | `1` leaves out DMs and private channels everywhere |
| `ZULIP_REQUESTS_PER_MINUTE` | `60` | The server's own limit |
| `MCP_HOST` / `MCP_PORT` | `0.0.0.0` / `8080` | |
| `ZULIP_MCP_STATE_DIR` | `/data` | Where `watches.json` lives (channel IDs and message IDs only) |
| `LOG_LEVEL` | `INFO` | |

The MCP endpoint is `/mcp` (streamable HTTP, stateless). `GET /healthz` needs no token. Needs Zulip 12 or newer
(Zulip Cloud is).

`zulip-mcp --check` tries every kind of request against the real server and prints counts only, no message text.

## Development

```sh
python -m venv .venv && .venv/bin/pip install -e '.[test]'
.venv/bin/pytest -q
```

The tests run against a fake Zulip in `tests/conftest.py`; they make no network requests. Don't put real
messages or names in them.

## Image

`.github/workflows/docker.yml` tests, then pushes `ghcr.io/jwoglom/zulip-mcp/zulip-mcp` with tags
`main`, `sha-<short>` and, for version tags, `vX.Y.Z` / `X.Y`.
