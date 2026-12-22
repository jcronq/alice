"""In-process singleton lock + wake-file provenance for thinking wakes.

Design: ``cortex-memory/research/2026-12-22-thinking-wake-singleton-gap-design.md``.

Before this module the only singleton enforcement was the s6 supervisor's
``flock -n /state/worker/thinking.lock`` wrapper, so any direct
``alice-think`` / ``python -m alice_thinking`` invocation ran unlocked, and
the watchdog's orphan-lock ``unlink`` could leave a live wake holding a
flock on an unlinked inode (the next supervisor ``flock -n`` then creates a
fresh file and acquires uncontended).

Two pieces:

* :func:`acquire_wake_lock` — non-blocking exclusive ``flock`` taken inside
  ``alice_thinking.main()`` on a **sidecar** file
  (``<state_dir>/thinking.wake.lock``), held for the whole wake. It is a
  separate file from the supervisor's ``thinking.lock`` on purpose: flock
  locks belong to an open file description, so a child re-opening the
  parent's lock file would get a new description and conflict with its own
  parent's lock. The sidecar is never unlinked by anyone (the watchdog only
  touches ``thinking.lock``), so the unlink race cannot produce a second
  uncontended acquisition. The fd is non-inheritable (PEP 446), so kernel
  subprocesses (claude CLI / pi) can't keep it alive past the wake.

* :func:`stamp_wake_provenance` — after the wake, add ``started_utc`` /
  ``ended_utc`` / ``pid`` / ``host`` to the frontmatter of the wake file(s)
  the LLM wrote during this wake. Overlaps become countable rather than
  forensic. Done in code (not the prompt) so it's deterministic.
"""

from __future__ import annotations

import fcntl
import os
import pathlib
import re
import socket
from datetime import datetime, timezone
from typing import Optional

WAKE_LOCK_NAME = "thinking.wake.lock"
PROVENANCE_KEYS = ("started_utc", "ended_utc", "pid", "host")

_FENCE = "---"


def wake_lock_path(state_dir: pathlib.Path) -> pathlib.Path:
    return pathlib.Path(state_dir) / WAKE_LOCK_NAME


def acquire_wake_lock(state_dir: pathlib.Path) -> Optional[int]:
    """Try to take the wake lock. Returns the held fd, or ``None`` if
    another wake already holds it. Caller keeps the fd open for the wake;
    closing it (or process exit) releases the lock."""
    path = wake_lock_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o664)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except OSError:
        os.close(fd)
        raise
    try:
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
    except OSError:
        pass  # holder pid is informational only
    return fd


def release_wake_lock(fd: Optional[int]) -> None:
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def read_lock_holder(state_dir: pathlib.Path) -> Optional[int]:
    try:
        return int(wake_lock_path(state_dir).read_text().strip())
    except (OSError, ValueError):
        return None


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _has_key(frontmatter: str, key: str) -> bool:
    return re.search(rf"^{re.escape(key)}\s*:", frontmatter, re.MULTILINE) is not None


def _stamp_text(text: str, fields: dict[str, str]) -> str:
    lines = "".join(f"{k}: {v}\n" for k, v in fields.items())
    if text.startswith(_FENCE + "\n"):
        end = text.find("\n" + _FENCE, len(_FENCE))
        if end != -1:
            head = text[: end + 1]
            return head + lines + text[end + 1 :]
    return f"{_FENCE}\n{lines}{_FENCE}\n" + text


def stamp_wake_provenance(
    mind: pathlib.Path,
    *,
    started_ts: float,
    ended_ts: float,
    pid: Optional[int] = None,
    host: Optional[str] = None,
) -> list[pathlib.Path]:
    """Stamp provenance into wake files written during ``[started_ts, ended_ts]``.

    Looks in ``inner/thoughts/<UTC date>/`` for the start and end dates,
    picks ``*-wake.md`` files modified at/after ``started_ts`` that don't
    already carry ``started_utc`` (so an earlier wake's stamped file is
    never re-stamped). Returns the stamped paths. Never raises on I/O
    errors — provenance must not fail a wake.
    """
    pid = os.getpid() if pid is None else pid
    host = socket.gethostname() if host is None else host
    fields = {
        "started_utc": f'"{_iso(started_ts)}"',
        "ended_utc": f'"{_iso(ended_ts)}"',
        "pid": str(pid),
        "host": f'"{host}"',
    }
    thoughts = pathlib.Path(mind) / "inner" / "thoughts"
    days = {
        datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d")
        for t in (started_ts, ended_ts)
    }
    stamped: list[pathlib.Path] = []
    for day in sorted(days):
        day_dir = thoughts / day
        try:
            candidates = sorted(day_dir.glob("*-wake.md"))
        except OSError:
            continue
        for path in candidates:
            try:
                if path.stat().st_mtime < started_ts - 1:
                    continue
                text = path.read_text()
            except OSError:
                continue
            fm = ""
            if text.startswith(_FENCE + "\n"):
                end = text.find("\n" + _FENCE, len(_FENCE))
                fm = text[: end if end != -1 else 0]
            if _has_key(fm, "started_utc"):
                continue
            new = _stamp_text(text, fields)
            tmp = path.with_name(path.name + ".provenance.tmp")
            try:
                tmp.write_text(new)
                os.replace(tmp, path)
            except OSError:
                try:
                    tmp.unlink()
                except OSError:
                    pass
                continue
            stamped.append(path)
    return stamped
