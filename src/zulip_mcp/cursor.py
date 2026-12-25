"""Points in Zulip history.

Zulip message IDs are integers that rise across the whole organization, so one
ID marks a place in every channel at once. A cursor is such an ID, or a time.
"""

from __future__ import annotations

import datetime as dt
import re
import time
from dataclasses import dataclass

_RELATIVE = re.compile(r"^(\d+)\s*([smhdw])$")
_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days", "w": "weeks"}


@dataclass(frozen=True)
class Cursor:
    message_id: int | None = None
    time: float | None = None

    def is_before(self, msg: dict) -> bool:
        """msg comes after this point."""
        if self.message_id is not None:
            return msg["id"] > self.message_id
        return msg["timestamp"] >= self.time

    def is_after(self, msg: dict) -> bool:
        """msg comes before this point."""
        if self.message_id is not None:
            return msg["id"] < self.message_id
        return msg["timestamp"] < self.time

    def anchor(self) -> dict:
        if self.message_id is not None:
            return {"anchor": str(self.message_id)}
        return {"anchor": "date", "anchor_date": dt.datetime.fromtimestamp(self.time, dt.timezone.utc).isoformat()}

    def shown(self) -> int | str:
        return self.message_id if self.message_id is not None else iso(self.time)


def iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return dt.datetime.fromtimestamp(int(ts), dt.timezone.utc).isoformat().replace("+00:00", "Z")


def parse_cursor(value: object, field: str = "after", now: float | None = None) -> Cursor | None:
    """Message ID, ISO-8601 time or date, or age ('30m', '6h', '2d'). None for empty."""
    if value is None or value == "":
        return None
    s = str(value).strip()
    if s.isdigit():
        return Cursor(message_id=int(s))
    m = _RELATIVE.match(s.lower())
    if m:
        delta = dt.timedelta(**{_UNITS[m.group(2)]: int(m.group(1))})
        return Cursor(time=(time.time() if now is None else now) - delta.total_seconds())
    try:
        t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"{field}: expected a message ID, ISO-8601 time or age like '6h', got {s!r}") from None
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return Cursor(time=t.timestamp())
