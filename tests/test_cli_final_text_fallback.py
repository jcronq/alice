"""CLI/WS turns that end with plain final text (no ``send_message``) must
still answer the waiting client.

Live-site: manga-ui markup turns on Bazzite Alice (pi backend) ended with
an ``assistant_text`` and no ``send_message`` call; the daemon emitted
``missed_reply`` and ``alice-client -p`` printed nothing, so manga-ui's
chat showed "(no reply)" (turn 5b0df7301724, 2026-12-17 11:19:40).
"""

from __future__ import annotations

import pathlib
from typing import Any

import pytest

from alice_speaking import _dispatch as _dispatch_module
from alice_speaking.transports import ChannelRef, InboundMessage, Principal
from alice_speaking.transports.cli import CLIEvent, CLITransport
from alice_speaking.tools.messaging import SELF_RECIPIENT

from tests.test_missed_reply_guardrail import _make_daemon, _patch_query, _result, _text


class _Events:
    def __init__(self) -> None:
        self.rows: list[tuple[str, dict]] = []

    def emit(self, name: str, **kw: Any) -> None:
        self.rows.append((name, kw))

    def names(self) -> list[str]:
        return [n for n, _ in self.rows]


class _Ctx:
    def __init__(self, *, did_send: bool = False, fail: bool = False) -> None:
        self._turn_did_send = did_send
        self.events = _Events()
        self.sent: list[tuple[Any, str]] = []
        self._fail = fail

    async def _send_message(self, recipient: Any, text: str, attachments=None) -> None:
        if self._fail:
            raise RuntimeError("transport down")
        self.sent.append((recipient, text))
        self._turn_did_send = True


@pytest.mark.asyncio
async def test_unsent_final_text_is_delivered_on_inbound_channel() -> None:
    ctx = _Ctx()
    ok = await _dispatch_module._deliver_unsent_final_text(
        ctx, "  Cleaned up the iris.  ", turn_id="t1", kind="cli"
    )
    assert ok is True
    assert ctx.sent == [(SELF_RECIPIENT, "Cleaned up the iris.")]
    assert ctx.events.names() == ["cli_final_text_fallback"]


@pytest.mark.asyncio
async def test_no_double_reply_when_send_message_was_called() -> None:
    ctx = _Ctx(did_send=True)
    assert not await _dispatch_module._deliver_unsent_final_text(
        ctx, "trailing narration", turn_id="t1", kind="cli"
    )
    assert ctx.sent == [] and ctx.events.rows == []


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [None, "", "   \n"])
async def test_empty_final_text_sends_nothing(text) -> None:
    ctx = _Ctx()
    assert not await _dispatch_module._deliver_unsent_final_text(
        ctx, text, turn_id="t1", kind="ws"
    )
    assert ctx.sent == []


@pytest.mark.asyncio
async def test_delivery_failure_is_logged_not_raised() -> None:
    ctx = _Ctx(fail=True)
    assert not await _dispatch_module._deliver_unsent_final_text(
        ctx, "hi", turn_id="t1", kind="cli"
    )
    assert ctx.events.names() == ["cli_final_text_fallback_failed"]


@pytest.mark.asyncio
async def test_handle_cli_routes_final_text_to_client(cfg, monkeypatch, tmp_path: pathlib.Path) -> None:
    """End-to-end through handle_cli + the real daemon: a turn that only
    produces prose reaches the CLI channel via the outbox."""
    d = _make_daemon(cfg, monkeypatch)
    _patch_query(monkeypatch, lambda: [_text("Edited the iris; new version wf_1.png."), _result("s1")])
    d.cli_transport = CLITransport(socket_path=tmp_path / "alice.sock")
    dispatched: list[tuple[ChannelRef, str]] = []

    async def fake_dispatch(channel, text, attachments=None, **kw):
        dispatched.append((channel, text))

    monkeypatch.setattr(d.outbox, "dispatch", fake_dispatch)
    origin = ChannelRef(transport="cli", address="conn-1", durable=False,
                        conversation_id="manga-ui-chat")
    msg = InboundMessage(
        principal=Principal(transport="cli", native_id="1000", display_name="Jason"),
        origin=origin, text="markup", timestamp=0.0,
    )
    await _dispatch_module.handle_cli(d, CLIEvent(message=msg))
    assert dispatched == [(origin, "Edited the iris; new version wf_1.png.")]
    assert d._turn_last_outbound == "Edited the iris; new version wf_1.png."
