"""Durable backing for the speaking daemon's mid-turn inbox.

The in-memory inbox (``SpeakingDaemon._mid_turn_inbox``) holds follow-up
messages that arrived on the channel of a running turn. Before this
module that inbox lived only in memory: a restart mid-turn (e.g. a
12-minute pi turn killed by a deploy) silently lost every follow-up the
sender believed was "with Alice".

Lifecycle of one record (one JSON file per message under ``root``):

* written when the message is diverted into the inbox;
* deleted when the turn it belongs to ends (the daemon's turn-end flush
  either requeued it as the next turn, or it was already delivered into
  a turn that completed);
* still present at startup → that turn never completed. :func:`recover`
  turns each leftover record into an ``inner/surface/`` file so the
  next daemon handles it as a normal (durable) surface turn.

All IO is best-effort: a broken store logs and degrades to the old
memory-only behavior, never breaks inbound routing.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import pathlib
import time
from typing import Any, Callable, Iterable, Optional


__all__ = ["MidTurnStore", "recover", "render_recovered_surface"]

log = logging.getLogger(__name__)


class MidTurnStore:
    def __init__(self, root: pathlib.Path) -> None:
        self.root = pathlib.Path(root)

    def _path(self, entry_id: str) -> pathlib.Path:
        return self.root / f"{entry_id}.json"

    def add(self, entry_id: str, record: dict[str, Any]) -> bool:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            tmp = self.root / f".{entry_id}.tmp"
            tmp.write_text(
                json.dumps({"id": entry_id, **record}, ensure_ascii=False),
                encoding="utf-8",
            )
            os.replace(tmp, self._path(entry_id))
            return True
        except OSError as exc:
            log.warning("mid-turn store: write failed for %s: %s", entry_id, exc)
            return False

    def mark(self, entry_id: str, **fields: Any) -> None:
        """Merge ``fields`` into an existing record (e.g. delivered=True)."""
        path = self._path(entry_id)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        data.update(fields)
        self.add(entry_id, {k: v for k, v in data.items() if k != "id"})

    def remove(self, entry_ids: Iterable[str]) -> None:
        for entry_id in entry_ids:
            try:
                self._path(entry_id).unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                log.warning("mid-turn store: unlink failed for %s: %s", entry_id, exc)

    def load_all(self) -> list[dict[str, Any]]:
        try:
            paths = sorted(self.root.glob("*.json"))
        except OSError:
            return []
        out: list[dict[str, Any]] = []
        for path in paths:
            try:
                out.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError) as exc:
                log.warning("mid-turn store: unreadable %s: %s", path.name, exc)
        out.sort(key=lambda r: r.get("ts") or 0)
        return out


def render_recovered_surface(record: dict[str, Any]) -> str:
    principal = record.get("principal") or "the user"
    channel = record.get("channel") or "unknown channel"
    ts = record.get("ts")
    when = (
        datetime.datetime.fromtimestamp(float(ts)).astimezone().strftime(
            "%Y-%m-%d %H:%M %Z"
        )
        if ts
        else "unknown time"
    )
    delivered = (
        "It had already been delivered into that turn, but the turn never "
        "finished, so assume it is unanswered."
        if record.get("delivered")
        else "It never reached the turn."
    )
    text = str(record.get("text") or "").strip() or "(empty)"
    quoted = "\n".join(f"> {line}" for line in text.splitlines())
    return f"""---
priority: action
type: mid-turn-recovered
reply_expected: true
created: {time.strftime("%Y-%m-%d")}
source: speaking
channel: {channel}
principal: {principal}
---

# Recovered message from {principal} (lost to a restart)

{principal} sent this on `{channel}` at {when} while you were mid-turn.
The speaking daemon restarted before that turn finished. {delivered}

{quoted}

Answer it now via send_message to {principal}. If the original channel
was an ephemeral CLI connection it is gone; reply on their durable
channel, or acknowledge in your next reply on that channel.
"""


def recover(
    store: MidTurnStore,
    surface_dir: pathlib.Path,
    *,
    emit: Optional[Callable[..., None]] = None,
) -> int:
    """Move every leftover record into a surface file. Returns the count."""
    records = store.load_all()
    if not records:
        return 0
    moved = 0
    try:
        surface_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        log.warning("mid-turn recover: surface dir unavailable: %s", exc)
        return 0
    stamp = time.strftime("%Y-%m-%dT%H-%M-%S")
    for record in records:
        entry_id = str(record.get("id") or "")
        if not entry_id:
            continue
        dest = surface_dir / f"{stamp}-mid-turn-recovered-{entry_id}.md"
        tmp = surface_dir / f".tmp-mid-turn-{entry_id}"
        try:
            tmp.write_text(render_recovered_surface(record), encoding="utf-8")
            os.replace(tmp, dest)
        except OSError as exc:
            log.warning("mid-turn recover: write failed for %s: %s", entry_id, exc)
            continue
        store.remove([entry_id])
        moved += 1
        if emit is not None:
            emit(
                "mid_turn_recovered",
                entry_id=entry_id,
                channel=record.get("channel"),
                delivered=bool(record.get("delivered")),
                surface=dest.name,
            )
    return moved
