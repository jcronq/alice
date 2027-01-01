"""Tests for mid-turn context injection.

Covers three layers, bound directly off the daemon class (no full
daemon boot):

1. ``SpeakingDaemon.divert_to_mid_turn`` — producer-side routing
   decision (same-channel in-flight → divert; else fall through).
2. ``SpeakingDaemon._posttooluse_hook`` — drain + format pending
   messages as ``additionalContext``.
3. ``SpeakingDaemon._flush_mid_turn_inbox`` — turn-end cleanup pushes
   leftover events back to the dispatcher queue.
"""

from __future__ import annotations

import asyncio
from typing import Any, Optional

from alice_speaking.daemon import SpeakingDaemon
from alice_speaking.other_people import OtherPerson
from alice_speaking.infra.signal_rpc import SignalEnvelope
from alice_speaking.transports.base import ChannelRef
from alice_speaking.transports.signal import SignalEvent


# ---------------------------------------------------------------------------
# Stub scaffolding


class _StubEvents:
    def __init__(self) -> None:
        self.emitted: list[tuple[str, dict]] = []

    def emit(self, kind: str, **kwargs) -> None:
        self.emitted.append((kind, kwargs))


class _StubQueue:
    """Bare-bones ``JournaledQueue.put_back`` surface."""

    def __init__(self) -> None:
        self.items: list[Any] = []

    def put_back(self, events: list[Any]) -> None:
        self.items.extend(events)


class _StubDaemon:
    """Minimal stand-in carrying the attributes the methods read.

    We attach the real daemon methods via ``__get__`` so the bound
    callables exercise the actual implementation under test.
    ``_channel_key`` is a staticmethod on the real daemon — copy the
    reference so ``self._channel_key(...)`` inside the methods works.
    """

    _channel_key = staticmethod(SpeakingDaemon._channel_key)
    # Helpers the methods under test call through ``self``.
    _format_mid_turn_block = SpeakingDaemon._format_mid_turn_block
    _push_pi_steer = SpeakingDaemon._push_pi_steer
    _mid_turn_delivered = SpeakingDaemon._mid_turn_delivered
    _on_pi_steer_delivered = SpeakingDaemon._on_pi_steer_delivered
    _on_pi_steer_closed = SpeakingDaemon._on_pi_steer_closed
    _open_pi_steer = SpeakingDaemon._open_pi_steer
    _ack_mid_turn_queued = SpeakingDaemon._ack_mid_turn_queued
    _may_join = SpeakingDaemon._may_join
    _put_back = SpeakingDaemon._put_back
    _take_chat_follow_ups = SpeakingDaemon._take_chat_follow_ups

    def __init__(self) -> None:
        self.events = _StubEvents()
        self._queue = _StubQueue()
        self._mid_turn_inbox: dict[str, list[tuple[str, Any, str]]] = {}
        self._mid_turn_store = None
        self._pi_steer = None
        self.cli_transport = None
        self._current_reply_channel: Optional[ChannelRef] = None
        self._current_principal_display_name: Optional[str] = None
        # No address book here, so everybody is "unknown": the same person.
        self._turn_from, self._turn_other = ("signal", "+15551234567"), OtherPerson("unknown")


def _bind(stub: _StubDaemon):
    """Bind the daemon's methods to a stub instance."""
    return {
        "divert_to_mid_turn": SpeakingDaemon.divert_to_mid_turn.__get__(
            stub, _StubDaemon
        ),
        "flush": SpeakingDaemon._flush_mid_turn_inbox.__get__(stub, _StubDaemon),
        "post_hook": SpeakingDaemon._posttooluse_hook.__get__(stub, _StubDaemon),
        "channel_key": SpeakingDaemon._channel_key,
    }


def _message(body: str = "hi", source: str = "+15551234567") -> SignalEvent:
    return SignalEvent(envelope=SignalEnvelope(timestamp=1, source=source, body=body), sender_name="Jason")


def _signal_channel(addr: str = "+15551234567") -> ChannelRef:
    return ChannelRef(transport="signal", address=addr, durable=True)


# ---------------------------------------------------------------------------
# divert_to_mid_turn


def test_divert_returns_false_when_no_in_flight_turn() -> None:
    stub = _StubDaemon()
    fns = _bind(stub)
    diverted = fns["divert_to_mid_turn"](_signal_channel(), "hi", object())
    assert diverted is False
    assert stub._mid_turn_inbox == {}


def test_divert_returns_true_for_same_channel_in_flight() -> None:
    stub = _StubDaemon()
    stub._current_reply_channel = _signal_channel("+15551234567")
    fns = _bind(stub)
    sentinel = _message()
    diverted = fns["divert_to_mid_turn"](
        _signal_channel("+15551234567"), "follow-up", sentinel
    )
    assert diverted is True
    key = "signal:+15551234567"
    [(text, event, entry_id)] = stub._mid_turn_inbox[key]
    assert (text, event) == ("follow-up", sentinel)
    assert entry_id


def test_divert_returns_false_for_different_channel() -> None:
    stub = _StubDaemon()
    stub._current_reply_channel = _signal_channel("+15551234567")
    fns = _bind(stub)
    diverted = fns["divert_to_mid_turn"](
        _signal_channel("+15559999999"), "from someone else", _message(source="+15559999999")
    )
    assert diverted is False
    assert stub._mid_turn_inbox == {}


def test_divert_returns_false_for_different_transport() -> None:
    """Same numeric address but different transport = different channel."""
    stub = _StubDaemon()
    stub._current_reply_channel = ChannelRef(
        transport="signal", address="+15551234567", durable=True
    )
    fns = _bind(stub)
    diverted = fns["divert_to_mid_turn"](
        ChannelRef(transport="cli", address="+15551234567", durable=False),
        "from CLI",
        object(),
    )
    assert diverted is False


def test_divert_goes_on_after_she_has_sent_something() -> None:
    """She says "on it" first and works after that."""
    stub = _StubDaemon()
    stub._current_reply_channel = _signal_channel()
    stub._turn_did_send = True
    fns = _bind(stub)
    diverted = fns["divert_to_mid_turn"](_signal_channel(), "late follow-up", _message())
    assert diverted is True


def test_divert_accumulates_multiple_messages() -> None:
    stub = _StubDaemon()
    stub._current_reply_channel = _signal_channel()
    fns = _bind(stub)
    fns["divert_to_mid_turn"](_signal_channel(), "first", _message())
    fns["divert_to_mid_turn"](_signal_channel(), "second", _message())
    fns["divert_to_mid_turn"](_signal_channel(), "third", _message())
    key = "signal:+15551234567"
    assert [t for t, _e, _i in stub._mid_turn_inbox[key]] == ["first", "second", "third"]


def test_divert_emits_event_per_message() -> None:
    stub = _StubDaemon()
    stub._current_reply_channel = _signal_channel()
    fns = _bind(stub)
    fns["divert_to_mid_turn"](_signal_channel(), "msg", _message())
    kinds = [k for k, _ in stub.events.emitted]
    assert "mid_turn_inbound_diverted" in kinds


# ---------------------------------------------------------------------------
# _posttooluse_hook


def test_hook_returns_empty_when_no_pending() -> None:
    stub = _StubDaemon()
    stub._current_reply_channel = _signal_channel()
    fns = _bind(stub)
    result = asyncio.run(fns["post_hook"]({"tool_name": "Bash"}, "toolu_1", None))
    assert result == {}


def test_hook_returns_empty_when_no_in_flight_channel() -> None:
    stub = _StubDaemon()
    fns = _bind(stub)
    result = asyncio.run(fns["post_hook"]({"tool_name": "Bash"}, "toolu_1", None))
    assert result == {}


def test_hook_drains_and_returns_additional_context() -> None:
    stub = _StubDaemon()
    stub._current_reply_channel = _signal_channel()
    stub._current_principal_display_name = "Jason"
    stub._mid_turn_inbox["signal:+15551234567"] = [
        ("Oh and include Y", object(), "id-635"),
    ]
    fns = _bind(stub)
    result = asyncio.run(fns["post_hook"]({"tool_name": "Bash"}, "toolu_1", None))
    out = result["hookSpecificOutput"]
    assert out["hookEventName"] == "PostToolUse"
    ctx = out["additionalContext"]
    assert "Jason" in ctx
    assert "Oh and include Y" in ctx
    assert "follow-up message" in ctx
    # Inbox must be drained.
    assert stub._mid_turn_inbox.get("signal:+15551234567") is None


def test_hook_drains_multiple_messages_in_order() -> None:
    stub = _StubDaemon()
    stub._current_reply_channel = _signal_channel()
    stub._current_principal_display_name = "Jason"
    stub._mid_turn_inbox["signal:+15551234567"] = [
        ("first thought", object(), "id-6642"),
        ("second thought", object(), "id-5014"),
        ("third thought", object(), "id-3717"),
    ]
    fns = _bind(stub)
    result = asyncio.run(fns["post_hook"]({"tool_name": "Bash"}, "toolu_1", None))
    ctx = result["hookSpecificOutput"]["additionalContext"]
    assert "3 follow-up messages" in ctx
    idx_first = ctx.find("first thought")
    idx_second = ctx.find("second thought")
    idx_third = ctx.find("third thought")
    assert 0 < idx_first < idx_second < idx_third


def test_hook_drains_after_a_reply_and_says_it_is_still_open() -> None:
    stub = _StubDaemon()
    stub._current_reply_channel = _signal_channel()
    stub._turn_did_send = True
    stub._mid_turn_inbox["signal:+15551234567"] = [
        ("stranded message", object(), "id-1"),
    ]
    fns = _bind(stub)
    result = asyncio.run(fns["post_hook"]({"tool_name": "Bash"}, "toolu_1", None))
    context = result["hookSpecificOutput"]["additionalContext"]
    assert "stranded message" in context and "hadn't read this" in context
    assert not stub._mid_turn_inbox


# ---------------------------------------------------------------------------
# _flush_mid_turn_inbox


def test_flush_pushes_pending_events_to_dispatcher_queue() -> None:
    """Turn ends with messages still in mid_turn_inbox (e.g.,
    tool-less turn). They should go back onto the dispatcher queue
    so they become the next turn's prompt."""
    stub = _StubDaemon()
    sentinel_a = object()
    sentinel_b = object()
    stub._mid_turn_inbox["signal:+15551234567"] = [
        ("a", sentinel_a, "id-5410"),
        ("b", sentinel_b, "id-2433"),
    ]
    fns = _bind(stub)
    fns["flush"](_signal_channel())
    assert stub._queue.items == [sentinel_a, sentinel_b]
    assert stub._mid_turn_inbox == {}


def test_flush_gives_signal_messages_back_to_signals_own_queue(tmp_path) -> None:
    """Signal events have no handler on the dispatcher queue: flushed there
    they were thrown away unread. They must reach Signal's own consumer, one
    turn, ahead of what came in later, and stay journaled until it ran."""
    from types import SimpleNamespace

    from alice_speaking.infra.signal_rpc import SignalEnvelope
    from alice_speaking.internal.inbound_journal import InboundJournal
    from alice_speaking.transports.signal import SignalEvent, SignalTransport

    def event(ts: int, body: str) -> SignalEvent:
        return SignalEvent(
            envelope=SignalEnvelope(timestamp=ts, source="+15551234567", body=body),
            sender_name="Jason",
        )

    async def run() -> None:
        journal = InboundJournal(tmp_path)
        transport = SignalTransport(
            signal_client=SimpleNamespace(), inbox_size=2, inbound_journal=journal
        )
        stub = _StubDaemon()
        stub.signal_transport = transport
        stub._mid_turn_inbox["signal:+15551234567"] = [
            ("one", event(1, "one"), "id-1"),
            ("two", event(2, "two"), "id-2"),
        ]
        transport._inbox.put_nowait(event(3, "three"))
        transport._inbox.put_nowait(event(4, "four"))

        _bind(stub)["flush"](_signal_channel())

        assert stub._queue.items == []
        assert len(list(tmp_path.glob("*.json"))) == 4
        batch = transport._drain_batch(await transport._inbox.get())
        assert [e.envelope.body for e in batch] == ["one", "two", "three", "four"]
        assert transport._inbox.maxsize == 2
        transport._inbox.task_done()
        await asyncio.wait_for(transport._inbox.join(), 1)

    asyncio.run(run())


def test_flush_with_empty_inbox_is_noop() -> None:
    stub = _StubDaemon()
    fns = _bind(stub)
    fns["flush"](_signal_channel())
    assert stub._queue.items == []


def test_flush_emits_event_with_count() -> None:
    stub = _StubDaemon()
    stub._mid_turn_inbox["signal:+15551234567"] = [
        ("a", object(), "id-5410"),
        ("b", object(), "id-2433"),
    ]
    fns = _bind(stub)
    fns["flush"](_signal_channel())
    flushed = [
        kw for k, kw in stub.events.emitted if k == "mid_turn_inbox_flushed"
    ]
    assert len(flushed) == 1
    assert flushed[0]["message_count"] == 2


# ---------------------------------------------------------------------------
# Signal: ⏳ while queued → 👀 once the turn actually reads it


def test_signal_steer_delivery_swaps_reaction_to_eyes() -> None:
    from alice_speaking.infra.signal_rpc import SignalEnvelope
    from alice_speaking.transports.signal import SignalEvent

    stub = _StubDaemon()
    calls: list[tuple] = []

    class _Sig:
        def show_read(self, channel, ts):
            calls.append((channel.address, ts))

    stub.signal_transport = _Sig()
    ev = SignalEvent(
        envelope=SignalEnvelope(timestamp=4242, source="+15551234567", body="also"),
        sender_name="Jason",
    )

    async def run():
        stub._mid_turn_delivered("signal:+15551234567", [("also", ev, "e1")], "pi-steer")
        await asyncio.sleep(0)

    asyncio.run(run())
    assert calls == [("+15551234567", 4242)]


def test_stitch_ack_default_is_hourglass_and_received_is_eyes() -> None:
    from alice_speaking.infra.config import SPEAKING_DEFAULTS
    from alice_speaking.transports.signal import _STATE_EMOJI

    assert SPEAKING_DEFAULTS["inbound_stitch_ack_emoji"] == "⏳"
    assert _STATE_EMOJI["received"] == "\U0001f440"
