"""Which relayed Signal messages this Alice has already taken in.

A relay that forwards a message over A2A and never hears back can't tell
"it was lost" from "only the answer was lost". It may then send the same
message again. This ledger lets the receiving side recognise the repeat
and acknowledge it without running a second turn.

A message is *claimed* while its first copy is still being checked and
*committed* once it is queued for a turn. Commits survive a restart (one
hash per line; no phone numbers and no message text). A claim that ends
without a commit is released, so a later copy is treated as new.
"""

from __future__ import annotations

import hashlib
import logging
import pathlib
from collections import OrderedDict
from typing import Any, Mapping, Optional

log = logging.getLogger(__name__)

# Repeats arrive within minutes; this is weeks of household messages.
CAPACITY = 2000


def forward_key(peer: str, metadata: Mapping[str, Any]) -> Optional[str]:
    """Identity of a relayed Signal message: who relayed it, the Signal
    sender, and the Signal timestamp. ``None`` when it isn't one.

    Scoped by ``peer`` so one caller can't make another's messages look
    like repeats.
    """
    sender = metadata.get("signal_sender")
    try:
        # A protobuf Struct delivers numbers as floats.
        timestamp = int(metadata.get("signal_timestamp") or 0)
    except (TypeError, ValueError, OverflowError):
        return None
    if not sender or timestamp <= 0:
        return None
    return hashlib.sha256(f"{peer}\0{sender}\0{timestamp}".encode()).hexdigest()


class ForwardLedger:
    def __init__(
        self, path: Optional[pathlib.Path] = None, capacity: int = CAPACITY
    ) -> None:
        self.path = pathlib.Path(path) if path is not None else None
        self.capacity = capacity
        self._accepted: OrderedDict[str, None] = OrderedDict()
        self._claimed: set[str] = set()
        self._lines = 0
        #: True when accepted messages are remembered across a restart. Only
        #: then may a relay be told that sending again is safe.
        self.durable = self._load()

    def claim(self, key: str) -> bool:
        """Reserve ``key``; False when it is already claimed or accepted."""
        if key in self._accepted or key in self._claimed:
            return False
        self._claimed.add(key)
        return True

    def release(self, key: str) -> None:
        """Drop a claim that was never committed. No-op after a commit."""
        self._claimed.discard(key)

    def commit(self, key: str) -> None:
        self._claimed.discard(key)
        self._accepted[key] = None
        while len(self._accepted) > self.capacity:
            self._accepted.popitem(last=False)
        if self.path is None:
            return
        try:
            with self.path.open("a", encoding="utf-8") as f:
                f.write(f"{key}\n")
            self._lines += 1
            if self._lines >= 2 * self.capacity:
                self._compact()
        except OSError as exc:
            log.error("a2a forward ledger: write failed: %s", exc)

    def _load(self) -> bool:
        if self.path is None:
            return False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a+", encoding="utf-8") as f:
                f.seek(0)
                keys = f.read().split()
        except (OSError, UnicodeDecodeError) as exc:
            log.error("a2a forward ledger: unusable, repeats not advertised: %s", exc)
            return False
        self._lines = len(keys)
        for key in keys[-self.capacity :]:
            self._accepted[key] = None
        return True

    def _compact(self) -> None:
        assert self.path is not None
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text("".join(f"{k}\n" for k in self._accepted), encoding="utf-8")
        tmp.replace(self.path)
        self._lines = len(self._accepted)


__all__ = ["CAPACITY", "ForwardLedger", "forward_key"]
