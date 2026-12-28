"""What every reader provides, and the checks they share."""

from __future__ import annotations

import os
import pathlib
import re
from dataclasses import dataclass
from typing import Optional, Protocol

from .conversation import Conversation

_SAFE_ID = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")


@dataclass(frozen=True)
class Source:
    """One stored session. ``fingerprint`` changes when the session does."""

    harness: str
    session_id: str
    path: pathlib.Path
    fingerprint: str


class Reader(Protocol):
    """One source harness. Readers only ever read."""

    harness: str

    def find(self, session_id: str, cwd: str) -> Optional[Source]:
        """The session with this id **that belongs to ``cwd``**, or None.

        The working directory is what keeps the harnesses' sessions apart
        (speaking, thinking, each project). An id from another one is not
        found, so an import opens nothing the source harness would not have
        resumed in the same place."""

    def at_path(self, path: pathlib.Path, session_id: str) -> Optional[Source]:
        """The session in a file somebody named, or None if it is not ours."""

    def read(self, source: Source) -> Conversation: ...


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
