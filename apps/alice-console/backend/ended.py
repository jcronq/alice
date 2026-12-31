"""Sessions that were signed out: their cookie is refused from then on, a copy of it too.

A session is a signed cookie and is written down nowhere, so a sign-out used to delete it in
that browser only. Now its id is kept here until the last cookie it can have has run out.
Other devices have other ids and stay signed in. A new session key ("sign out everywhere
else", a new password) ends sessions without this list.

``ended-sessions.json`` next to auth.json, mode 600: ``{"<hash of the id>": <forget it at>}``.
If it was ever unreadable, ``"before"`` holds when: sessions from until then stay ended.
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

log = logging.getLogger("alice-console.ended")
_lock = threading.Lock()
_seen: dict[Path, tuple[tuple[int, int, int], "dict[str, float] | None"]] = {}


def path(auth_file: Path) -> Path:
    return auth_file.with_name("ended-sessions.json")


def _id(session: dict[str, Any]) -> str:
    """Whose it is and its nonce, which a renewed cookie of the same session keeps. By the first name
    they signed in with: a session goes on when they change it, and ends as one."""
    first = (session.get("names") or [session.get("u")])[0]
    return hashlib.sha256(f"{first}\0{session.get('nonce')}".encode()).hexdigest()[:32]


def _read(f: Path) -> "tuple[dict[str, float] | None, float]":
    """The list, and when it was written. ``None``: it is there and can't be read."""
    try:
        st = f.stat()
    except FileNotFoundError:
        return {}, 0.0
    key = (st.st_mtime_ns, st.st_size, st.st_ino)
    if (hit := _seen.get(f)) is None or hit[0] != key:
        try:
            raw = json.loads(f.read_text())
            hit = key, {str(k): float(v) for k, v in raw.items()}
        except (OSError, ValueError, TypeError, AttributeError):
            log.error("%s can't be read: everybody signed in before it was written has to sign in again", f)
            hit = key, None
        _seen[f] = hit
    return hit[1], st.st_mtime


def is_ended(auth_file: Path, session: dict[str, Any]) -> bool:
    ended, written = _read(path(auth_file))
    if ended is None:            # can't tell for the older ones; a new sign-in works
        return float(session.get("iat") or 0) <= written
    return _id(session) in ended or float(session.get("iat") or 0) <= ended.get("before", 0)


def end(auth_file: Path, session: dict[str, Any], keep_s: float) -> None:
    """From now on no cookie of this session is good. ``keep_s``: as long as one can last."""
    from .security import write_private_json

    now = time.time()
    with _lock:
        f = path(auth_file)
        ended, written = _read(f)
        if ended is None:
            ended = {"before": written}
        write_private_json(f, {**{k: t for k, t in ended.items() if t > now - (keep_s if k == "before" else 0)},
                               _id(session): now + keep_s})
