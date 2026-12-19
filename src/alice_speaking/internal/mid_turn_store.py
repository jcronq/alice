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


__all__ = [
    "MAX_RECORD_AGE_S",
    "MAX_SURFACES_PER_RESTART",
    "MidTurnStore",
    "original_ts",
    "recover",
    "render_recovered_surface",
]

log = logging.getLogger(__name__)

# Recovery guards (constants on purpose, not config knobs). A record
# whose message is older than this is not "lost to a restart" — it is
# replayed history or a leak, and surfacing it would ask Alice to
# answer months-old messages.
MAX_RECORD_AGE_S = 6 * 3600
# Beyond this many surviving records, the rest collapse into a single
# summary surface instead of one action surface each.
MAX_SURFACES_PER_RESTART = 20


def original_ts(record: dict[str, Any]) -> Optional[float]:
    """The message's original receive time: ``msg_ts`` (transport
    timestamp) when known, else the store write time ``ts``. Taking the
    earlier of the two means a replayed old message can't masquerade as
    fresh just because it was written to the store recently."""
    vals: list[float] = []
    for key in ("msg_ts", "ts"):
        try:
            v = float(record.get(key) or 0)
        except (TypeError, ValueError):
            continue
        if v > 0:
            vals.append(v)
    return min(vals) if vals else None


def _fmt_ts(ts: Optional[float]) -> str:
    if not ts:
        return "unknown time"
    return datetime.datetime.fromtimestamp(float(ts)).astimezone().strftime(
        "%Y-%m-%d %H:%M %Z"
    )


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
    when = _fmt_ts(original_ts(record))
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


def render_overflow_surface(records: list[dict[str, Any]]) -> str:
    times = [t for t in (original_ts(r) for r in records) if t]
    span = (
        f"between {_fmt_ts(min(times))} and {_fmt_ts(max(times))}"
        if times
        else "at unknown times"
    )
    channels = sorted({str(r.get("channel") or "unknown") for r in records})
    return f"""---
priority: action
type: mid-turn-recovered-summary
reply_expected: false
created: {time.strftime("%Y-%m-%d")}
source: speaking
---

# {len(records)} more recovered mid-turn message(s) not shown individually

{len(records)} additional follow-up message(s) on {", ".join(f"`{c}`" for c in channels)}, sent {span}, were left over from a restart. Only the {MAX_SURFACES_PER_RESTART} most recent got their own surface; check the speaking log if one of these matters.
"""


def _write_surface(surface_dir: pathlib.Path, name: str, body: str) -> Optional[pathlib.Path]:
    dest = surface_dir / name
    tmp = surface_dir / f".tmp-{name}"
    try:
        tmp.write_text(body, encoding="utf-8")
        os.replace(tmp, dest)
    except OSError as exc:
        log.warning("mid-turn recover: write failed for %s: %s", name, exc)
        return None
    return dest


def recover(
    store: MidTurnStore,
    surface_dir: pathlib.Path,
    *,
    emit: Optional[Callable[..., None]] = None,
    now: Optional[float] = None,
) -> int:
    """Move leftover records into surface files. Returns how many records
    were surfaced (individually or in the overflow summary).

    Records whose original message is older than :data:`MAX_RECORD_AGE_S`
    are dropped (logged with a count). Of the rest, the newest
    :data:`MAX_SURFACES_PER_RESTART` get one surface each; any older
    ones collapse into a single summary surface.
    """
    records = [r for r in store.load_all() if r.get("id")]
    if not records:
        return 0
    try:
        surface_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        log.warning("mid-turn recover: surface dir unavailable: %s", exc)
        return 0
    cutoff = (time.time() if now is None else now) - MAX_RECORD_AGE_S
    fresh: list[dict[str, Any]] = []
    stale: list[dict[str, Any]] = []
    for record in records:
        t = original_ts(record)
        (stale if t is not None and t < cutoff else fresh).append(record)
    if stale:
        store.remove(str(r["id"]) for r in stale)
        log.warning(
            "mid-turn recover: dropped %d record(s) older than %dh",
            len(stale),
            MAX_RECORD_AGE_S // 3600,
        )
        if emit is not None:
            emit("mid_turn_recover_stale_dropped", count=len(stale))
    fresh.sort(key=lambda r: original_ts(r) or 0)
    overflow = fresh[:-MAX_SURFACES_PER_RESTART] if len(fresh) > MAX_SURFACES_PER_RESTART else []
    individual = fresh[len(overflow):]
    stamp = time.strftime("%Y-%m-%dT%H-%M-%S")
    moved = 0
    for record in individual:
        entry_id = str(record["id"])
        dest = _write_surface(
            surface_dir,
            f"{stamp}-mid-turn-recovered-{entry_id}.md",
            render_recovered_surface(record),
        )
        if dest is None:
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
    if overflow:
        dest = _write_surface(
            surface_dir,
            f"{stamp}-mid-turn-recovered-summary.md",
            render_overflow_surface(overflow),
        )
        if dest is not None:
            store.remove(str(r["id"]) for r in overflow)
            moved += len(overflow)
            log.warning(
                "mid-turn recover: %d record(s) over the per-restart cap "
                "batched into %s",
                len(overflow),
                dest.name,
            )
            if emit is not None:
                emit(
                    "mid_turn_recover_overflow",
                    count=len(overflow),
                    surface=dest.name,
                )
    return moved
