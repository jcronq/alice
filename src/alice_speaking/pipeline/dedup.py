"""Envelope timestamp dedup.

signal-cli can redeliver messages on reconnect; signal-daemon.log can have
duplicate lines after certain recovery paths. The byte offset tracks
position in the log, but a second independent check on the envelope timestamp
is a cheap defense against replay.

Kept small and bounded: last N timestamps in memory, mirrored to disk so dedup
survives restarts.

Replay floor: once the window is full, anything OLDER than the oldest
remembered timestamp is also treated as seen. Without it, a full re-read
of signal-daemon.log (the receiver resets its byte offset to 0 when the
log shrinks) replays every envelope older than the window as brand-new
inbound — the 2026-12-19 restart flood (~3500 historical messages).
"""

from __future__ import annotations

import logging
import pathlib
from collections import deque

log = logging.getLogger(__name__)


class DedupStore:
    def __init__(self, path: pathlib.Path, capacity: int = 1000) -> None:
        self.path = path
        self.capacity = capacity
        self._seen: set[int] = set()
        self._order: deque[int] = deque(maxlen=capacity)
        self.replays_dropped = 0
        self._load()

    def _floor(self) -> int | None:
        if len(self._order) < self.capacity:
            return None
        return min(self._order)

    def seen(self, timestamp: int) -> bool:
        if timestamp in self._seen:
            return True
        floor = self._floor()
        if floor is not None and timestamp < floor:
            self.replays_dropped += 1
            if self.replays_dropped == 1 or self.replays_dropped % 500 == 0:
                log.warning(
                    "dedup: dropping replayed envelope ts=%d older than the "
                    "dedup window floor %d (%d dropped so far)",
                    timestamp,
                    floor,
                    self.replays_dropped,
                )
            return True
        return False

    def mark(self, timestamp: int) -> None:
        if timestamp in self._seen:
            return
        if len(self._order) == self.capacity:
            evicted = self._order.popleft()
            self._seen.discard(evicted)
        self._order.append(timestamp)
        self._seen.add(timestamp)
        self._append_to_disk(timestamp)

    def _load(self) -> None:
        if not self.path.is_file():
            return
        for raw in self.path.read_text().splitlines()[-self.capacity :]:
            raw = raw.strip()
            if not raw:
                continue
            try:
                ts = int(raw)
            except ValueError:
                continue
            if ts not in self._seen:
                self._seen.add(ts)
                self._order.append(ts)

    def _append_to_disk(self, timestamp: int) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a") as f:
            f.write(f"{timestamp}\n")
        # Compact occasionally so the file doesn't grow unbounded.
        if len(self._order) >= self.capacity:
            self._compact()

    def _compact(self) -> None:
        if not self.path.is_file():
            return
        # Only keep the current in-memory window.
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text("\n".join(str(ts) for ts in self._order) + "\n")
        tmp.replace(self.path)
