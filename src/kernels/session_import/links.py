"""Which session is a copy of which, and up to where.

Moving a conversation to another harness makes a copy with its own id. The
copies are recorded here so that going back takes only what is new, and so that
an old id still leads to the newest state.

The record is ``.session-links`` in the pi session directory, two kinds of lines:

* ``{"copy": A, "of": B}``: A was made from B, which stood as given;
* ``{"seen": A, "newest": bool}``: A was looked at, and what it held then is
  accounted for: it is the newest state (true) or adds nothing to it (false).

A and B are ``[harness, session id, fingerprint]``. There is no conversation in
it. If it is lost, the next move copies the whole session again.
"""

from __future__ import annotations

import fcntl
import json
import os
import pathlib
from contextlib import contextmanager
from typing import Iterator, Optional

from .conversation import SessionImportError
from .source import Source

Key = tuple[str, str]  # harness, session id


def key(source: Source) -> Key:
    return source.harness, source.session_id


class Links:
    def __init__(self, directory: pathlib.Path) -> None:
        self._path = directory / ".session-links"
        # copy → (what it was made from, that one's state, its own state)
        self.made_from: dict[Key, tuple[Key, str, str]] = {}
        self._known: dict[Key, str] = {}
        self._newest: dict[Key, tuple[Key, ...]] = {}  # root → the newest, all alike
        try:
            lines = self._path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            lines = []
        for line in lines:
            try:
                self._apply(json.loads(line))
            except (ValueError, KeyError, TypeError):
                continue  # half written

    def _apply(self, row: dict) -> None:
        if "copy" in row:
            (ch, cs, cf), (sh, ss, sf) = row["copy"], row["of"]
            self.made_from[ch, cs] = ((sh, ss), sf, cf)
            self._known[ch, cs] = cf
            self._known[sh, ss] = sf
            self._newest[self._root((sh, ss))] = ((sh, ss), (ch, cs))
        else:
            harness, sid, fingerprint = row["seen"]
            self._known[harness, sid] = fingerprint
            if row["newest"]:
                self._newest[self._root((harness, sid))] = ((harness, sid),)

    def _root(self, node: Key) -> Key:
        seen = set()
        while node in self.made_from and node not in seen:
            seen.add(node)
            node = self.made_from[node][0]
        return node

    def family(self, node: Key) -> list[Key]:
        """All copies of the same conversation, ``node`` among them."""
        root = self._root(node)
        return [n for n in dict.fromkeys([node, *self._known]) if self._root(n) == root]

    def newest(self, node: Key) -> tuple[Key, ...]:
        """The newest as last recorded; two when one is a fresh copy."""
        return self._newest.get(self._root(node), ())

    def known(self, node: Key) -> Optional[str]:
        """The state up to which its content is accounted for."""
        return self._known.get(node)

    def add_copy(self, copy: Source, of: Source) -> None:
        self._write({"copy": [*key(copy), copy.fingerprint], "of": [*key(of), of.fingerprint]})

    def add_seen(self, source: Source, *, newest: bool) -> None:
        self._write({"seen": [*key(source), source.fingerprint], "newest": newest})

    def _write(self, row: dict) -> None:
        self._apply(row)
        fd = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            # A line break in front too: the last line may be half written.
            fh.write("\n" + json.dumps(row) + "\n")


@contextmanager
def locked(directory: pathlib.Path) -> Iterator[None]:
    """One move at a time."""
    try:
        directory.mkdir(parents=True, exist_ok=True)
        fd = os.open(directory / ".session-links.lock", os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as exc:
        raise SessionImportError("the session directory is not writable") from exc
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)
