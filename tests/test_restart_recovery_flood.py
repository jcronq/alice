"""Regression tests for the 2026-12-19 restart-recovery flood.

signal-daemon.log shrank, the receiver re-read it from offset 0, and the
1000-entry dedup window let ~3500 historical envelopes through as new
inbound. They landed in the mid-turn store / inbound journal stamped
"now", and the next restart turned every one into a surface / cut-off
request. Covers:

* the dedup replay floor (root cause),
* every turn handler retiring its mid-turn records (leak path),
* the recovery age filter and per-restart cap in both stores,
* rendering the message's original receive time.

Fake backends only: no live LLM, no Signal.
"""

from __future__ import annotations

import asyncio
import time
import types
from typing import Any

import pytest

from alice_speaking import _dispatch as dispatch_mod
from alice_speaking.daemon import SpeakingDaemon
from alice_speaking.other_people import OtherPerson
from alice_speaking.domain.turn_log import TurnLog
from alice_speaking.internal import inbound_journal as ij
from alice_speaking.internal import mid_turn_store as mts
from alice_speaking.pipeline.dedup import DedupStore
from alice_speaking.transports.base import ChannelRef
from alice_speaking.transports.signal import SignalEvent
from core.events import CapturingEmitter

HOUR = 3600.0


def _signal_event(body: str, sent_ts: float, source: str = "+1435") -> SignalEvent:
    env = types.SimpleNamespace(source=source, body=body, timestamp=int(sent_ts * 1000))
    return SignalEvent(envelope=env, sender_name="Jason")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Root cause: dedup replay floor


def test_dedup_drops_replayed_envelopes_older_than_window(tmp_path) -> None:
    store = DedupStore(tmp_path / "seen", capacity=5)
    for ts in range(100, 105):
        store.mark(ts)
    # Older than everything remembered → a replay, not a new message.
    assert store.seen(1) is True
    assert store.seen(99) is True
    assert store.replays_dropped == 2
    # Newer and unseen → genuinely new.
    assert store.seen(200) is False
    # Floor survives a restart (reloaded from disk).
    assert DedupStore(tmp_path / "seen", capacity=5).seen(50) is True


def test_dedup_has_no_floor_until_window_fills(tmp_path) -> None:
    store = DedupStore(tmp_path / "seen", capacity=5)
    store.mark(100)
    assert store.seen(1) is False


# ---------------------------------------------------------------------------
# Leak path: every handler must retire its channel's mid-turn records


class _StubEvents:
    def emit(self, kind: str, **kwargs: Any) -> None:
        pass


class _MidTurnDaemon:
    _channel_key = staticmethod(SpeakingDaemon._channel_key)
    _format_mid_turn_block = SpeakingDaemon._format_mid_turn_block
    _push_pi_steer = SpeakingDaemon._push_pi_steer
    _ack_mid_turn_queued = SpeakingDaemon._ack_mid_turn_queued
    divert_to_mid_turn = SpeakingDaemon.divert_to_mid_turn
    _may_join = SpeakingDaemon._may_join
    _put_back = SpeakingDaemon._put_back
    _flush_mid_turn_inbox = SpeakingDaemon._flush_mid_turn_inbox

    def __init__(self, store_root) -> None:
        self.events = _StubEvents()
        self._queue = types.SimpleNamespace(items=[])
        self._queue.put_back = self._queue.items.extend
        self._mid_turn_inbox: dict = {}
        self._mid_turn_store = mts.MidTurnStore(store_root)
        self._pi_steer = None
        self.cli_transport = None
        self._current_reply_channel = None
        self._current_principal_display_name = "Jason"
        # No address book here, so everybody is "unknown": the same person.
        self._turn_from, self._turn_other = ("signal", "+1435"), OtherPerson("unknown")
        self._current_turn_kind = None


@pytest.mark.asyncio
async def test_background_task_completion_turn_retires_mid_turn_records(
    tmp_path,
) -> None:
    """The bg-task completion turn takes over Jason's Signal channel, so his
    follow-ups divert into it — it used to end without flushing, leaving
    the durable records (and the undelivered event) behind."""
    stub = _MidTurnDaemon(tmp_path / "store")
    channel = ChannelRef(transport="signal", address="+1435", durable=True)
    follow_up = _signal_event("also dim the lights", time.time())
    requeued: list[Any] = []
    stub.signal_transport = types.SimpleNamespace(requeue=requeued.extend)

    async def _run_turn(prompt: str, **kw: Any) -> None:
        assert stub.divert_to_mid_turn(channel, "also dim the lights", follow_up)
        assert len(stub._mid_turn_store.load_all()) == 1

    stub._run_turn = _run_turn
    event = types.SimpleNamespace(
        channel=channel,
        handle="bg-1",
        description="x",
        principal_name="Jason",
        is_error=True,  # skips worker-report verification
        result_text="boom",
        item_slug=None,
        stage=None,
        started_at=None,
        other=stub._turn_other,
    )
    await dispatch_mod.handle_background_task_complete(stub, event)
    assert stub._mid_turn_store.load_all() == []
    # Undelivered → next turn, on Signal's own queue: the dispatcher's
    # has no handler for it.
    assert requeued == [follow_up]
    assert stub._queue.items == []
    assert stub._current_reply_channel is None


def test_retire_mid_turn_is_noop_without_channel(tmp_path) -> None:
    stub = _MidTurnDaemon(tmp_path / "store")
    stub._mid_turn_store.add(
        "x", {"channel": "signal:+1", "text": "t", "ts": time.time()}
    )
    dispatch_mod._retire_mid_turn(stub)  # no current channel
    assert len(stub._mid_turn_store.load_all()) == 1


def test_divert_records_original_receive_time(tmp_path) -> None:
    stub = _MidTurnDaemon(tmp_path / "store")
    channel = ChannelRef(transport="signal", address="+1435", durable=True)
    stub._current_reply_channel = channel
    sent = time.time() - 120
    assert stub.divert_to_mid_turn(channel, "hi", _signal_event("hi", sent))
    [rec] = stub._mid_turn_store.load_all()
    assert rec["msg_ts"] == pytest.approx(sent, abs=0.01)
    assert mts.original_ts(rec) == pytest.approx(sent, abs=0.01)


@pytest.mark.asyncio
async def test_consumer_retires_journal_record_for_unhandled_event(tmp_path) -> None:
    journal = ij.InboundJournal(tmp_path / "j")
    daemon = SpeakingDaemon.__new__(SpeakingDaemon)
    daemon._queue = ij.JournaledQueue(journal, maxsize=8)
    daemon._registry = types.SimpleNamespace(lookup=lambda t: None)
    daemon._turn_lock = asyncio.Lock()
    await daemon._queue.put(_signal_event("orphan", time.time()))
    task = asyncio.create_task(daemon._consumer())
    await asyncio.wait_for(daemon._queue.join(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert journal.load_all() == []


# ---------------------------------------------------------------------------
# Mid-turn store recovery: age filter, cap, timestamp


def _mt_record(
    store: mts.MidTurnStore, entry_id: str, text: str, msg_ts: float, ts: float
) -> None:
    store.add(
        entry_id,
        {
            "channel": "signal:+1435",
            "principal": "Jason",
            "text": text,
            "ts": ts,
            "msg_ts": msg_ts,
            "delivered": False,
        },
    )


def test_mid_turn_recover_drops_records_older_than_max_age(tmp_path, caplog) -> None:
    now = time.time()
    store = mts.MidTurnStore(tmp_path / "store")
    # Replayed history: written "now", but the message is from July.
    _mt_record(store, "old1", "from july", msg_ts=now - 150 * 24 * HOUR, ts=now)
    _mt_record(
        store, "old2", "seven hours ago", msg_ts=now - 7 * HOUR, ts=now - 7 * HOUR
    )
    _mt_record(store, "new1", "just now", msg_ts=now - 60, ts=now - 59)
    emit = CapturingEmitter()
    with caplog.at_level("WARNING"):
        n = mts.recover(store, tmp_path / "surface", emit=emit.emit, now=now)
    assert n == 1
    [surface] = list((tmp_path / "surface").glob("*.md"))
    assert "just now" in surface.read_text()
    assert store.load_all() == []
    assert emit.of_kind("mid_turn_recover_stale_dropped")[0]["count"] == 2
    assert "dropped 2 record(s) older than 6h" in caplog.text


def test_mid_turn_recover_caps_surfaces_and_batches_the_rest(tmp_path) -> None:
    now = time.time()
    store = mts.MidTurnStore(tmp_path / "store")
    total = mts.MAX_SURFACES_PER_RESTART + 15
    for i in range(total):
        _mt_record(
            store, f"e{i:03d}", f"msg {i}", msg_ts=now - 3000 + i, ts=now - 3000 + i
        )
    emit = CapturingEmitter()
    assert mts.recover(store, tmp_path / "surface", emit=emit.emit, now=now) == total
    individual = list((tmp_path / "surface").glob("*-mid-turn-recovered-e*.md"))
    [summary] = list((tmp_path / "surface").glob("*-mid-turn-recovered-summary.md"))
    assert len(individual) == mts.MAX_SURFACES_PER_RESTART
    # The newest messages get their own surface; the oldest are summarised.
    assert any(p.name.endswith("e034.md") for p in individual)
    assert not any(p.name.endswith("e000.md") for p in individual)
    assert "# 15 more recovered mid-turn message(s)" in summary.read_text()
    assert emit.of_kind("mid_turn_recover_overflow")[0]["count"] == 15
    assert store.load_all() == []


def test_mid_turn_surface_renders_original_receive_time() -> None:
    import datetime

    sent = time.time() - 2 * HOUR
    written = time.time()
    body = mts.render_recovered_surface(
        {
            "channel": "signal:+1435",
            "principal": "Jason",
            "text": "hi",
            "ts": written,
            "msg_ts": sent,
        }
    )
    want = (
        datetime.datetime.fromtimestamp(sent).astimezone().strftime("%Y-%m-%d %H:%M %Z")
    )
    assert f"at {want} while you were mid-turn" in body


# ---------------------------------------------------------------------------
# Inbound journal recovery: age filter, cap, timestamp


def test_journal_recover_drops_stale_and_caps(tmp_path, caplog) -> None:
    now = time.time()
    journal = ij.InboundJournal(tmp_path / "j")
    q = ij.JournaledQueue(journal)
    # 63 replayed historical messages (fresh journal ts, old envelope ts)…
    for i in range(63):
        q.put_nowait(_signal_event(f"history {i}", now - (180 - i) * 24 * HOUR))
    # …plus 25 genuinely recent ones.
    for i in range(25):
        q.put_nowait(_signal_event(f"recent {i}", now - 600 + i))
    appended: list[str] = []
    emit = CapturingEmitter()
    with caplog.at_level("WARNING"):
        recovered = ij.recover(
            journal,
            lambda r, reason: appended.append(r["text"]),
            emit=emit.emit,
            now=now,
        )
    assert journal.load_all() == []
    assert "dropped 63 record(s) older than 6h" in caplog.text
    assert emit.of_kind("inbound_recover_stale_dropped")[0]["count"] == 63
    # Only the newest MAX get a turn-log entry; the 5 oldest recent ones overflow.
    assert appended == [f"recent {i}" for i in range(5, 25)]
    assert len(recovered) == 25
    assert sum(1 for r in recovered if r.get("overflow")) == 5
    body = ij.render_cut_off_surface(recovered)
    assert "# 25 request(s) cut off by a restart" in body
    assert body.count("This request was cut off") == ij.MAX_RECOVERED_PER_RESTART
    assert "…plus 5 older request(s)" in body
    assert "history" not in body


def test_daemon_journal_recovery_logs_original_ts_and_skips_overflow_in_prompt(
    tmp_path,
) -> None:
    now = time.time()
    journal = ij.InboundJournal(tmp_path / "j")
    q = ij.JournaledQueue(journal)
    sent = now - 300
    q.put_nowait(_signal_event("check the lights", sent))
    noted: list[list[dict]] = []
    daemon = SpeakingDaemon.__new__(SpeakingDaemon)
    daemon._inbound_journal = journal
    daemon.turns = TurnLog(tmp_path / "turns.jsonl")
    daemon.events = CapturingEmitter()
    daemon.turn_runner = types.SimpleNamespace(note_interrupted=noted.append)
    daemon._surface_watcher = types.SimpleNamespace(surface_dir=tmp_path / "surface")
    daemon._recover_inbound_journal()
    [turn] = daemon.turns.tail(5)
    # Turn-log ts is the original receive time, not the restart time.
    assert turn.ts == pytest.approx(sent, abs=0.01)
    assert [r["text"] for r in noted[0]] == ["check the lights"]
