"""Stat-keyed, append-incremental cache of a JSONL file's parsed rows.

The chat sidecars (``.chat.jsonl``, ``.chat-status.jsonl``) only ever
grow by appends, or get rewritten wholesale via tmp + ``os.replace``
(new inode). Re-reading and re-parsing the whole file on every request
and every SSE tick was the status site's main per-request cost, so
:func:`tail_rows` keeps the parsed rows per path and, on each call:

* unchanged file (same inode / size / mtime) → cached rows, no I/O;
* same inode, grown → parse only the appended bytes;
* anything else (new inode, shrank, rewritten in place) → re-read.

``keep`` bounds the cached rows (``0`` = all). A fresh read with a
``keep`` only reads the file's tail, doubling the window until it holds
``keep`` complete lines or reaches the start.

Rows are shared between callers: the returned list is a fresh list, but
its row objects are the cache's — callers must not mutate them (copy
first). Stdlib only (the status-site container is bare alpine).
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path

INITIAL_TAIL_BYTES = 512 * 1024


@dataclass
class _Entry:
    ino: int
    size: int
    mtime_ns: int
    offset: int  # bytes consumed, always just past a newline
    keep: int
    rows: list = field(default_factory=list)


_cache: dict[str, _Entry] = {}
_lock = threading.Lock()


def _parse(blob: bytes) -> list:
    out = []
    for line in blob.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def _trim(rows: list, keep: int) -> list:
    return rows[-keep:] if keep and len(rows) > keep else rows


def _fresh(f, size: int, keep: int) -> tuple[list, int]:
    """Parse the last ``keep`` complete lines (all when ``keep`` is 0)."""
    window = INITIAL_TAIL_BYTES
    while True:
        start = 0 if not keep else max(0, size - window)
        f.seek(start)
        blob = f.read(size - start)
        end = blob.rfind(b"\n") + 1  # consume complete lines only
        body = blob[:end]
        if start > 0:
            # First line is (probably) partial — drop it.
            body = body[body.find(b"\n") + 1:]
        rows = _parse(body)
        if start == 0 or len(rows) >= keep:
            return _trim(rows, keep), start + end
        window *= 2


def tail_rows(path: Path, keep: int = 0) -> list:
    """Parsed JSON values of ``path``'s lines, oldest first (see module doc).

    Unparsable lines are skipped; a missing file yields ``[]``.
    """
    key = str(path)
    try:
        st = os.stat(path)
    except OSError:
        with _lock:
            _cache.pop(key, None)
        return []
    with _lock:
        ent = _cache.get(key)
        if (
            ent is not None
            and ent.ino == st.st_ino
            and ent.size == st.st_size
            and ent.mtime_ns == st.st_mtime_ns
            and (ent.keep == 0 or (keep and ent.keep >= keep))
        ):
            return _trim(list(ent.rows), keep)
        try:
            with open(path, "rb") as f:
                if (
                    ent is not None
                    and ent.ino == st.st_ino
                    and st.st_size > ent.size
                    and st.st_size >= ent.offset
                    and (ent.keep == 0 or (keep and ent.keep >= keep))
                ):
                    f.seek(ent.offset)
                    blob = f.read(st.st_size - ent.offset)
                    end = blob.rfind(b"\n") + 1
                    rows = _trim(ent.rows + _parse(blob[:end]), ent.keep)
                    offset = ent.offset + end
                    ckeep = ent.keep
                else:
                    rows, offset = _fresh(f, st.st_size, keep)
                    ckeep = keep
        except OSError:
            _cache.pop(key, None)
            return []
        _cache[key] = _Entry(st.st_ino, st.st_size, st.st_mtime_ns, offset, ckeep, rows)
        return _trim(list(rows), keep)


def clear() -> None:
    """Drop every cached file (tests)."""
    with _lock:
        _cache.clear()
