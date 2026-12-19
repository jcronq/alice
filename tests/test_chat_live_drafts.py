"""Live reply drafts for CLI/WS turns (feat/chat-live-stream).

Covers the tolerant partial-JSON extractor, the DraftStreamer state
machine, delta mapping in both kernels (fake streams — no live LLM),
the daemon wiring end to end through ``handle_cli``, and the two hard
guarantees: Signal turns emit nothing new, and a failing draft path
never changes the turn's outcome.
"""

from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest
from claude_agent_sdk import StreamEvent, ToolUseBlock, AssistantMessage

from alice_speaking import _dispatch as _dispatch_module
from alice_speaking.pipeline import drafts as drafts_module
from alice_speaking.pipeline.drafts import DraftStreamer, extract_partial_string
from alice_speaking.transports import ChannelRef, InboundMessage, Principal
from alice_speaking.transports.cli import CLIEvent, CLITransport
from core.kernel import KernelSpec, NullHandler, StreamDelta
from kernels.pi.translator import PiEventTranslator

from tests.test_missed_reply_guardrail import _make_daemon, _result, _text


# ---------------------------------------------------------------------------
# extract_partial_string


def _prefixes_ok(obj: dict, key: str) -> None:
    full = json.dumps(obj)
    want = obj[key]
    seen_full = False
    for k in range(len(full) + 1):
        got = extract_partial_string(full[:k], key)
        assert got is None or want.startswith(got), (k, full[:k], got)
        seen_full = seen_full or got == want
    assert seen_full
    assert extract_partial_string(full, key) == want


@pytest.mark.parametrize(
    "message",
    [
        "plain",
        'quotes "inside" and \\ backslashes',
        "newline\nand\ttab\r\n",
        "café — ünïcödé",
        "emoji 😀 pair 👍🏽 end",
        "\u0001 control \u001f",
        "",
    ],
)
def test_extractor_prefix_property_ascii_escaped(message: str) -> None:
    _prefixes_ok({"recipient": "self", "message": message}, "message")


def test_extractor_non_ascii_raw_utf8() -> None:
    full = json.dumps({"recipient": "self", "message": "日本語 😀"}, ensure_ascii=False)
    want = "日本語 😀"
    assert extract_partial_string(full, "message") == want
    for k in range(len(full) + 1):
        got = extract_partial_string(full[:k], "message")
        assert got is None or want.startswith(got)


@pytest.mark.parametrize(
    "buf,want",
    [
        ('{"message": "ab\\', "ab"),  # split right after backslash
        ('{"message": "ab\\u00', "ab"),  # split mid \\u escape
        ('{"message": "ab\\u00e9', "abé"),
        ('{"message": "x\\ud83d', "x"),  # high surrogate, low half pending
        ('{"message": "x\\ud83d\\', "x"),
        ('{"message": "x\\ud83d\\ude0', "x"),
        ('{"message": "x\\ud83d\\ude00', "x😀"),
        ('{"message": "x\\ud83dy', "x�y"),  # lone surrogate → U+FFFD
        ('{"message": "a\\qb"', "aqb"),  # unknown escape tolerated
    ],
)
def test_extractor_split_mid_escape(buf: str, want: str) -> None:
    assert extract_partial_string(buf, "message") == want


def test_extractor_key_order_and_nesting() -> None:
    buf = '{"meta": {"message": "nested", "n": [1, "]"]}, "x": 3, "message": "top'
    assert extract_partial_string(buf, "message") == "top"
    assert extract_partial_string('{"recipient": "se', "message") is None
    assert extract_partial_string('{"recipient": "self", "mess', "message") is None
    assert extract_partial_string('{"message": 12}', "message") is None
    assert extract_partial_string("", "message") is None
    assert extract_partial_string("[1,2]", "message") is None
    assert extract_partial_string('  {  "message"  :  "sp', "message") == "sp"


def test_extractor_key_text_inside_another_value_is_ignored() -> None:
    buf = '{"note": "the \\"message\\": \\"fake\\"", "message": "real'
    assert extract_partial_string(buf, "message") == "real"


# ---------------------------------------------------------------------------
# DraftStreamer


class _Push:
    """Records draft-wire events; ``activity`` (metadata) goes to its own list."""

    def __init__(self, fail: bool = False) -> None:
        self.events: list[dict] = []
        self.activity: list[dict] = []
        self.fail = fail

    async def __call__(self, channel: Any, event: dict) -> None:
        if self.fail:
            raise RuntimeError("socket gone")
        (self.activity if event.get("type") == "activity" else self.events).append(event)

    def types(self) -> list[str]:
        return [e["type"] for e in self.events]


def _streamer(push: _Push, **kw: Any) -> DraftStreamer:
    ch = ChannelRef(transport="cli", address="c1", durable=False)
    return DraftStreamer(push=push, channel=ch, turn_id="t1", min_interval_s=0.0, **kw)


def _chunks(s: str, n: int = 3) -> list[str]:
    return [s[i : i + n] for i in range(0, len(s), n)]


async def _stream_send(st: DraftStreamer, key: str, args: dict, name: str = "mcp__alice__send_message") -> None:
    await st.on_stream_delta(StreamDelta(kind="tool_start", key=key, name=name))
    for piece in _chunks(json.dumps(args)):
        await st.on_stream_delta(StreamDelta(kind="tool_input", key=key, delta=piece))
    await st.on_stream_delta(StreamDelta(kind="block_end", key=key))


@pytest.mark.asyncio
async def test_send_message_draft_grows_then_finalizes() -> None:
    push = _Push()
    st = _streamer(push)
    await _stream_send(st, "a1:0", {"recipient": "self", "message": "Hello there, Jason"})
    drafts = [e["text"] for e in push.events if e["type"] == "draft"]
    assert len(drafts) >= 3
    assert all(b.startswith(a) for a, b in zip(drafts, drafts[1:]))  # grows
    assert drafts[-1] == "Hello there, Jason"
    assert {e["reply_index"] for e in push.events} == {0}
    assert all(e["source"] == "send_message" for e in push.events)
    await st.on_tool_use("mcp__alice__send_message", {"recipient": "self", "message": "Hello there, Jason"}, "tu1")
    await st.finalize("Hello there, Jason")
    assert push.events[-1] == {"type": "reply", "turn_id": "t1", "reply_index": 0, "text": "Hello there, Jason"}
    await st.close()
    assert "draft_cancel" not in push.types()


@pytest.mark.asyncio
async def test_two_send_messages_get_separate_indexes() -> None:
    push = _Push()
    st = _streamer(push)
    await _stream_send(st, "a1:0", {"recipient": "self", "message": "first"})
    await st.finalize("first")
    await _stream_send(st, "a2:0", {"recipient": "reply", "message": "second"})
    await st.finalize("second")
    replies = [(e["reply_index"], e["text"]) for e in push.events if e["type"] == "reply"]
    assert replies == [(0, "first"), (1, "second")]


@pytest.mark.asyncio
async def test_finalize_before_on_tool_use_does_not_resurrect_draft() -> None:
    """The SDK may run the MCP send before our consumer sees the block."""
    push = _Push()
    st = _streamer(push)
    await _stream_send(st, "a1:0", {"recipient": "self", "message": "hi"})
    await st.finalize("hi")
    n = len(push.events)
    await st.on_tool_use("send_message", {"recipient": "self", "message": "hi"}, "tu1")
    assert len(push.events) == n
    await st.close()
    assert push.types()[-1] == "reply"


@pytest.mark.asyncio
async def test_non_self_recipient_never_streams() -> None:
    push = _Push()
    st = _streamer(push)
    await _stream_send(st, "a1:0", {"recipient": "jason", "message": "goes to Signal"})
    await st.on_tool_use("send_message", {"recipient": "jason", "message": "goes to Signal"}, "tu1")
    assert push.events == []


@pytest.mark.asyncio
async def test_recipient_must_be_complete_before_streaming() -> None:
    push = _Push()
    st = _streamer(push)
    await st.on_stream_delta(StreamDelta(kind="tool_start", key="k", name="send_message"))
    # "self" is a prefix of "selfish" — must not decide early.
    await st.on_stream_delta(StreamDelta(kind="tool_input", key="k", delta='{"recipient": "self'))
    await st.on_stream_delta(StreamDelta(kind="tool_input", key="k", delta='ish", "message": "x'))
    assert push.events == []


@pytest.mark.asyncio
async def test_text_fallback_draft_and_finalize() -> None:
    push = _Push()
    st = _streamer(push)
    for piece in ["  Here", " is", " the answer."]:
        await st.on_stream_delta(StreamDelta(kind="text", key="a1:0", delta=piece))
    drafts = [e for e in push.events if e["type"] == "draft"]
    assert drafts[-1]["text"] == "Here is the answer." and drafts[-1]["source"] == "text"
    await st.finalize("Here is the answer.")
    assert push.events[-1]["type"] == "reply" and push.events[-1]["reply_index"] == drafts[-1]["reply_index"]


@pytest.mark.asyncio
async def test_narration_draft_cancelled_when_send_message_starts() -> None:
    push = _Push()
    st = _streamer(push)
    await st.on_stream_delta(StreamDelta(kind="text", key="a1:0", delta="Let me check."))
    await _stream_send(st, "a1:1", {"recipient": "self", "message": "Done."})
    types = push.types()
    assert types[0] == "draft" and push.events[0]["source"] == "text"
    assert "draft_cancel" in types
    assert types.index("draft_cancel") < max(i for i, t in enumerate(types) if t == "draft")
    # Later narration never re-opens a text draft.
    await st.on_stream_delta(StreamDelta(kind="text", key="a2:0", delta="more prose"))
    assert all(e.get("text") != "more prose" for e in push.events)


@pytest.mark.asyncio
async def test_close_cancels_orphan_drafts() -> None:
    push = _Push()
    st = _streamer(push)
    await st.on_stream_delta(StreamDelta(kind="text", key="a1:0", delta="partial"))
    await st.close()
    assert push.types() == ["draft", "draft_cancel"]
    assert st.closed


@pytest.mark.asyncio
async def test_close_keeps_unfinished_send_when_nothing_delivered() -> None:
    """The only reply text of the turn is never retracted."""
    push = _Push()
    st = _streamer(push)
    await st.on_stream_delta(StreamDelta(kind="tool_start", key="k", name="send_message"))
    await st.on_stream_delta(StreamDelta(kind="tool_input", key="k", delta='{"recipient": "self", "message": "Half'))
    await st.close()
    assert push.types() == ["draft"]


@pytest.mark.asyncio
async def test_close_cancels_superseded_send_once_a_reply_was_delivered() -> None:
    push = _Push()
    st = _streamer(push)
    await st.on_stream_delta(StreamDelta(kind="tool_start", key="k1", name="send_message"))
    await st.on_stream_delta(StreamDelta(kind="tool_input", key="k1", delta='{"recipient": "self", "message": "Fir'))
    await _stream_send(st, "k2", {"recipient": "self", "message": "Second"})
    await st.on_tool_use("send_message", {"recipient": "self", "message": "Second"}, "x")
    await st.finalize("Second")
    await st.close()
    cancels = [e["reply_index"] for e in push.events if e["type"] == "draft_cancel"]
    # Replies pair with drafts in call order, so the reply lands on index 0
    # and the leftover draft (1) is the one retired.
    assert cancels == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["arg", "flag"])
async def test_failed_turn_keeps_every_partial_draft(how: str) -> None:
    push = _Push()
    st = _streamer(push)
    await st.on_stream_delta(StreamDelta(kind="text", key="a1:0", delta="partial narration"))
    if how == "flag":
        st.turn_failed = True
        await st.close()
    else:
        await st.close(failed=True)
    assert "draft_cancel" not in push.types() and st.closed


@pytest.mark.asyncio
async def test_activity_is_metadata_only_and_transitions_once() -> None:
    push = _Push()
    st = _streamer(push)
    await st.on_stream_delta(StreamDelta(kind="thinking_start", key="a1:0"))
    await st.on_stream_delta(StreamDelta(kind="thinking_start", key="a1:0"))  # no repeat
    await _stream_send(st, "a1:1", {"recipient": "self", "message": "Answer"})
    await st.on_stream_delta(StreamDelta(kind="thinking_start", key="a2:0"))
    assert [a["state"] for a in push.activity] == ["thinking", "writing", "thinking"]
    assert all(set(a) == {"type", "turn_id", "state"} for a in push.activity)


@pytest.mark.asyncio
async def test_throttle_coalesces_and_flushes_on_block_end() -> None:
    push = _Push()
    t = [0.0]
    ch = ChannelRef(transport="cli", address="c1", durable=False)
    st = DraftStreamer(push=push, channel=ch, turn_id="t", min_interval_s=1.0, clock=lambda: t[0])
    await _stream_send(st, "k", {"recipient": "self", "message": "abcdefghijkl"})
    drafts = [e["text"] for e in push.events if e["type"] == "draft"]
    assert len(drafts) == 2  # first piece + flush at block_end
    assert drafts[-1] == "abcdefghijkl"


@pytest.mark.asyncio
async def test_push_failure_disables_quietly() -> None:
    push = _Push(fail=True)
    st = _streamer(push)
    await _stream_send(st, "k", {"recipient": "self", "message": "hello"})  # no raise
    await st.on_tool_use("send_message", {"recipient": "self", "message": "hello"}, "x")
    await st.finalize("hello")
    await st.close()
    assert st.failed


def test_draft_channel_for_only_cli_ws() -> None:
    for t in ("cli", "ws"):
        assert drafts_module.draft_channel_for(ChannelRef(transport=t, address="a", durable=False))
    for t in ("signal", "discord", "viewer-chat", "a2a", "gmail"):
        assert drafts_module.draft_channel_for(ChannelRef(transport=t, address="a", durable=True)) is None
    assert drafts_module.draft_channel_for(None) is None


# ---------------------------------------------------------------------------
# Kernel delta mapping (fake streams)


class _Collect(NullHandler):
    def __init__(self) -> None:
        self.deltas: list[StreamDelta] = []

    async def on_stream_delta(self, delta: StreamDelta) -> None:
        self.deltas.append(delta)


def _se(event: dict, parent: str | None = None) -> StreamEvent:
    return StreamEvent(uuid="u", session_id="s", event=event, parent_tool_use_id=parent)


def _anthropic_tool_stream(args: dict, *, name: str = "mcp__alice__send_message") -> list[Any]:
    raw = json.dumps(args)
    out: list[Any] = [
        _se({"type": "message_start", "message": {}}),
        _se({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
        _se({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "On it."}}),
        _se({"type": "content_block_stop", "index": 0}),
        _se({"type": "content_block_start", "index": 1,
             "content_block": {"type": "tool_use", "id": "tu1", "name": name, "input": {}}}),
    ]
    for piece in _chunks(raw, 5):
        out.append(_se({"type": "content_block_delta", "index": 1,
                        "delta": {"type": "input_json_delta", "partial_json": piece}}))
    out.append(_se({"type": "content_block_stop", "index": 1}))
    # Sub-agent stream events must be ignored.
    out.append(_se({"type": "content_block_delta", "index": 0,
                    "delta": {"type": "text_delta", "text": "SUBAGENT"}}, parent="tuX"))
    out.append(AssistantMessage(content=[ToolUseBlock(id="tu1", name=name, input=args)], model="m"))
    out.append(_result("s1"))
    return out


def _anthropic_kernel(monkeypatch, messages: list[Any], captured: dict):
    from core.events import CapturingEmitter  # type: ignore[attr-defined]

    async def fake_query(*, prompt: str, options: Any):
        captured["options"] = options
        for m in messages:
            yield m

    monkeypatch.setattr("kernels.anthropic.kernel.query", lambda **kw: fake_query(**kw))
    from kernels.anthropic.kernel import AnthropicKernel

    return AnthropicKernel(CapturingEmitter())


@pytest.fixture
def _emitter_cls(monkeypatch):
    import core.events as ev

    class CapturingEmitter:
        def __init__(self) -> None:
            self.rows: list = []

        def emit(self, event: str, **fields: Any) -> None:
            self.rows.append((event, fields))

    monkeypatch.setattr(ev, "CapturingEmitter", CapturingEmitter, raising=False)
    return CapturingEmitter


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_partial", [True, False])
async def test_anthropic_kernel_maps_stream_events(monkeypatch, _emitter_cls, stream_partial) -> None:
    args = {"recipient": "self", "message": "Hi \"J\" 😀"}
    captured: dict = {}
    kernel = _anthropic_kernel(monkeypatch, _anthropic_tool_stream(args), captured)
    h = _Collect()
    res = await kernel.run("p", KernelSpec(model="m", stream_partial=stream_partial), handlers=[h])
    assert not res.is_error
    assert getattr(captured["options"], "include_partial_messages", False) is stream_partial
    if not stream_partial:
        assert h.deltas == []
        return
    kinds = [d.kind for d in h.deltas]
    assert kinds[0] == "text" and h.deltas[0].delta == "On it."
    starts = [d for d in h.deltas if d.kind == "tool_start"]
    assert len(starts) == 1 and starts[0].name == "mcp__alice__send_message"
    raw = "".join(d.delta for d in h.deltas if d.kind == "tool_input")
    assert json.loads(raw) == args
    assert all("SUBAGENT" not in d.delta for d in h.deltas)
    assert len({d.key for d in h.deltas if d.kind == "tool_input"}) == 1


@pytest.mark.asyncio
async def test_anthropic_kernel_survives_raising_delta_handler(monkeypatch, _emitter_cls) -> None:
    args = {"recipient": "self", "message": "x"}
    kernel = _anthropic_kernel(monkeypatch, _anthropic_tool_stream(args), {})

    class Boom(NullHandler):
        def __init__(self) -> None:
            self.tool_uses: list = []

        async def on_stream_delta(self, delta: StreamDelta) -> None:
            raise RuntimeError("boom")

        async def on_tool_use(self, name, input, id) -> None:
            self.tool_uses.append(name)

    h = Boom()
    res = await kernel.run("p", KernelSpec(model="m", stream_partial=True), handlers=[h])
    assert not res.is_error and h.tool_uses == ["mcp__alice__send_message"]


def _pi_events(args: dict) -> list[dict]:
    raw = json.dumps(args)
    partial = {"role": "assistant", "content": [{"type": "text", "text": ""},
                                                 {"type": "toolCall", "id": "c1", "name": "send_message", "arguments": {}}]}
    evs: list[dict] = [
        {"type": "message_start", "message": {"role": "assistant", "timestamp": 1}},
        {"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "contentIndex": 0, "delta": "Sure.", "partial": partial}},
        {"type": "message_update", "assistantMessageEvent": {"type": "text_end", "contentIndex": 0, "content": "Sure.", "partial": partial}},
        {"type": "message_update", "assistantMessageEvent": {"type": "toolcall_start", "contentIndex": 1, "partial": partial}},
    ]
    for piece in _chunks(raw, 4):
        evs.append({"type": "message_update", "assistantMessageEvent": {"type": "toolcall_delta", "contentIndex": 1, "delta": piece, "partial": partial}})
    evs.append({"type": "message_update", "assistantMessageEvent": {"type": "toolcall_end", "contentIndex": 1, "partial": partial,
                                                                   "toolCall": {"name": "send_message", "arguments": args}}})
    evs.append({"type": "tool_execution_start", "toolName": "send_message", "args": args, "toolCallId": "c1"})
    return evs


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_partial", [True, False])
async def test_pi_translator_maps_deltas(stream_partial) -> None:
    args = {"recipient": "self", "message": "Pi says \\n hi ✓"}
    tr = PiEventTranslator(lambda *a, **k: None, stream_partial=stream_partial)
    h = _Collect()
    for ev in _pi_events(args):
        await tr.handle(ev, [h])
    if not stream_partial:
        assert h.deltas == []
        return
    starts = [d for d in h.deltas if d.kind == "tool_start"]
    assert [s.name for s in starts] == ["send_message"]
    assert json.loads("".join(d.delta for d in h.deltas if d.kind == "tool_input")) == args
    assert [d.delta for d in h.deltas if d.kind == "text"] == ["Sure."]
    # Text result accumulation unchanged.
    assert tr.to_kernel_result().text == "Sure."


@pytest.mark.asyncio
async def test_pi_thinking_maps_to_metadata_only_delta() -> None:
    """Qwen via llama.cpp: reasoning_content → pi thinking_* events. Only
    a content-free ``thinking_start`` delta may come out of the kernel."""
    secret = "my private chain of thought"
    tr = PiEventTranslator(lambda *a, **k: None, stream_partial=True)
    h = _Collect()
    partial = {"role": "assistant", "content": [{"type": "thinking", "thinking": secret}]}
    for ame in (
        {"type": "thinking_start", "contentIndex": 0, "partial": partial},
        {"type": "thinking_delta", "contentIndex": 0, "delta": secret, "partial": partial},
        {"type": "thinking_end", "contentIndex": 0, "content": secret, "partial": partial},
    ):
        await tr.handle({"type": "message_update", "assistantMessageEvent": ame}, [h])
    # thinking_end closes the block (same as Anthropic's content_block_stop).
    assert [d.kind for d in h.deltas] == ["thinking_start", "block_end"]
    assert all(d.delta == "" and d.name is None for d in h.deltas)


@pytest.mark.asyncio
async def test_anthropic_thinking_block_maps_to_metadata_only_delta(monkeypatch, _emitter_cls) -> None:
    msgs = [
        _se({"type": "message_start", "message": {}}),
        _se({"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}}),
        _se({"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "SECRET"}}),
        _se({"type": "content_block_stop", "index": 0}),
        _result("s1"),
    ]
    kernel = _anthropic_kernel(monkeypatch, msgs, {})
    h = _Collect()
    await kernel.run("p", KernelSpec(model="m", stream_partial=True), handlers=[h])
    assert [d.kind for d in h.deltas] == ["thinking_start", "block_end"]
    assert all("SECRET" not in d.delta for d in h.deltas)


@pytest.mark.asyncio
async def test_pi_drafts_end_to_end_through_streamer() -> None:
    args = {"recipient": "self", "message": "streamed from pi"}
    push = _Push()
    st = _streamer(push)
    tr = PiEventTranslator(lambda *a, **k: None, stream_partial=True)
    for ev in _pi_events(args):
        await tr.handle(ev, [st])
    drafts = [e for e in push.events if e["type"] == "draft"]
    assert drafts[0]["source"] == "text"
    sm = [e["text"] for e in drafts if e["source"] == "send_message"]
    assert sm[-1] == "streamed from pi" and len(sm) >= 2
    assert "draft_cancel" in push.types()


# ---------------------------------------------------------------------------
# Daemon end to end (handle_cli / signal) with a fake Anthropic stream


def _patch_query_capture(monkeypatch, messages_fn, captured: list) -> None:
    async def fake_query(*, prompt: str, options: Any):
        captured.append(options)
        for m in messages_fn():
            yield m

    monkeypatch.setattr("kernels.anthropic.kernel.query", lambda **kw: fake_query(**kw))


def _text_stream(text: str) -> list[Any]:
    out: list[Any] = [_se({"type": "message_start", "message": {}})]
    for piece in _chunks(text, 4):
        out.append(_se({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": piece}}))
    out.append(_se({"type": "content_block_stop", "index": 0}))
    out += [_text(text), _result("s1")]
    return out


def _cli_setup(cfg, monkeypatch, tmp_path):
    d = _make_daemon(cfg, monkeypatch)
    d.cli_transport = CLITransport(socket_path=tmp_path / "alice.sock")
    pushed: list[dict] = []

    async def fake_push(channel, event):
        pushed.append(event)

    monkeypatch.setattr(d.cli_transport, "push_lifecycle_event", fake_push)
    dispatched: list[tuple[ChannelRef, str]] = []

    async def fake_dispatch(channel, text, attachments=None, **kw):
        dispatched.append((channel, text))

    monkeypatch.setattr(d.outbox, "dispatch", fake_dispatch)
    origin = ChannelRef(transport="cli", address="conn-1", durable=False, conversation_id="stream-check")
    msg = InboundMessage(
        principal=Principal(transport="cli", native_id="1000", display_name="Jason"),
        origin=origin, text="hello", timestamp=0.0,
    )
    return d, pushed, dispatched, origin, msg


@pytest.mark.asyncio
async def test_handle_cli_streams_fallback_text_drafts(cfg, monkeypatch, tmp_path: pathlib.Path) -> None:
    d, pushed, dispatched, origin, msg = _cli_setup(cfg, monkeypatch, tmp_path)
    captured: list = []
    _patch_query_capture(monkeypatch, lambda: _text_stream("Streaming answer for you."), captured)
    monkeypatch.setattr(drafts_module, "DEFAULT_MIN_INTERVAL_S", 0.0)
    await _dispatch_module.handle_cli(d, CLIEvent(message=msg))

    assert captured[0].include_partial_messages is True
    assert dispatched == [(origin, "Streaming answer for you.")]
    drafts = [e for e in pushed if e["type"] == "draft"]
    assert drafts and drafts[-1]["text"] == "Streaming answer for you."
    replies = [e for e in pushed if e["type"] == "reply"]
    assert len(replies) == 1 and replies[0]["text"] == "Streaming answer for you."
    assert replies[0]["reply_index"] == drafts[-1]["reply_index"]
    assert replies[0]["turn_id"] == drafts[0]["turn_id"]
    assert "draft_cancel" not in [e["type"] for e in pushed]
    assert d.turn_runner.draft_streamer.closed


@pytest.mark.asyncio
async def test_handle_cli_draft_failure_does_not_affect_turn(cfg, monkeypatch, tmp_path: pathlib.Path) -> None:
    d, pushed, dispatched, origin, msg = _cli_setup(cfg, monkeypatch, tmp_path)
    _patch_query_capture(monkeypatch, lambda: _text_stream("Still delivered."), [])

    async def boom(self, *a, **k):
        raise RuntimeError("draft bug")

    monkeypatch.setattr(DraftStreamer, "_on_delta", boom)
    monkeypatch.setattr(DraftStreamer, "finalize", boom)
    monkeypatch.setattr(DraftStreamer, "close", boom)
    await _dispatch_module.handle_cli(d, CLIEvent(message=msg))
    assert dispatched == [(origin, "Still delivered.")]
    assert d._turn_last_outbound == "Still delivered."


@pytest.mark.asyncio
async def test_handle_cli_draft_setup_failure_runs_turn_without_drafts(cfg, monkeypatch, tmp_path) -> None:
    d, pushed, dispatched, origin, msg = _cli_setup(cfg, monkeypatch, tmp_path)
    captured: list = []
    _patch_query_capture(monkeypatch, lambda: [_text("Plain."), _result("s1")], captured)

    def bad_init(self, **kw):
        raise RuntimeError("ctor bug")

    monkeypatch.setattr(DraftStreamer, "__init__", bad_init)
    await _dispatch_module.handle_cli(d, CLIEvent(message=msg))
    assert dispatched == [(origin, "Plain.")]
    assert not getattr(captured[0], "include_partial_messages", False)
    assert not [e for e in pushed if e["type"] in ("draft", "reply", "draft_cancel")]


def test_signal_turn_emits_no_drafts_and_keeps_guardrail(cfg, monkeypatch) -> None:
    """Signal turns: no streamer, no partial-message streaming, and the
    missed-reply guardrail fires exactly as before."""
    import asyncio

    from alice_speaking import missed_reply as missed_reply_module
    from alice_speaking.transports.signal import SignalEnvelope, SignalEvent
    from tests.test_missed_reply_guardrail import _no_send_msgs, _read_events

    monkeypatch.setattr(missed_reply_module, "resolve_instance_name", lambda: "main-alice")
    d = _make_daemon(cfg, monkeypatch)
    captured: list = []
    _patch_query_capture(monkeypatch, _no_send_msgs, captured)
    seen_streamers: list = []
    orig = d.turn_runner._begin_drafts

    def spy(turn_id, *, silent):
        orig(turn_id, silent=silent)
        seen_streamers.append(d.turn_runner.draft_streamer)

    monkeypatch.setattr(d.turn_runner, "_begin_drafts", spy)
    event = SignalEvent(
        envelope=SignalEnvelope(timestamp=100, source="+14357091396", body="hi"),
        sender_name="Carolyn",
    )
    asyncio.run(_dispatch_module.handle_signal(_dispatch_module.DaemonContext(d), [event]))
    assert seen_streamers and all(s is None for s in seen_streamers)
    assert captured and not any(getattr(o, "include_partial_messages", False) for o in captured)
    kinds = [e["event"] for e in _read_events(cfg.event_log_path)]
    assert "missed_reply" in kinds and "fallback_reply_sent" in kinds
    assert len(d.signal.sent) == 1
