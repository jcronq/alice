"""Who gets a queued Chat-tab message: Speaking's turn, or its sender's Edit.

A ``type: status-chat`` surface waits in ``inner/surface/`` while another
turn holds Speaking's lock. Two processes can then race for it:

* Speaking's surface handler, when the turn that loads it starts.
* status-site's ``/api/chat/cancel-queued`` (console "Edit" on the queued
  bubble), which pulls the message back so it is never delivered.

Both call :func:`claim` with the message's ``message_at``. The claim is an
``O_CREAT | O_EXCL`` dot-file in the surface dir (shared by both
containers; the watcher only picks up ``*.md`` and skips dot-files), so
exactly one side wins. Speaking claims before it writes the ``read`` row
or runs the turn; a lost claim means the sender took it back.
"""

from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path

DELIVERED = "delivered"
CANCELLED = "cancelled"

#: Claim files older than this are pruned opportunistically.
CLAIM_TTL_S = 2 * 24 * 3600


def claim_path(surface_dir: Path, message_at: str) -> Path:
    h = hashlib.sha256(str(message_at).encode("utf-8")).hexdigest()[:20]
    return Path(surface_dir) / f".claim-{h}"


def inject_request_path(surface_dir: Path, message_at: str) -> Path:
    """Chat "Send now" request for ``message_at`` (status-site writes it;
    Speaking's surface watcher consumes it — ``alice_speaking/internal/
    chat_inject.py``). A dot-file, so the ``*.md`` watcher never sees it."""
    h = hashlib.sha256(str(message_at).encode("utf-8")).hexdigest()[:20]
    return Path(surface_dir) / f".inject-{h}.json"


def claim(surface_dir: Path, message_at: str, outcome: str) -> bool:
    """Try to claim ``message_at`` for ``outcome``. True = we won.

    False = the other side claimed it first. An unwritable dir counts as
    a win for Speaking's side (it must never drop a message over a
    filesystem hiccup) and a loss for cancel (it then reports
    "already delivered" and the console falls back to rewind/edit)."""
    path = claim_path(surface_dir, message_at)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    except FileExistsError:
        return False
    except OSError:
        return outcome == DELIVERED
    try:
        os.write(fd, outcome.encode())
    finally:
        os.close(fd)
    _prune(Path(surface_dir))
    return True


def claimed_as(surface_dir: Path, message_at: str) -> str | None:
    try:
        return claim_path(surface_dir, message_at).read_text().strip() or None
    except OSError:
        return None


def _prune(surface_dir: Path) -> None:
    cutoff = time.time() - CLAIM_TTL_S
    try:
        for p in surface_dir.glob(".claim-*"):
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
            except OSError:
                pass
    except OSError:
        pass
