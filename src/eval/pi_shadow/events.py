"""Which turns are shadowed: the ones Jason started himself, alone with Alice.

Read from the speaking daemon's event log, which names the sender of every turn.
Everything else is let pass: groups, other people, surfaces, finished jobs,
calls, and console messages somebody else may have spoken.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
from dataclasses import dataclass
from typing import Any, Collection, Iterator, Optional

from alice_speaking._dispatch import _chat_surface_thread, _is_chat_surface
from alice_speaking.retrieval.cue_query import SHARED_VOICE_MODES

_STARTS = {"signal_turn_start": "signal", "surface_dispatch": "console"}
_ENDS = {"signal_turn_end", "surface_turn_end"}


@dataclass
class Turn:
    turn_id: str
    channel: str  # "signal" | "console"
    marker: str  # stands in the turn's prompt and in no other's
    started: float
    ended: float = 0.0
    session_id: str = ""
    voice_mode: Optional[str] = None
    error: Optional[str] = None


def _front(body: str, key: str) -> Optional[str]:
    m = re.search(rf"^{key}:\s*(\S+)\s*$", body.split("\n---", 1)[0], re.M)
    return m.group(1).strip("\"'") if m else None


class TurnReader:
    """Feed it the log's lines; it returns each finished turn of the owner."""

    def __init__(self, *, owner: str, name: str, addresses: Collection[str]) -> None:
        self._owner = {owner.lower(), name.lower()}
        self._name = name
        self._addresses = set(addresses)
        self._open: dict[str, Turn] = {}

    def feed(self, line: str) -> Optional[Turn]:
        if '"turn_id"' not in line:
            return None
        try:
            row = json.loads(line)
        except ValueError:
            return None
        turn_id, event = row.get("turn_id"), row.get("event")
        if event in _STARTS:
            turn = self._signal(row) if event == "signal_turn_start" else self._console(row)
            if turn is not None:
                self._open[turn_id] = turn
            return None
        turn = self._open.get(turn_id)
        if turn is None:
            return None
        if event == "system":
            session = (row.get("data") or {}).get("session_id")
            turn.session_id = str(session or turn.session_id)
        elif event == "result":
            turn.session_id = str(row.get("session_id") or turn.session_id)
        elif event in _ENDS:
            del self._open[turn_id]
            turn.ended, turn.error = float(row["ts"]), row.get("error")
            return turn
        return None

    def _signal(self, row: dict[str, Any]) -> Optional[Turn]:
        if row.get("group_id") is not None or row.get("sender_number") not in self._addresses:
            return None
        return Turn(row["turn_id"], "signal", f"[Signal from {self._name} |", float(row["ts"]))

    def _console(self, row: dict[str, Any]) -> Optional[Turn]:
        body = str(row.get("body") or "")
        if not _is_chat_surface(body) or _chat_surface_thread(body) is not None:
            return None
        voice_mode = _front(body, "voice_mode")
        speaker = (_front(body, "speaker") or "").lower().removeprefix("probably:")
        # Typed text and a clip too short to tell are his: it is his console.
        if voice_mode in SHARED_VOICE_MODES or (speaker and speaker not in {*self._owner, "short"}):
            return None
        return Turn(
            row["turn_id"], "console", str(row["surface_id"]), float(row["ts"]), voice_mode=voice_mode
        )


class Follower:
    """New lines of a growing file, also when it is rotated or cut."""

    def __init__(self, path: pathlib.Path, *, from_start: bool = False) -> None:
        self._path = path
        self._fh: Any = None
        self._rest = b""
        self._open(0 if from_start else None)

    def _open(self, at: Optional[int]) -> None:
        try:
            self._fh = self._path.open("rb")
        except FileNotFoundError:
            self._fh = None
            return
        self._fh.seek(*((0, os.SEEK_END) if at is None else (at,)))
        self._rest = b""

    def lines(self) -> Iterator[str]:
        if self._fh is None:
            self._open(0)
            if self._fh is None:
                return
        yield from self._new()
        try:
            now = self._path.stat()
        except FileNotFoundError:
            return
        if now.st_ino != os.fstat(self._fh.fileno()).st_ino or now.st_size < self._fh.tell():
            self._fh.close()
            self._open(0)
            if self._fh is not None:
                yield from self._new()

    def _new(self) -> Iterator[str]:
        for line in self._fh:
            line = self._rest + line
            self._rest = b""
            if line.endswith(b"\n"):
                yield line.decode("utf-8", "replace")
            else:
                self._rest = line


def find(path: pathlib.Path, reader: TurnReader, turn_id: str) -> Optional[Turn]:
    """One past turn, by id. Whether it is one of the owner's is checked too."""
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if turn_id in line and (turn := reader.feed(line)) is not None:
                return turn
    return None
