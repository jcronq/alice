"""Mid-turn steering inbox for :class:`kernels.pi.kernel.PiKernel`.

Claude Code turns drain the speaking daemon's mid-turn inbox through a
``PostToolUse`` hook. Pi has no hook surface Alice can reach from Python,
so this module is the pi equivalent:

* The daemon :meth:`PiSteerInbox.push`-es each diverted message as one
  JSON file into a per-turn directory.
* ``extensions/steer-inbox.js`` (loaded into the pi process) polls that
  directory while the agent is running, claims each file, and calls
  ``pi.sendUserMessage(text, {deliverAs: "steer"})``. Pi queues it and
  delivers it after the current assistant turn's tool calls finish,
  before the next LLM call — never mid-tool.
* PiKernel feeds every pi JSON event through :meth:`PiSteerInbox.observe`.
  A ``message_end`` for a ``user`` message whose text matches a pushed
  entry is the delivery receipt; ``on_delivered(entry_id)`` fires.

Anything pushed but never delivered (pi finished before its last
steering check, or pi died) is returned by :meth:`close` and stays in
the daemon's inbox, which flushes it as the next turn.
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
import shutil
import time
from typing import Any, Callable, Optional


__all__ = ["PiSteerInbox", "STEER_DIR_ENV", "message_text"]

log = logging.getLogger(__name__)

#: Env var the steer extension reads to find the per-turn inbox dir.
STEER_DIR_ENV = "ALICE_PI_STEER_DIR"


def message_text(message: dict) -> str:
    """Flatten a pi message's ``content`` (str or part list) to text."""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(p.get("text") or "")
            for p in content
            if isinstance(p, dict) and p.get("type") == "text"
        )
    return ""


class PiSteerInbox:
    """One pi turn's steering channel (daemon → pi extension)."""

    def __init__(
        self,
        directory: pathlib.Path,
        *,
        on_delivered: Optional[Callable[[str], None]] = None,
        on_close: Optional[Callable[["PiSteerInbox"], None]] = None,
    ) -> None:
        self.directory = pathlib.Path(directory)
        self._on_delivered = on_delivered
        self._on_close = on_close
        # entry_id → normalized text, in push order.
        self._pending: dict[str, str] = {}
        self._active = False

    @property
    def active(self) -> bool:
        return self._active

    @property
    def pending_ids(self) -> list[str]:
        return list(self._pending)

    def open(self) -> "PiSteerInbox":
        # A leftover dir from a crashed run with the same turn id would
        # replay stale messages; start clean.
        shutil.rmtree(self.directory, ignore_errors=True)
        # Steering text is Jason's message: daemon-user-only dir + files.
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.directory, 0o700)
        self._active = True
        return self

    def push(self, entry_id: str, text: str) -> bool:
        """Hand one message to the pi extension. Returns False when the
        inbox is closed or the write failed (caller keeps the message in
        its own inbox, so the turn-end flush still covers it)."""
        if not self._active or not text:
            return False
        payload = json.dumps({"id": entry_id, "text": text})
        tmp = self.directory / f".{entry_id}.tmp"
        # time_ns prefix → the extension's lexical sort is arrival order.
        dest = self.directory / f"{time.time_ns():020d}-{entry_id}.json"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp, dest)
        except OSError as exc:
            log.warning("pi steer push failed (%s): %s", entry_id, exc)
            return False
        self._pending[entry_id] = text.strip()
        return True

    def has_pending(self, entry_id: str) -> bool:
        return entry_id in self._pending

    def retract(self, entry_id: str) -> bool:
        """Take back a pushed message the extension hasn't claimed yet.

        The extension claims by renaming ``<file>`` → ``<file>.claimed``,
        so unlinking the unclaimed file is the atomic arbiter: True =
        pi will never see it; False = already claimed (on its way to the
        model) or unknown."""
        if entry_id not in self._pending:
            return False
        for path in self.directory.glob(f"*-{entry_id}.json"):
            try:
                path.unlink()
            except FileNotFoundError:
                continue
            self._pending.pop(entry_id, None)
            return True
        return False

    def observe(self, event: Any) -> Optional[str]:
        """Inspect one pi JSON event; return the entry id it confirms
        as delivered (and fire ``on_delivered``), else None."""
        if not self._pending or not isinstance(event, dict):
            return None
        if event.get("type") != "message_end":
            return None
        message = event.get("message")
        if not isinstance(message, dict) or message.get("role") != "user":
            return None
        text = message_text(message).strip()
        for entry_id, pending_text in self._pending.items():
            if pending_text == text:
                del self._pending[entry_id]
                if self._on_delivered is not None:
                    try:
                        self._on_delivered(entry_id)
                    except Exception:  # noqa: BLE001 — never break the turn
                        log.exception("pi steer on_delivered failed")
                return entry_id
        return None

    def close(self) -> list[str]:
        """Stop accepting pushes, remove the dir, return undelivered ids."""
        if not self._active and not self._pending:
            return []
        self._active = False
        shutil.rmtree(self.directory, ignore_errors=True)
        undelivered = list(self._pending)
        self._pending.clear()
        if self._on_close is not None:
            try:
                self._on_close(self)
            except Exception:  # noqa: BLE001
                log.exception("pi steer on_close failed")
        return undelivered
