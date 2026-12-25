"""Settings from the environment."""

from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlsplit

MIN_AUTH_TOKEN_LEN = 32


@dataclass
class Settings:
    site: str
    email: str
    api_key: str
    auth_token: str | None = None      # bearer token clients must send; None only with MCP_AUTH_DISABLED=1
    public_only: bool = False
    host: str = "0.0.0.0"
    port: int = 8080
    state_dir: str = "/data"
    requests_per_minute: int = 60
    log_level: str = "INFO"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        env = dict(os.environ if env is None else env)

        def required(name: str) -> str:
            v = (env.get(name) or "").strip()
            if not v:
                raise SystemExit(f"{name} is not set")
            return v

        site = required("ZULIP_SITE").rstrip("/")
        parts = urlsplit(site)
        if parts.scheme != "https" or not parts.hostname or parts.path or parts.query or parts.username:
            raise SystemExit("ZULIP_SITE must be an https:// address with no path, like https://example.zulipchat.com")
        auth = (env.get("MCP_AUTH_TOKEN") or "").strip() or None
        disabled = (env.get("MCP_AUTH_DISABLED") or "") == "1"
        if not disabled and (auth is None or len(auth) < MIN_AUTH_TOKEN_LEN):
            raise SystemExit(f"MCP_AUTH_TOKEN must be set and at least {MIN_AUTH_TOKEN_LEN} characters "
                             "(MCP_AUTH_DISABLED=1 for local testing only)")
        return cls(
            site=site,
            email=required("ZULIP_EMAIL"),
            api_key=required("ZULIP_API_KEY"),
            auth_token=None if disabled else auth,
            public_only=(env.get("ZULIP_PUBLIC_ONLY") or "") == "1",
            host=env.get("MCP_HOST") or "0.0.0.0",
            port=int(env.get("MCP_PORT") or 8080),
            state_dir=env.get("ZULIP_MCP_STATE_DIR") or "/data",
            requests_per_minute=int(env.get("ZULIP_REQUESTS_PER_MINUTE") or 60),
            log_level=(env.get("LOG_LEVEL") or "INFO").upper(),
        )
