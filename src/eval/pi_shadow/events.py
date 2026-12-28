"""Which turns are shadowed: the ones the owner started himself, in private.

Read from the speaking daemon's event log, which names the sender of every turn.
Everything else is let pass: groups, other people, surfaces, finished jobs,
calls, and console messages somebody else may have spoken.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
from dataclasses import dataclass, replace
from typing import Any, Collection, Iterator, Optional, Union

from alice_speaking._dispatch import _chat_surface_thread, _is_chat_surface
from alice_speaking.internal.chat_inject import INJECT_KEY
from alice_speaking.retrieval.cue_query import SHARED_VOICE_MODES

_STARTS = {"signal_turn_start": "signal", "surface_dispatch": "console"}
_ENDS = {"signal_turn_end", "surface_turn_end"}
#: Most lines of the log are something else and need not be parsed.
_EVENT = re.compile(
    r'"event": "(?:signal_turn_start|surface_dispatch|signal_turn_end|surface_turn_end|result|daemon_start'
    r'|mid_turn_drained|cli_turn_start|viewer_chat_turn_start|context_compaction_start|context_compaction|system", "subtype": "init)"'
)
_TS = re.compile(rb'\{"ts": ([\d.]+)')

#: Marker of a turn that is a follow-up by itself.
FOLLOW_UP = "follow-up"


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
    #: Other than Speaking's own session: see :mod:`.starts`.
    start: str = ""

    @property
    def variant(self) -> str:
        return f"after-{self.start}" if self.start else ""


@dataclass
class Compaction:
    """Speaking condensed her session and went on in a new one."""

    turn_id: str
    started: float
    ended: float = 0.0
    session_id: str = ""  # the old one
    channel: str = "compaction"
    variant: str = "condense"


Job = Union[Turn, Compaction]


def _front(body: str, key: str) -> Optional[str]:
    m = re.search(rf"^{key}:\s*(\S+)\s*$", body.split("\n---", 1)[0], re.M)
    return m.group(1).strip("\"'") if m else None


@dataclass
class Message:
    """One or more of the owner's messages that came in together."""

    turn_id: str
    count: int
    at: float
    left_out: str = ""  # the rule, if they get no try
    joined: bool = False  # they came into a turn that was running


class TurnReader:
    """Feed it the log's lines; it returns the jobs that are ready: each
    finished turn of the owner, each follow-up of his in somebody else's turn,
    and each time Speaking condensed her session. ``messages`` has all he wrote."""

    def __init__(self, *, owner: str, name: str, addresses: Collection[str]) -> None:
        self._owner = {owner.lower(), name.lower()}
        self._name = name
        self._addresses = set(addresses)
        self._open: dict[str, Turn] = {}
        self._condensing: dict[str, float] = {}
        self._running = ("", "")  # Speaking's turn and session, whoever it is for
        self._follow_ups: list[tuple[str, Turn]] = []  # with the turn they came into
        self.messages: list[Message] = []

    def feed(self, line: str) -> list[Job]:
        kind = _EVENT.search(line, 0, 200)
        if kind is None:
            return []
        try:
            row = json.loads(line)
        except ValueError:
            return []
        event, turn_id, ts = row.get("event"), str(row.get("turn_id") or ""), float(row.get("ts") or 0)
        if event in _STARTS:
            turn = self._signal(row) if event == "signal_turn_start" else self._console(row)
            if turn is not None:
                self._open[turn_id] = turn
        elif event == "system":
            session = str((row.get("data") or {}).get("session_id") or "")
            self._running = (turn_id, session)
            if turn_id in self._open:
                self._open[turn_id].session_id = session or self._open[turn_id].session_id
        elif event == "result":
            session = str(row.get("session_id") or "")
            if turn_id in self._open:
                self._open[turn_id].session_id = session or self._open[turn_id].session_id
            return self._end_follow_ups(turn_id, ts, session)
        elif event in ("cli_turn_start", "viewer_chat_turn_start"):
            if str(row.get("display_name") or "").lower() in self._owner:
                self.messages.append(Message(turn_id, 1, ts, "typed in a terminal"))
        elif event == "mid_turn_drained":
            self._joined(str(row.get("channel") or ""), int(row.get("count") or 0), ts)
        elif event in _ENDS and turn_id in self._open:
            turn = self._open.pop(turn_id)
            turn.ended, turn.error = ts, row.get("error")
            return [turn]
        elif event == "context_compaction_start":
            self._condensing = {turn_id: ts}
        elif event == "context_compaction":
            started = self._condensing.pop(turn_id, ts - 600)
            return [Compaction(turn_id, started, ts, str(row.get("previous_session_id") or ""))]
        elif event == "daemon_start":  # turns it cut off have no end
            jobs: list[Job] = [replace(t, ended=ts, error="cut off") for t in self._open.values()]
            self._open.clear()
            return [*jobs, *self._end_follow_ups(self._running[0], ts, "")]
        return []

    def running(self) -> set[str]:
        """The turns Speaking has not finished."""
        return {*self._open, *(t.turn_id for _, t in self._follow_ups)}

    def _signal(self, row: dict[str, Any]) -> Optional[Turn]:
        if row.get("sender_number") not in self._addresses:
            return None
        at, count = float(row["ts"]), int(row.get("message_count") or 1)
        if row.get("group_id") is not None:
            self.messages.append(Message(row["turn_id"], count, at, "in a group"))
            return None
        self.messages.append(Message(row["turn_id"], count, at))
        return Turn(row["turn_id"], "signal", f"[Signal from {self._name} |", at)

    def _console(self, row: dict[str, Any]) -> Optional[Turn]:
        body = str(row.get("body") or "")
        if not _is_chat_surface(body) or _chat_surface_thread(body) is not None:
            return None
        voice_mode = _front(body, "voice_mode")
        speaker = (_front(body, "speaker") or "").lower().removeprefix("probably:")
        at, left_out = float(row["ts"]), ""
        # Typed text and a clip too short to tell are his: it is his console.
        if speaker and speaker not in {*self._owner, "short"}:
            if speaker not in ("unknown", "multiple") and not speaker.startswith("unconfirmed"):
                return None  # somebody else's
            left_out = "voice not recognised as his alone"
        elif voice_mode in SHARED_VOICE_MODES:
            left_out = "said with others in the room"
        self.messages.append(Message(row["turn_id"], 1, at, left_out))
        if left_out:
            return None
        return Turn(row["turn_id"], "console", str(row["surface_id"]), at, voice_mode=voice_mode)

    # -- messages that came into a running turn ---------------------------

    def _joined(self, channel: str, count: int, ts: float) -> None:
        signal = channel.removeprefix("signal:") in self._addresses
        if not signal and channel != INJECT_KEY:
            return
        if self._open:  # his own turn: pi gets them in it, see :mod:`.turn`
            self.messages.append(Message(next(reversed(self._open)), count, ts, joined=True))
            return
        into, session = self._running
        turn_id = f"{into}-f{1 + sum(t == into for t, _ in self._follow_ups)}"
        self.messages.append(Message(turn_id, count, ts))
        turn = Turn(turn_id, "signal" if signal else "console", FOLLOW_UP, ts, session_id=session)
        self._follow_ups.append((into, turn))

    def _end_follow_ups(self, into: str, ts: float, session: str) -> list[Job]:
        ready = [t for i, t in self._follow_ups if i == into]
        self._follow_ups = [(i, t) for i, t in self._follow_ups if i != into]
        return [replace(t, ended=ts, session_id=session or t.session_id) for t in ready]


class Follower:
    """New lines of a growing file, also when it is rotated or cut."""

    def __init__(self, path: pathlib.Path, *, from_start: bool = False) -> None:
        self.path = path
        self._fh: Any = None
        self._rest = b""
        self._open(0 if from_start else None)

    def _open(self, at: Optional[int]) -> None:
        try:
            self._fh = self.path.open("rb")
        except FileNotFoundError:
            self._fh = None
            return
        self._fh.seek(*((0, os.SEEK_END) if at is None else (at,)))
        self._rest = b""

    def position(self) -> int:
        return self._fh.tell() if self._fh is not None else 0

    def lines(self) -> Iterator[str]:
        if self._fh is None:
            self._open(0)
            if self._fh is None:
                return
        yield from self._new()
        try:
            now = self.path.stat()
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


def _lines_since(path: pathlib.Path, since: float, end: Optional[int] = None) -> Iterator[str]:
    with path.open("rb") as fh:
        left = end if end is not None else os.fstat(fh.fileno()).st_size
        for raw in fh:
            left -= len(raw)
            if left < 0:
                return
            at = _TS.match(raw)
            if at is None or float(at[1]) >= since:
                yield raw.decode("utf-8", "replace")


def read_since(
    path: pathlib.Path, reader: TurnReader, since: float, end: Optional[int] = None
) -> list[Job]:
    """The jobs from then on. ``reader.messages`` has the messages after it."""
    return [job for line in _lines_since(path, since, end) for job in reader.feed(line)]


def find(path: pathlib.Path, reader: TurnReader, turn_id: str) -> Optional[Turn]:
    """One past turn, by id. Whether it is one of the owner's is checked too."""
    for line in _lines_since(path, 0):
        for job in reader.feed(line):
            if isinstance(job, Turn) and job.turn_id == turn_id:
                return job
    return None


def find_compaction(
    path: pathlib.Path, reader: TurnReader, turn_id: str
) -> tuple[Optional[Compaction], Optional[Turn]]:
    """A past one by id, or the ``last``, and the owner's first turn after it."""
    found: Optional[Compaction] = None
    after: Optional[Turn] = None
    for job in read_since(path, reader, 0):
        if isinstance(job, Compaction):
            if turn_id in (job.turn_id, "last"):
                found, after = job, None
        elif found and after is None and job.started >= found.ended:
            after = job
    return found, after
