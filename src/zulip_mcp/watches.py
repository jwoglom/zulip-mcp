"""Named watches on disk: what to look at and how far the last run got. No message text."""

from __future__ import annotations

import json
import logging
import os
import tempfile

log = logging.getLogger("zulip_mcp")


class Watches:
    def __init__(self, state_dir: str):
        self.path = os.path.join(state_dir, "watches.json")
        self.data: dict[str, dict] = {}
        self.persistent = False
        try:
            os.makedirs(state_dir, exist_ok=True)
            tempfile.NamedTemporaryFile(dir=state_dir).close()
            self.persistent = True
        except OSError as exc:
            log.warning("state dir %s not writable (%s): watches kept in memory only", state_dir, exc)
        if self.persistent and os.path.exists(self.path):
            try:
                with open(self.path) as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    self.data = loaded
            except (OSError, ValueError) as exc:
                # Keep the unreadable file: the next save would otherwise replace it.
                os.replace(self.path, self.path + ".bad")
                log.warning("could not read %s (%s): moved aside, starting with no watches", self.path, exc)

    def save(self) -> None:
        if not self.persistent:
            return
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.path), prefix=".watches.")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(self.data, f, separators=(",", ":"), sort_keys=True)
            os.replace(tmp, self.path)
        except OSError:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
