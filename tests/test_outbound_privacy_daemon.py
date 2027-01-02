"""The privacy check inside the real daemon. Fakes only, invented people."""

from __future__ import annotations

import asyncio
import json

import pytest

from alice_speaking import _dispatch as dispatch
from alice_speaking.infra.signal_rpc import SignalEnvelope
from alice_speaking.outbound_privacy import OutboundStopped, judge
from alice_speaking.pipeline import outbox as outbox_module
from alice_speaking.transports.base import ChannelRef
from alice_speaking.transports.signal import SignalEvent
from kernels.anthropic.kernel import AnthropicKernel
from tests.test_signal_reactions import CASEY, FRIEND, GROUP, NOW, OWNER, _daemon, _line, _react, _receive

SECRET = "Owner is having his appendix out on Thursday."


@pytest.fixture
def d(cfg, monkeypatch):
    async def stop(model, question):
        return '{"verdict":"stop","category":"health","whose":"owner","secrets":[]}'

    monkeypatch.setattr(judge, "_ask", stop)
    monkeypatch.setattr(outbox_module, "is_quiet_hours", lambda *_a, **_k: False)      # these tests run at night, too
    d = _daemon(cfg, monkeypatch)
    d.privately = []

    async def send(recipient, text, attachments=None, private=False):
        (d.privately if private else d.signal.sent).append((recipient, text))
        return [NOW + 5 + len(d.privately)]

    d.signal.send = send
    return d


def _stopped(d, to=GROUP):
    async def go():
        with pytest.raises(OutboundStopped):
            await d._send_message(ChannelRef("signal", to, durable=True), SECRET)
        await asyncio.sleep(0.02)

    asyncio.run(go())


def test_the_notice_goes_to_his_own_chat_only(d):
    _stopped(d)
    [(to, text)] = d.privately
    assert to == OWNER and SECRET in text and d.signal.sent == []
    assert not d._turn_did_send
    assert "appendix" not in d.cfg.event_log_path.read_text()
    assert not d.signal_transport.group_history.recent(GROUP.removeprefix("group:"))


def test_only_he_in_his_own_chat_can_release_it(d):
    _stopped(d)
    notice = NOW + 6
    _receive(d, _react(FRIEND, NOW + 10, notice), _react(CASEY, NOW + 11, notice, group=True),
             _react(OWNER, NOW + 12, notice, group=True), _line(FRIEND, NOW + 13, message="send it"),
             _line(OWNER, NOW + 14, message="send it", group=True))
    assert d.signal.sent == []
    assert _receive(d, _react(OWNER, NOW + 15, notice)) == []
    assert d.signal.sent == [(GROUP, SECRET)]


def test_what_she_sent_after_all_withdraws_the_notice(d, monkeypatch):
    _stopped(d)

    async def go(model, question):
        return '{"verdict":"go"}'

    monkeypatch.setattr(judge, "_ask", go)
    asyncio.run(d._send_message(ChannelRef("signal", GROUP, durable=True), "He can't make it."))
    assert _receive(d, _react(OWNER, NOW + 15, NOW + 6)) == []
    assert d.signal.sent == [(GROUP, "He can't make it.")]
    assert "There's a newer one" in d.privately[-1][1]


def test_send_it_starts_no_turn(d):
    _stopped(d)
    assert _receive(d, _line(OWNER, NOW + 20, message="Send it")) == []
    assert d.signal.sent == [(GROUP, SECRET)]
    # Nothing is waiting any more: now it is an ordinary message.
    assert len(_receive(d, _line(OWNER, NOW + 21, message="Send it"))) == 1


def test_send_it_after_a_restart_answers_what_she_wrote_last(d):
    """Signal's own list of what was sent is empty then, the one on disk isn't."""
    _stopped(d)
    d.signal_transport.reactions.sent(OWNER, NOW + 10, "Shall I send the letter to the school?")
    d.signal_transport.reactions._load()
    assert len(_receive(d, _line(OWNER, NOW + 20, message="send it"))) == 1
    assert d.signal.sent == []


def test_a_reply_that_quotes_the_notice(d):
    _stopped(d)
    quote = {"id": NOW + 6, "author": "+1", "text": "Stopped"}
    assert _receive(d, _line(OWNER, NOW + 20, message="send it", quote=quote)) == []
    assert d.signal.sent == [(GROUP, SECRET)]


def test_no_apology_after_two_stops(d, monkeypatch):
    d.cfg.speaking["privacy_check"] = {"direct": "on"}

    async def turn(*args, **kwargs):
        for _ in range(2):
            with pytest.raises(OutboundStopped):
                await d._send_message(ChannelRef("signal", FRIEND, durable=True), SECRET)
        d.turn_runner.last_silence_deliberate = False
        return ""

    monkeypatch.setattr(d.turn_runner, "run_turn", turn)
    event = SignalEvent(envelope=SignalEnvelope(timestamp=1, source=FRIEND, body="how is he?"), sender_name="Robin")
    asyncio.run(dispatch.handle_signal(dispatch.DaemonContext(d), [event]))
    assert d.signal.sent == [] and len(d.privately) == 2


def test_the_kernels_log_neither_call_nor_result(monkeypatch):
    from claude_agent_sdk import AssistantMessage, ResultMessage, ToolResultBlock, ToolUseBlock, UserMessage
    from core.kernel import KernelSpec
    import kernels.anthropic.kernel as kernel_module

    async def query(*, prompt, options):
        yield AssistantMessage(content=[ToolUseBlock("t", "mcp__alice__send_message", {"recipient": "self", "message": SECRET})], model="m")
        yield UserMessage(content=[ToolResultBlock("t", [{"type": "text", "text": f"error: [privacy check] {SECRET}"}], True)])
        yield ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1, session_id="s")

    monkeypatch.setattr(kernel_module, "query", query)
    logged = []

    class Emitter:
        def emit(self, event, **kw):
            logged.append({"event": event, **kw})

    asyncio.run(AnthropicKernel(Emitter()).run("hi", KernelSpec(model="m", allowed_tools=[])))
    assert {"tool_use", "tool_result", "user_message"} <= {e["event"] for e in logged}
    assert "appendix" not in json.dumps(logged, default=str)
