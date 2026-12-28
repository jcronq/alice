"""What every reader and writer provides, and the checks they share."""

from __future__ import annotations

import os
import pathlib
import re
import secrets
from dataclasses import dataclass
from typing import Any, Iterable, Optional, Protocol

from .conversation import Conversation, Step

_SAFE_ID = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")


@dataclass(frozen=True)
class Source:
    """One stored session at one moment. ``fingerprint`` says which: harnesses
    only ever add to a session, so an earlier state can still be read."""

    harness: str
    session_id: str
    path: pathlib.Path
    fingerprint: str


class Reader(Protocol):
    """One harness's stored sessions. Readers only ever read."""

    harness: str

    def find(self, session_id: str, cwd: str) -> Optional[Source]:
        """The session with this id **that belongs to ``cwd``**, or None.

        The working directory is what keeps the harnesses' sessions apart
        (speaking, thinking, each project). An id from another one is not
        found, so an import opens nothing the source harness would not have
        resumed in the same place."""

    def at_path(self, path: pathlib.Path, session_id: str) -> Optional[Source]:
        """The session in a file somebody named, or None if it is not ours."""

    def read(self, source: Source) -> Conversation:
        """The session as it was at ``source.fingerprint``."""


@dataclass(frozen=True)
class Draft:
    """What a writer is to store: a summary, then steps."""

    harness: str  # where it comes from
    cwd: str
    summary: str
    steps: list[Step]
    # Put it behind this session's own entries instead of starting empty.
    after: Optional[Source] = None


class Writer(Protocol):
    """Stores a conversation as a new session. Never touches an existing one."""

    harness: str

    def write(self, draft: Draft) -> Source: ...


def safe_id(session_id: str) -> bool:
    """Fit to be part of a file name or pattern."""
    return bool(_SAFE_ID.fullmatch(session_id)) and len(session_id) <= 200


def same_dir(a: str, b: str) -> bool:
    return bool(a and b) and os.path.realpath(a) == os.path.realpath(b)


def file_fingerprint(path: pathlib.Path) -> str:
    st = path.stat()
    return f"{st.st_size}:{st.st_mtime_ns}"


def fingerprint_size(fingerprint: str) -> int:
    return int(fingerprint.split(":", 1)[0])


def create_file(path: pathlib.Path, lines: Iterable[str]) -> None:
    """A new file, whole or not at all, readable by the owner only."""
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as fh:
            for line in lines:
                fh.write(line + "\n")
        os.link(tmp, path)  # fails if there is such a file already
    finally:
        tmp.unlink(missing_ok=True)


class CallIds:
    """Tool call ids every provider takes: up to 40 plain characters, each used
    once. Usable ids stay as they are."""

    def __init__(self, taken: Iterable[Any] = ()) -> None:
        self._taken = {str(t) for t in taken}

    def new(self, call_id: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", call_id) or call_id in self._taken:
            call_id = "call_" + secrets.token_hex(10)
        self._taken.add(call_id)
        return call_id


def tool_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", name)[:64] or "tool"
