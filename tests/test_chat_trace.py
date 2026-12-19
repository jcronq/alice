"""Owner-console thinking + tool-call trace (daemon side).

Covers: the redaction helpers, DraftStreamer trace mode (thinking steps,
tool steps, caps, throttling, fail-safety), the kernel delta mapping
gate (``KernelSpec.stream_thinking``) for both backends, the CLI
transport opt-in, and handle_cli end to end — a turn without the
opt-in emits no trace and streams no thinking text. Fakes only.
"""

from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest
from claude_agent_sdk import AssistantMessage, StreamEvent, ThinkingBlock, ToolUseBlock

from alice_speaking import _dispatch as _dispatch_module
from alice_speaking.pipeline import drafts as drafts_module
from alice_speaking.pipeline.drafts import TRACE_TRANSPORTS, DraftStreamer
from alice_speaking.pipeline.trace_redact import MASK, preview, redact_text, redact_value
from alice_speaking.transports import ChannelRef, InboundMessage, Principal
from alice_speaking.transports.cli import CLIEvent, CLITransport
from core.kernel import KernelSpec, NullHandler, StreamDelta
from kernels.pi.translator import PiEventTranslator

from tests.test_missed_reply_guardrail import _make_daemon, _result, _text


# ---------------------------------------------------------------------------
# Redaction


@pytest.mark.parametrize(
    "raw, secret",
    [
        ("curl -H 'Authorization: Bearer abcDEF1234567890xyz' https://x", "abcDEF1234567890xyz"),
        ("export OPENAI_API_KEY=sk-proj-abcdefghijklmnop1234", "sk-proj-abcdefghijklmnop1234"),
        ('{"password": "hunter2", "user": "jason"}', "hunter2"),
        ("sshpass -p S3cret! ssh cronqj@10.20.30.229", "S3cret!"),
        ("curl -u admin:pa55w0rd http://x", "pa55w0rd"),
        ("postgres://alice:topsecret@db:5432/x", "topsecret"),
        ("X-Api-Key: 12345abcde", "12345abcde"),
        ("gh --token ghp_abcdefghijklmnopqrstuvwxyz0123 pr list", "ghp_abcdefghijklmnopqrstuvwxyz0123"),
        ("tok=ghp_abcdefghijklmnopqrstuvwxyz0123", "ghp_abcdefghijklmnopqrstuvwxyz0123"),
        ("ANTHROPIC key sk-ant-api03-AbCdEfGhIjKlMnOpQrSt", "sk-ant-api03-AbCdEfGhIjKlMnOpQrSt"),
        ("accessToken=abc.def", "abc.def"),
        ("aws AKIAABCDEFGHIJKLMNOP x", "AKIAABCDEFGHIJKLMNOP"),
        ("jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N", "eyJhbGciOiJIUzI1NiJ9"),
        ("-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\n-----END OPENSSH PRIVATE KEY-----", "b3BlbnNzaC1rZXktdjEAAAAA"),
        ("opaque ZxY9aB3cD4eF5gH6iJ7kL8mN9oP0qR1sT2uV", "ZxY9aB3cD4eF5gH6iJ7kL8mN9oP0qR1sT2uV"),
    ],
)
def test_redact_text_masks_secrets(raw: str, secret: str) -> None:
    out = redact_text(raw)
    assert secret not in out
    assert MASK in out


@pytest.mark.parametrize(
    "prose",
    [
        "git log 4f11d9da7927683eef970d95f62f815a594870aa",
        "the token expires soon; basic authentication is fine; authors: 3",
        "cat ~/.ha_token",
        "Read /home/alice/alice/src/alice_speaking/pipeline/drafts.py",
    ],
)
def test_redact_text_leaves_ordinary_text(prose: str) -> None:
    assert redact_text(prose) == prose


def test_redact_value_masks_secret_keys_recursively() -> None:
    v = {"api_key": "zzz", "nested": {"client_secret": "q", "path": "/x"}, "list": ["password=p"]}
    out = redact_value(v)
    assert out["api_key"] == MASK and out["nested"]["client_secret"] == MASK
    assert out["nested"]["path"] == "/x"
    assert "p" not in out["list"][0].split("=", 1)[1].replace(MASK, "")


def test_preview_flattens_content_blocks_and_truncates() -> None:
    blocks = [{"type": "text", "text": "x" * 5000}, {"type": "image", "source": {}}]
    out = preview(blocks, 100)
    assert out.startswith("x" * 100)
    assert "[truncated" in out and len(out) < 200
    pi_result = {"content": [{"type": "text", "text": "ok token=abc123"}], "details": {}}
    assert preview(pi_result, 100) == f"ok token={MASK}"


# ---------------------------------------------------------------------------
# DraftStreamer trace mode


class _Push:
    def __init__(self, fail: bool = False) -> None:
        self.events: list[dict] = []
        self.fail = fail

    async def __call__(self, channel: Any, event: dict) -> None:
        if self.fail:
            raise RuntimeError("socket gone")
        self.events.append(event)

    def traces(self) -> list[dict]:
        return [e["step"] for e in self.events if e["type"] == "trace"]

    def last_steps(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for s in self.traces():
            out[s["id"]] = s
        return out


class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def _streamer(push: _Push, *, trace: bool = True, **kw: Any) -> DraftStreamer:
    ch = ChannelRef(transport="cli", address="c1", durable=False)
    kw.setdefault("trace_interval_s", 0.0)
    return DraftStreamer(
        push=push, channel=ch, turn_id="t1", min_interval_s=0.0, trace=trace,
        wall=lambda: 1000.0, **kw,
    )


@pytest.mark.asyncio
async def test_trace_off_never_emits_trace_or_thinking() -> None:
    push = _Push()
    st = _streamer(push, trace=False)
    await st.on_stream_delta(StreamDelta(kind="thinking_start", key="k0"))
    await st.on_stream_delta(StreamDelta(kind="thinking", key="k0", delta="SECRET THOUGHT"))
    await st.on_stream_delta(StreamDelta(kind="block_end", key="k0"))
    await st.on_thinking("SECRET THOUGHT")
    await st.on_tool_use("Bash", {"command": "ls"}, "tu1")
    await st.on_tool_result("tu1", "out", False)
    await st.close()
    assert not [e for e in push.events if e["type"] == "trace"]
    assert "SECRET" not in json.dumps(push.events)


@pytest.mark.asyncio
async def test_thinking_step_streams_then_syncs_authoritative_text() -> None:
    push = _Push()
    st = _streamer(push)
    await st.on_stream_delta(StreamDelta(kind="thinking_start", key="k0"))
    for piece in ("Let me ", "check the ", "file."):
        await st.on_stream_delta(StreamDelta(kind="thinking", key="k0", delta=piece))
    await st.on_stream_delta(StreamDelta(kind="block_end", key="k0"))
    await st.on_thinking("Let me check the file. (final)")
    texts = [s["text"] for s in push.traces()]
    assert texts[:4] == ["", "Let me ", "Let me check the ", "Let me check the file."]
    final = push.last_steps()
    assert len(final) == 1
    (step,) = final.values()
    assert step["kind"] == "thinking" and step["state"] == "done"
    assert step["text"] == "Let me check the file. (final)"
    assert step["started"] == 1000.0 and step["ended"] == 1000.0


@pytest.mark.asyncio
async def test_on_thinking_without_deltas_creates_step() -> None:
    push = _Push()
    st = _streamer(push)
    await st.on_thinking("whole block at once")
    (step,) = push.last_steps().values()
    assert step["kind"] == "thinking" and step["text"] == "whole block at once"
    assert step["state"] == "done"


@pytest.mark.asyncio
async def test_tool_steps_redact_and_truncate_inputs_and_results(monkeypatch) -> None:
    monkeypatch.setattr(drafts_module, "TRACE_RESULT_CAP", 50)
    push = _Push()
    st = _streamer(push)
    await st.on_tool_use(
        "Bash", {"command": "curl -H 'Authorization: Bearer abcDEF1234567890xyz' http://x"}, "tu1"
    )
    running = push.last_steps()["tc:tu1"]
    assert running["kind"] == "tool" and running["name"] == "Bash" and running["state"] == "running"
    assert "abcDEF1234567890xyz" not in running["input"] and MASK in running["input"]
    await st.on_tool_result("tu1", [{"type": "text", "text": "password=hunter2 " + "y" * 500}], False)
    done = push.last_steps()["tc:tu1"]
    assert done["state"] == "done" and "hunter2" not in done["result"]
    assert "[truncated" in done["result"] and len(done["result"]) < 120
    await st.on_tool_use("Read", {"file_path": "/nope"}, "tu2")
    await st.on_tool_result("tu2", "ENOENT", True)
    assert push.last_steps()["tc:tu2"]["state"] == "error"


@pytest.mark.asyncio
async def test_duplicate_tool_use_is_ignored_and_steps_are_capped(monkeypatch) -> None:
    monkeypatch.setattr(drafts_module, "TRACE_MAX_STEPS", 3)
    push = _Push()
    st = _streamer(push)
    await st.on_tool_use("Read", {"file_path": "/a"}, "tu1")
    await st.on_tool_use("Read", {"file_path": "/a"}, "tu1")
    for i in range(2, 8):
        await st.on_tool_use("Read", {"file_path": f"/{i}"}, f"tu{i}")
    assert len(st._steps) == 3
    # Sliding window: the NEWEST steps are kept and still pushed, so a
    # long turn's live block keeps moving (regression: first-N froze it).
    assert list(st._steps) == ["tc:tu5", "tc:tu6", "tc:tu7"]
    assert push.traces()[-1]["id"] == "tc:tu7"
    await st.on_tool_result("tu7", "ok", False)
    assert push.traces()[-1]["state"] == "done"
    await st.on_tool_result("tu1", "late", False)  # evicted: ignored
    assert push.traces()[-1]["id"] == "tc:tu7"


@pytest.mark.asyncio
async def test_window_evicts_finished_before_running_thinking(monkeypatch) -> None:
    monkeypatch.setattr(drafts_module, "TRACE_MAX_STEPS", 2)
    push = _Push()
    st = _streamer(push)
    await st.on_stream_delta(StreamDelta(kind="thinking_start", key="k0"))
    await st.on_tool_use("Read", {"file_path": "/a"}, "tu1")
    await st.on_tool_use("Read", {"file_path": "/b"}, "tu2")
    # Nothing finished yet, so the oldest (the open thinking step) goes;
    # streaming more thinking into the evicted step must not raise.
    await st.on_stream_delta(StreamDelta(kind="thinking", key="k0", delta="x"))
    assert list(st._steps) == ["tc:tu1", "tc:tu2"] and not st.failed
    await st.on_tool_result("tu1", "ok", False)
    await st.on_tool_use("Read", {"file_path": "/c"}, "tu3")
    # A finished step is evicted before a still-running one.
    assert list(st._steps) == ["tc:tu2", "tc:tu3"]


@pytest.mark.asyncio
async def test_thinking_pushes_are_throttled_and_flushed_on_close() -> None:
    push = _Push()
    clock = _Clock()
    st = _streamer(push, trace_interval_s=1.0, clock=clock)
    await st.on_stream_delta(StreamDelta(kind="thinking_start", key="k0"))
    for piece in "abcdef":
        await st.on_stream_delta(StreamDelta(kind="thinking", key="k0", delta=piece))
    assert [s["text"] for s in push.traces()] == [""]  # opening push only
    clock.t = 5.0
    await st.on_stream_delta(StreamDelta(kind="thinking", key="k0", delta="g"))
    assert push.traces()[-1]["text"] == "abcdefg"
    await st.on_stream_delta(StreamDelta(kind="thinking", key="k0", delta="h"))
    await st.close(failed=True)
    last = push.traces()[-1]
    assert last["text"] == "abcdefgh" and last["state"] == "done"


@pytest.mark.asyncio
async def test_thinking_text_is_redacted() -> None:
    push = _Push()
    st = _streamer(push)
    await st.on_thinking("The key is sk-ant-api03-AbCdEfGhIjKlMnOpQrSt, use it.")
    (step,) = push.last_steps().values()
    assert "AbCdEfGhIjKlMnOpQrSt" not in step["text"]


@pytest.mark.asyncio
async def test_trace_push_failure_disables_quietly() -> None:
    push = _Push(fail=True)
    st = _streamer(push)
    await st.on_tool_use("Bash", {"command": "ls"}, "tu1")
    assert st.failed
    await st.on_tool_result("tu1", "x", False)
    await st.on_thinking("x")
    await st.close()


@pytest.mark.asyncio
async def test_trace_does_not_change_reply_drafts() -> None:
    push = _Push()
    st = _streamer(push)
    await st.on_stream_delta(StreamDelta(kind="tool_start", key="k1", name="mcp__alice__send_message"))
    await st.on_stream_delta(StreamDelta(kind="tool_input", key="k1",
                                         delta=json.dumps({"recipient": "self", "message": "hi"})))
    await st.on_tool_use("mcp__alice__send_message", {"recipient": "self", "message": "hi"}, "tu1")
    drafts = [e for e in push.events if e["type"] == "draft"]
    assert drafts[-1]["text"] == "hi"
    assert push.last_steps()["tc:tu1"]["name"] == "mcp__alice__send_message"


def test_trace_transports_are_cli_only() -> None:
    assert TRACE_TRANSPORTS == frozenset({"cli"})


# ---------------------------------------------------------------------------
# Kernel delta mapping gate


class _Collect(NullHandler):
    def __init__(self) -> None:
        self.deltas: list[StreamDelta] = []
        self.thinking: list[str] = []

    async def on_stream_delta(self, delta: StreamDelta) -> None:
        self.deltas.append(delta)

    async def on_thinking(self, text: str) -> None:
        self.thinking.append(text)


def _pi_thinking(tr_kwargs: dict) -> tuple[PiEventTranslator, list[dict]]:
    tr = PiEventTranslator(lambda *a, **k: None, stream_partial=True, **tr_kwargs)
    secret = "pi private chain"
    partial = {"role": "assistant", "content": [{"type": "thinking", "thinking": secret}]}
    evs = [
        {"type": "thinking_start", "contentIndex": 0, "partial": partial},
        {"type": "thinking_delta", "contentIndex": 0, "delta": "pi private ", "partial": partial},
        {"type": "thinking_delta", "contentIndex": 0, "delta": "chain", "partial": partial},
        {"type": "thinking_end", "contentIndex": 0, "content": secret, "partial": partial},
    ]
    return tr, [{"type": "message_update", "assistantMessageEvent": e} for e in evs]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_thinking", [False, True])
async def test_pi_thinking_text_only_with_stream_thinking(stream_thinking: bool) -> None:
    tr, evs = _pi_thinking({"stream_thinking": stream_thinking})
    h = _Collect()
    for ev in evs:
        await tr.handle(ev, [h])
    kinds = [d.kind for d in h.deltas]
    if stream_thinking:
        assert kinds == ["thinking_start", "thinking", "thinking", "block_end"]
        assert "".join(d.delta for d in h.deltas) == "pi private chain"
    else:
        assert kinds == ["thinking_start", "block_end"]
        assert all(d.delta == "" for d in h.deltas)


@pytest.mark.asyncio
async def test_pi_trace_end_to_end_with_tool_calls() -> None:
    push = _Push()
    st = _streamer(push)
    tr, evs = _pi_thinking({"stream_thinking": True})
    evs += [
        {"type": "tool_execution_start", "toolName": "bash", "toolCallId": "c1",
         "args": {"command": "echo $GITHUB_TOKEN; export GITHUB_TOKEN=ghp_abcdefghijklmnopqrstuvwxyz0123"}},
        {"type": "tool_execution_end", "toolCallId": "c1", "isError": False,
         "result": {"content": [{"type": "text", "text": "done"}], "details": {}}},
    ]
    for ev in evs:
        await tr.handle(ev, [st])
    steps = list(push.last_steps().values())
    assert [s["kind"] for s in steps] == ["thinking", "tool"]
    assert steps[0]["text"] == "pi private chain" and steps[0]["state"] == "done"
    assert steps[1]["name"] == "bash" and "ghp_" not in steps[1]["input"]
    assert steps[1]["result"] == "done" and steps[1]["state"] == "done"


def _se(event: dict) -> StreamEvent:
    return StreamEvent(uuid="u", session_id="s", event=event, parent_tool_use_id=None)


@pytest.fixture
def _anthropic(monkeypatch):
    import core.events as ev

    class CapturingEmitter:
        def emit(self, event: str, **fields: Any) -> None:
            pass

    monkeypatch.setattr(ev, "CapturingEmitter", CapturingEmitter, raising=False)

    def make(messages: list[Any]):
        async def fake_query(*, prompt: str, options: Any):
            for m in messages:
                yield m

        monkeypatch.setattr("kernels.anthropic.kernel.query", lambda **kw: fake_query(**kw))
        from kernels.anthropic.kernel import AnthropicKernel

        return AnthropicKernel(CapturingEmitter())

    return make


def _anthropic_thinking_stream() -> list[Any]:
    from claude_agent_sdk import ToolResultBlock, UserMessage

    return [
        _se({"type": "message_start", "message": {}}),
        _se({"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}}),
        _se({"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Claude "}}),
        _se({"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "reasons"}}),
        _se({"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig"}}),
        _se({"type": "content_block_stop", "index": 0}),
        AssistantMessage(
            content=[
                ThinkingBlock(thinking="Claude reasons", signature="sig"),
                ToolUseBlock(id="tu1", name="Read", input={"file_path": "/etc/hosts"}),
            ],
            model="m",
        ),
        UserMessage(content=[ToolResultBlock(tool_use_id="tu1", content="127.0.0.1 localhost", is_error=False)]),
        _result("s1"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_thinking", [False, True])
async def test_anthropic_thinking_text_only_with_stream_thinking(_anthropic, stream_thinking: bool) -> None:
    kernel = _anthropic(_anthropic_thinking_stream())
    h = _Collect()
    await kernel.run(
        "p", KernelSpec(model="m", stream_partial=True, stream_thinking=stream_thinking), handlers=[h]
    )
    kinds = [d.kind for d in h.deltas]
    if stream_thinking:
        assert kinds == ["thinking_start", "thinking", "thinking", "block_end"]
    else:
        assert kinds == ["thinking_start", "block_end"]
        assert all("reasons" not in d.delta for d in h.deltas)


@pytest.mark.asyncio
async def test_anthropic_trace_end_to_end(_anthropic) -> None:
    kernel = _anthropic(_anthropic_thinking_stream())
    push = _Push()
    st = _streamer(push)
    await kernel.run("p", KernelSpec(model="m", stream_partial=True, stream_thinking=True), handlers=[st])
    steps = list(push.last_steps().values())
    assert [s["kind"] for s in steps] == ["thinking", "tool"]
    assert steps[0]["text"] == "Claude reasons"
    assert steps[1]["name"] == "Read" and "/etc/hosts" in steps[1]["input"]
    assert steps[1]["result"] == "127.0.0.1 localhost"


# ---------------------------------------------------------------------------
# CLI transport opt-in + handle_cli end to end


def _anthropic_turn(text: str) -> list[Any]:
    return [
        _se({"type": "message_start", "message": {}}),
        _se({"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}}),
        _se({"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "PRIVATE-REASONING"}}),
        _se({"type": "content_block_stop", "index": 0}),
        AssistantMessage(content=[ThinkingBlock(thinking="PRIVATE-REASONING", signature="s")], model="m"),
        _se({"type": "message_start", "message": {}}),
        _se({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}}),
        _se({"type": "content_block_stop", "index": 0}),
        _text(text),
        _result("s1"),
    ]


def _cli_setup(cfg, monkeypatch, tmp_path, *, trace: bool):
    d = _make_daemon(cfg, monkeypatch)
    d.cli_transport = CLITransport(socket_path=tmp_path / "alice.sock")
    pushed: list[dict] = []

    async def fake_push(channel, event):
        pushed.append(event)

    monkeypatch.setattr(d.cli_transport, "push_lifecycle_event", fake_push)

    async def fake_dispatch(channel, text, attachments=None, **kw):
        pass

    monkeypatch.setattr(d.outbox, "dispatch", fake_dispatch)
    origin = ChannelRef(transport="cli", address="conn-1", durable=False, conversation_id="alice-console")
    msg = InboundMessage(
        principal=Principal(transport="cli", native_id="1000", display_name="Jason"),
        origin=origin, text="hello", timestamp=0.0,
        metadata={"trace": True} if trace else {},
    )
    captured: list = []

    async def fake_query(*, prompt: str, options: Any):
        captured.append(options)
        for m in _anthropic_turn("Answer."):
            yield m

    monkeypatch.setattr("kernels.anthropic.kernel.query", lambda **kw: fake_query(**kw))
    monkeypatch.setattr(drafts_module, "DEFAULT_MIN_INTERVAL_S", 0.0)
    monkeypatch.setattr(drafts_module, "TRACE_MIN_INTERVAL_S", 0.0)
    return d, pushed, msg


@pytest.mark.asyncio
async def test_handle_cli_with_trace_streams_thinking_steps(cfg, monkeypatch, tmp_path: pathlib.Path) -> None:
    d, pushed, msg = _cli_setup(cfg, monkeypatch, tmp_path, trace=True)
    await _dispatch_module.handle_cli(d, CLIEvent(message=msg))
    steps = [e["step"] for e in pushed if e["type"] == "trace"]
    assert steps and steps[-1]["kind"] == "thinking"
    assert steps[-1]["text"] == "PRIVATE-REASONING"
    assert {e["turn_id"] for e in pushed if e["type"] == "trace"} == {pushed[0]["turn_id"]}
    # The flag is per turn: cleared once the turn ends.
    assert d.turn_runner.trace_requested is False


@pytest.mark.asyncio
async def test_handle_cli_without_trace_never_leaks_thinking(cfg, monkeypatch, tmp_path: pathlib.Path) -> None:
    d, pushed, msg = _cli_setup(cfg, monkeypatch, tmp_path, trace=False)
    await _dispatch_module.handle_cli(d, CLIEvent(message=msg))
    assert not [e for e in pushed if e["type"] == "trace"]
    # (The pre-existing lifecycle ``thinking_chunk`` events reach the
    # in-container CLI client either way; the console relay drops them.
    # The draft vocabulary itself must stay thinking-free.)
    draft_vocab = [e for e in pushed if e["type"] in ("draft", "draft_cancel", "reply", "activity", "trace")]
    assert "PRIVATE-REASONING" not in json.dumps(draft_vocab)
    assert any(e["type"] == "reply" for e in pushed)


@pytest.mark.asyncio
async def test_cli_transport_trace_flag_only_when_true(tmp_path: pathlib.Path) -> None:
    import asyncio
    import os

    t = CLITransport(socket_path=tmp_path / "a.sock", is_allowed=lambda uid: uid == str(os.getuid()))
    await t.start()
    try:
        for payload in (
            {"type": "message", "text": "a", "trace": True},
            {"type": "message", "text": "b", "trace": "yes"},
            {"type": "message", "text": "c"},
        ):
            reader, writer = await asyncio.open_unix_connection(str(tmp_path / "a.sock"))
            writer.write((json.dumps(payload) + "\n").encode())
            await writer.drain()
            await reader.readline()  # ack
            writer.close()
        got = [t._inbox.get_nowait() for _ in range(3)]
    finally:
        await t.stop()
    assert [m.metadata.get("trace") for m in got] == [True, None, None]
