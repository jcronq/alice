"""Durable journal of inbound requests that have not finished a turn.

Before this module, inbound messages lived only in memory between the
transport and the end of their turn: a hard kill (OOM, ``docker
restart``, a drain that timed out) silently lost the request that was
running AND every message queued behind it. The turn log only records
turns that *finished*, so after the restart Alice had no idea anything
was asked.

Lifecycle of one record (one JSON file per inbound message under
``root``):

* ``queued``  — written when the event enters a dispatch queue
  (:class:`JournaledQueue` does this on ``put``/``put_nowait``);
* ``running`` — the consumer picked it up and a turn is in progress;
* deleted     — the turn handler returned (it wrote its own turn-log
  entry, success or error).

A record still present at startup means the previous process died
before that turn finished. :func:`recover` turns each leftover into an
interrupted :class:`~alice_speaking.domain.turn_log.Turn` (so the
bootstrap preamble shows "this request was cut off: <message>") and
returns the records so the daemon can tell the next turn about them.

Mid-turn follow-ups already have their own durable store
(:mod:`.mid_turn_store`); this journal covers the turn's own inbound
and the dispatch queues. All IO is best-effort: a broken journal logs
and degrades to the old memory-only behavior, never breaks routing.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import pathlib
import time
import uuid
from typing import Any, Callable, Iterable, Optional


__all__ = [
    "MAX_RECORD_AGE_S",
    "MAX_RECOVERED_PER_RESTART",
    "InboundJournal",
    "JournaledQueue",
    "REASON_RESTART_QUEUED",
    "REASON_RESTART_RUNNING",
    "describe_event",
    "event_ts",
    "original_ts",
    "recover",
    "write_cut_off_surface",
]

log = logging.getLogger(__name__)

# ``Turn.interrupted`` reasons written by :func:`recover`.
REASON_RESTART_RUNNING = "restart_mid_turn"
REASON_RESTART_QUEUED = "restart_queued"

# Recovery guards (constants on purpose, not config knobs). A journal
# record whose message is older than this was not "cut off by a
# restart" — it is replayed history or a leak; re-logging it as an
# interrupted turn would hand Alice months-old requests.
MAX_RECORD_AGE_S = 6 * 3600
# At most this many recovered requests become interrupted turn-log
# entries / cut-off-surface items per restart; any older ones are
# summarised in a single line.
MAX_RECOVERED_PER_RESTART = 20


def original_ts(record: dict[str, Any]) -> Optional[float]:
    """The request's original receive time: the earlier of ``msg_ts``
    (transport timestamp) and ``ts`` (journal write time)."""
    vals: list[float] = []
    for key in ("msg_ts", "ts"):
        try:
            v = float(record.get(key) or 0)
        except (TypeError, ValueError):
            continue
        if v > 0:
            vals.append(v)
    return min(vals) if vals else None


def event_ts(event: Any) -> Optional[float]:
    """Transport receive time of an inbound event, in Unix seconds.

    Signal envelopes carry milliseconds; ``InboundMessage.timestamp`` is
    seconds."""
    env = getattr(event, "envelope", None)
    raw = getattr(env, "timestamp", None) if env is not None else None
    if raw is not None:
        try:
            return float(raw) / 1000.0
        except (TypeError, ValueError):
            return None
    msg = getattr(event, "message", None)
    raw = getattr(msg, "timestamp", None) if msg is not None else None
    try:
        return float(raw) if raw else None
    except (TypeError, ValueError):
        return None


def describe_event(event: Any) -> Optional[dict[str, Any]]:
    """Return ``{sender_number, sender_name, text, transport}`` for an
    inbound user event, or ``None`` for internal events (surfaces,
    background-task completions, idle ticks, …) that are durable
    elsewhere or carry no user request.

    Every chat transport wraps an ``InboundMessage`` as ``event.message``;
    Signal carries ``event.envelope`` + ``event.sender_name``.

    When the transport timestamp is known it is added as ``msg_ts``
    (Unix seconds) — the message's original receive time.
    """
    record = _describe(event)
    if record is not None:
        ts = event_ts(event)
        if ts:
            record["msg_ts"] = ts
    return record


def _describe(event: Any) -> Optional[dict[str, Any]]:
    env = getattr(event, "envelope", None)
    if env is not None and hasattr(env, "body"):
        return {
            "sender_number": str(getattr(env, "source", "") or ""),
            "sender_name": str(getattr(event, "sender_name", "") or ""),
            "text": str(getattr(env, "body", "") or ""),
            "transport": "signal",
        }
    msg = getattr(event, "message", None)
    principal = getattr(msg, "principal", None)
    if msg is None or principal is None or not hasattr(msg, "text"):
        return None
    origin = getattr(msg, "origin", None)
    return {
        "sender_number": str(getattr(principal, "native_id", "") or ""),
        "sender_name": str(getattr(principal, "display_name", "") or ""),
        "text": str(getattr(msg, "text", "") or ""),
        "transport": str(getattr(origin, "transport", "") or ""),
    }


class InboundJournal:
    def __init__(self, root: pathlib.Path) -> None:
        self.root = pathlib.Path(root)

    def _path(self, entry_id: str) -> pathlib.Path:
        return self.root / f"{entry_id}.json"

    def _write(self, entry_id: str, record: dict[str, Any]) -> bool:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            tmp = self.root / f".{entry_id}.tmp"
            tmp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self._path(entry_id))
            return True
        except OSError as exc:
            log.warning("inbound journal: write failed for %s: %s", entry_id, exc)
            return False

    def add(self, record: dict[str, Any]) -> Optional[str]:
        """Journal a queued request. Returns its id (``None`` on failure)."""
        entry_id = f"{int(time.time() * 1000):013d}-{uuid.uuid4().hex[:8]}"
        payload = {"id": entry_id, "ts": time.time(), "state": "queued", **record}
        return entry_id if self._write(entry_id, payload) else None

    def mark_running(self, entry_ids: Iterable[str]) -> None:
        for entry_id in entry_ids:
            path = self._path(entry_id)
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            data["state"] = "running"
            data["started_ts"] = time.time()
            self._write(entry_id, data)

    def remove(self, entry_ids: Iterable[str]) -> None:
        for entry_id in entry_ids:
            try:
                self._path(entry_id).unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                log.warning("inbound journal: unlink failed for %s: %s", entry_id, exc)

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
                log.warning("inbound journal: unreadable %s: %s", path.name, exc)
        out.sort(key=lambda r: r.get("ts") or 0)
        return out


class JournaledQueue(asyncio.Queue):
    """``asyncio.Queue`` that journals user events as they are enqueued.

    The consumer brackets each turn with :meth:`begin` (→ ``running``)
    and :meth:`finish` (→ deleted). It must NOT call :meth:`finish` when
    the turn was cancelled — a cancelled turn is a cut-off turn, and the
    record has to survive for the next process to recover. Re-queuing an
    already-journaled event (Signal's batch drain puts other senders'
    events back) keeps its original record.
    """

    def __init__(self, journal: Optional[InboundJournal], maxsize: int = 0) -> None:
        super().__init__(maxsize=maxsize)
        self.journal = journal
        self._entries: dict[int, str] = {}

    def put_nowait(self, item: Any) -> None:
        super().put_nowait(item)
        if self.journal is None or id(item) in self._entries:
            return
        try:
            record = describe_event(item)
            if record is None:
                return
            entry_id = self.journal.add(record)
        except Exception:  # noqa: BLE001 — never break routing
            log.exception("inbound journal: add failed")
            return
        if entry_id is not None:
            self._entries[id(item)] = entry_id

    def put_back(self, events: Iterable[Any]) -> None:
        """Messages a running turn held but didn't deal with: ahead of whatever
        came after them. Never drops one: these were already accepted, so
        ``maxsize`` doesn't apply."""
        waiting: list[Any] = []
        while not self.empty():
            waiting.append(self.get_nowait())
            self.task_done()
        limit, self._maxsize = self._maxsize, 0
        try:
            for item in [*events, *waiting]:
                self.put_nowait(item)
        finally:
            self._maxsize = limit

    def _ids(self, events: Iterable[Any]) -> list[str]:
        return [self._entries[id(e)] for e in events if id(e) in self._entries]

    def begin(self, events: Iterable[Any]) -> None:
        if self.journal is None:
            return
        with _suppress():
            self.journal.mark_running(self._ids(events))

    def finish(self, events: Iterable[Any]) -> None:
        events = list(events)
        ids = self._ids(events)
        for e in events:
            self._entries.pop(id(e), None)
        if self.journal is None:
            return
        with _suppress():
            self.journal.remove(ids)


class _suppress:
    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is not None and issubclass(exc_type, Exception):
            log.exception("inbound journal: bookkeeping failed")
            return True
        return False


def recover(
    journal: InboundJournal,
    append_turn: Callable[[dict[str, Any], str], None],
    *,
    emit: Optional[Callable[..., None]] = None,
    now: Optional[float] = None,
) -> list[dict[str, Any]]:
    """Turn leftover records into interrupted turn-log entries.

    ``append_turn(record, reason)`` writes the turn. Records are removed
    only after their turn is written, so a crash mid-recovery re-runs on
    the next boot instead of losing the request. Returns the recovered
    records (each with a ``reason`` key), oldest first.

    Guards: records whose original message is older than
    :data:`MAX_RECORD_AGE_S` are dropped (count logged). Of the rest only
    the newest :data:`MAX_RECOVERED_PER_RESTART` get a turn-log entry;
    older ones are returned with ``overflow=True`` (no turn written) so
    the cut-off surface can summarise them in one line.
    """
    records = [r for r in journal.load_all() if r.get("id")]
    cutoff = (time.time() if now is None else now) - MAX_RECORD_AGE_S
    stale = [r for r in records if (t := original_ts(r)) is not None and t < cutoff]
    if stale:
        journal.remove(str(r["id"]) for r in stale)
        log.warning(
            "inbound journal: dropped %d record(s) older than %dh",
            len(stale),
            MAX_RECORD_AGE_S // 3600,
        )
        if emit is not None:
            emit("inbound_recover_stale_dropped", count=len(stale))
    stale_ids = {r["id"] for r in stale}
    fresh = [r for r in records if r["id"] not in stale_ids]
    fresh.sort(key=lambda r: original_ts(r) or 0)
    n_over = max(0, len(fresh) - MAX_RECOVERED_PER_RESTART)
    recovered: list[dict[str, Any]] = []
    for record in fresh[:n_over]:
        journal.remove([str(record["id"])])
        recovered.append({**record, "reason": REASON_RESTART_QUEUED, "overflow": True})
    if n_over:
        log.warning(
            "inbound journal: %d record(s) over the per-restart cap; "
            "summarised, not re-logged",
            n_over,
        )
        if emit is not None:
            emit("inbound_recover_overflow", count=n_over)
    for record in fresh[n_over:]:
        entry_id = str(record["id"])
        reason = (
            REASON_RESTART_RUNNING
            if record.get("state") == "running"
            else REASON_RESTART_QUEUED
        )
        try:
            append_turn(record, reason)
        except Exception:  # noqa: BLE001
            log.exception("inbound journal: recover append failed for %s", entry_id)
            continue
        journal.remove([entry_id])
        recovered.append({**record, "reason": reason})
        if emit is not None:
            emit(
                "inbound_interrupted_recovered",
                entry_id=entry_id,
                reason=reason,
                transport=record.get("transport"),
            )
    return recovered


def _fmt_ts(ts: Optional[float]) -> str:
    if not ts:
        return "unknown time"
    return datetime.datetime.fromtimestamp(float(ts)).astimezone().strftime(
        "%Y-%m-%d %H:%M %Z"
    )


def render_cut_off_surface(records: list[dict[str, Any]]) -> str:
    """One action surface listing every recovered request, so a restart
    wakes Alice instead of waiting for the next inbound message."""
    from ..domain.turn_log import describe_interruption

    items: list[str] = []
    overflow = [r for r in records if r.get("overflow")]
    records = [r for r in records if not r.get("overflow")]
    for r in records:
        when = _fmt_ts(original_ts(r))
        who = r.get("sender_name") or r.get("sender_number") or "someone"
        via = r.get("transport") or "unknown channel"
        text = str(r.get("text") or "").strip() or "(empty)"
        quoted = "\n".join(f"  > {line}" for line in text.splitlines())
        items.append(
            f"- {who} via `{via}` at {when} "
            f"({describe_interruption(r.get('reason'))}). "
            f"This request was cut off:\n{quoted}"
        )
    if overflow:
        times = [t for t in (original_ts(r) for r in overflow) if t]
        span = (
            f" sent between {_fmt_ts(min(times))} and {_fmt_ts(max(times))}"
            if times
            else ""
        )
        items.append(
            f"- …plus {len(overflow)} older request(s){span}, not listed "
            f"individually (over the {MAX_RECOVERED_PER_RESTART}-per-restart "
            "cap) and not re-logged in the turn log."
        )
    total = len(records) + len(overflow)
    body = "\n".join(items)
    return f"""---
priority: action
type: cut-off-requests
reply_expected: true
created: {time.strftime("%Y-%m-%d")}
source: speaking
---

# {total} request(s) cut off by a restart

The speaking daemon restarted before finishing these. They are also in
the turn log marked as cut off.

{body}

Pick each one back up: answer it via send_message on the sender's
durable channel (an ephemeral CLI/WS connection is gone). Skip any you
have already answered since the restart.
"""


def write_cut_off_surface(
    surface_dir: pathlib.Path, records: list[dict[str, Any]]
) -> Optional[pathlib.Path]:
    if not records:
        return None
    surface_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%dT%H-%M-%S")
    dest = surface_dir / f"{stamp}-cut-off-requests-{uuid.uuid4().hex[:6]}.md"
    tmp = surface_dir / f".tmp-{dest.name}"
    tmp.write_text(render_cut_off_surface(records), encoding="utf-8")
    os.replace(tmp, dest)
    return dest
