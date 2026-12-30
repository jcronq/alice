"""When somebody was on the phone, for Alice's daemon: she writes them the minutes.

One small file per call that got connected, ``talk-<id>.json`` in the folder the two
share: written when the call begins, completed when it is over, and removed by the daemon
(alice_speaking/call_minutes.py). A file, so that nothing is lost while one of the two is
being restarted; the word on ``wake.sock`` only saves waiting. What was said isn't in it.
That is in the chat.
"""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("alice-console.calls")

FILES = "talk-*.json"
KEEP_S = 86400.0             # nobody has taken it for this long: her daemon is from before this


class Talk:
    def __init__(self, folder: Path, person: str, tell: Callable[..., bool], *, opening: str = "") -> None:
        self.id = f"talk-{uuid.uuid4().hex}"
        self._path = folder / f"{self.id}.json"
        self._tell = tell
        self._doc: dict[str, Any] = {"id": self.id, "person": person, "opening": opening}

    def begin(self, *, opening: "str | None" = None) -> None:
        """The two are connected. ``opening``: what stands here for why she calls."""
        if opening is not None:
            self._doc["opening"] = opening
        self._doc["began"] = time.time()
        self._write()

    def over(self, why: str) -> None:
        """Nobody is on the line any more. The last words may still be on their way to the chat."""
        self._doc |= {"ended": time.time(), "why": why}

    def close(self) -> None:
        """…and now they are there."""
        if "began" in self._doc:
            self._doc["closed"] = time.time()
            self._write()

    def _write(self) -> None:
        try:
            _put(self._path, self._doc)
        except OSError as e:
            log.warning("calls: couldn't note the call for the minutes (%s)", type(e).__name__)
            return
        self._tell(op="talk")


def _put(path: Path, doc: dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
        json.dump(doc, fh)
    os.replace(tmp, path)


def close_left_over(folder: Path) -> None:
    """Nobody is on the phone yet: what looks like a call is one that a crash ended."""
    for path in folder.glob(FILES):
        try:
            if time.time() - path.stat().st_mtime > KEEP_S:
                path.unlink()
                continue
            doc = json.loads(path.read_text())
            if "closed" not in doc:
                now = time.time()
                _put(path, {**doc, "ended": now, "closed": now, "why": "crash"})
        except (OSError, ValueError, TypeError) as e:
            log.warning("calls: %s can't be used (%s)", path.name, type(e).__name__)
