"""Unit tests for AnthropicKernel.

Uses a CapturingEmitter + a fake SDK query() to exercise the kernel's
block dispatch, event emission, handler fan-out, timeout, and error
paths — without hitting the real Claude subprocess.
"""

from __future__ import annotations

import pathlib

import asyncio
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest

from core.events import CapturingEmitter
from core.kernel import KernelSpec, NullHandler
from kernels.anthropic import AnthropicKernel


# ---------------------------------------------------------------------------
# Fake SDK types — mirror what the real SDK hands back so isinstance checks
# in the kernel still succeed. We monkeypatch the SDK names the kernel
# imports so our fakes flow through.


@dataclass
class _FakeTextBlock:
    text: str


@dataclass
class _FakeToolUseBlock:
    name: str
    input: Any
    id: str


@dataclass
class _FakeThinkingBlock:
    thinking: str


@dataclass
class _FakeAssistantMessage:
    content: list
    error: Any = None


@dataclass
class _FakeUserMessage:
    content: Any


@dataclass
class _FakeToolResultBlock:
    tool_use_id: str
    content: Any = None
    is_error: Any = None


@dataclass
class _FakeResultMessage:
    session_id: str | None = None
    is_error: bool = False
    usage: dict | None = None
    duration_ms: int | None = None
    total_cost_usd: float | None = None
    num_turns: int | None = None
    result: Any = None


@dataclass
class _FakeSystemMessage:
    subtype: str = "init"
    data: dict | None = None


@pytest.fixture
def patched_sdk(monkeypatch):
    """Replace kernel's SDK imports with our fakes."""
    import kernels.anthropic.kernel as k

    monkeypatch.setattr(k, "AssistantMessage", _FakeAssistantMessage)
    monkeypatch.setattr(k, "UserMessage", _FakeUserMessage)
    monkeypatch.setattr(k, "ResultMessage", _FakeResultMessage)
    monkeypatch.setattr(k, "SystemMessage", _FakeSystemMessage)
    monkeypatch.setattr(k, "TextBlock", _FakeTextBlock)
    monkeypatch.setattr(k, "ToolUseBlock", _FakeToolUseBlock)
    monkeypatch.setattr(k, "ToolResultBlock", _FakeToolResultBlock)
    monkeypatch.setattr(k, "ThinkingBlock", _FakeThinkingBlock)
    monkeypatch.setattr(k, "ClaudeAgentOptions", lambda **kw: SimpleNamespace(**kw))


def _install_fake_query(monkeypatch, messages):
    """Install a fake query() that yields the given messages in order."""
    import kernels.anthropic.kernel as k

    async def fake_query(*, prompt, options):
        for msg in messages:
            yield msg

    monkeypatch.setattr(k, "query", fake_query)


# ---------------------------------------------------------------------------
# Tests


@pytest.mark.asyncio
async def test_kernel_emits_events_for_text_tool_and_result(patched_sdk, monkeypatch):
    messages = [
        _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
        _FakeAssistantMessage(
            content=[_FakeToolUseBlock(name="Bash", input={"command": "ls"}, id="t1")]
        ),
        _FakeUserMessage(content="tool result text"),
        _FakeResultMessage(
            session_id="sess-1", duration_ms=42, total_cost_usd=0.01, num_turns=1
        ),
    ]
    _install_fake_query(monkeypatch, messages)

    cap = CapturingEmitter()
    kernel = AnthropicKernel(cap, correlation_id="c-1")
    result = await kernel.run(
        "hello", KernelSpec(model="m", allowed_tools=["Bash"], max_seconds=0)
    )

    assert result.text == "hi"
    assert result.session_id == "sess-1"
    assert result.cost_usd == 0.01
    assert result.is_error is False

    kinds = [e["event"] for e in cap.events]
    assert "assistant_text" in kinds
    assert "tool_use" in kinds
    assert "user_message" in kinds
    assert "result" in kinds

    text_ev = cap.of_kind("assistant_text")[0]
    assert text_ev["text"] == "hi"
    assert text_ev["turn_id"] == "c-1"

    tool_ev = cap.of_kind("tool_use")[0]
    assert tool_ev["name"] == "Bash"
    assert tool_ev["id"] == "t1"


@pytest.mark.asyncio
async def test_kernel_fires_handlers_for_each_block(patched_sdk, monkeypatch):
    messages = [
        _FakeAssistantMessage(
            content=[
                _FakeThinkingBlock(thinking="reasoning..."),
                _FakeTextBlock(text="final"),
                _FakeToolUseBlock(name="Read", input={"file_path": "/x"}, id="t2"),
            ]
        ),
        _FakeResultMessage(session_id="sess-2"),
    ]
    _install_fake_query(monkeypatch, messages)

    seen: dict[str, list] = {"text": [], "tool": [], "thinking": [], "result": []}

    class SpyHandler(NullHandler):
        async def on_text(self, text):
            seen["text"].append(text)

        async def on_tool_use(self, name, input, id):
            seen["tool"].append(name)

        async def on_thinking(self, text):
            seen["thinking"].append(text)

        async def on_result(self, msg):
            seen["result"].append(msg.session_id)

    cap = CapturingEmitter()
    kernel = AnthropicKernel(cap)
    await kernel.run("x", KernelSpec(model="m"), handlers=[SpyHandler()])

    assert seen["text"] == ["final"]
    assert seen["tool"] == ["Read"]
    assert seen["thinking"] == ["reasoning..."]
    assert seen["result"] == ["sess-2"]


@pytest.mark.asyncio
async def test_kernel_fires_on_tool_result_from_user_message(patched_sdk, monkeypatch):
    messages = [
        _FakeAssistantMessage(
            content=[_FakeToolUseBlock(name="Bash", input={"command": "ls"}, id="t1")]
        ),
        _FakeUserMessage(
            content=[
                _FakeToolResultBlock(
                    tool_use_id="t1", content="out", is_error=None
                )
            ]
        ),
        _FakeResultMessage(session_id="sess-3"),
    ]
    _install_fake_query(monkeypatch, messages)

    fired: list[tuple] = []

    class SpyHandler(NullHandler):
        async def on_tool_result(self, tool_use_id, content, is_error):
            fired.append((tool_use_id, content, is_error))

    cap = CapturingEmitter()
    kernel = AnthropicKernel(cap, correlation_id="c-r")
    await kernel.run("x", KernelSpec(model="m"), handlers=[SpyHandler()])

    # is_error None coerces to False; the boundary signal carries the id.
    assert fired == [("t1", "out", False)]
    tr = cap.of_kind("tool_result")
    assert tr and tr[0]["id"] == "t1" and tr[0]["is_error"] is False


@pytest.mark.asyncio
async def test_kernel_silent_suppresses_emission_but_fires_handlers(
    patched_sdk, monkeypatch
):
    messages = [
        _FakeAssistantMessage(content=[_FakeTextBlock(text="silent text")]),
        _FakeResultMessage(session_id="s"),
    ]
    _install_fake_query(monkeypatch, messages)

    fired: list[str] = []

    class H(NullHandler):
        async def on_text(self, text):
            fired.append(text)

    cap = CapturingEmitter()
    kernel = AnthropicKernel(cap, correlation_id="c", silent=True)
    await kernel.run("x", KernelSpec(model="m"), handlers=[H()])

    assert fired == ["silent text"]  # handlers still run
    assert cap.events == []  # no events emitted


@pytest.mark.asyncio
async def test_kernel_timeout_returns_error_result(patched_sdk, monkeypatch):
    async def slow_query(*, prompt, options):
        await asyncio.sleep(10)
        # never yields
        if False:
            yield None

    import kernels.anthropic.kernel as k

    monkeypatch.setattr(k, "query", slow_query)

    cap = CapturingEmitter()
    kernel = AnthropicKernel(cap, correlation_id="c")
    # 0.05s timeout — cancels the sleep(10) above
    result = await kernel.run("x", KernelSpec(model="m", max_seconds=1))

    # max_seconds=1 hits real timer. Use a smaller fraction by patching
    # asyncio.timeout instead? Simpler: use max_seconds=1 and confirm error
    # semantics — test suite already runs in <1s per test, so this adds ~1s.
    # For speed, we could pass a fractional spec but the kernel expects int.
    assert result.is_error is True
    assert result.error == "timeout"
    assert cap.of_kind("timeout"), "kernel should emit a timeout event"


@pytest.mark.asyncio
async def test_kernel_raises_on_rate_limit(patched_sdk, monkeypatch):
    messages = [_FakeAssistantMessage(content=[], error="rate_limit")]
    _install_fake_query(monkeypatch, messages)

    cap = CapturingEmitter()
    kernel = AnthropicKernel(cap)
    with pytest.raises(RuntimeError, match="rate_limit"):
        await kernel.run("x", KernelSpec(model="m"))


@pytest.mark.asyncio
async def test_kernel_says_why_there_is_no_answer(patched_sdk, monkeypatch):
    """A safety filter and a history the API can't take have the same error code."""
    flagged = "API Error: Some Model's safeguards flagged this message."
    for text, reason in ((flagged, "safety"), ("API Error: 400", "refused"), ("Prompt is too long", "too_long")):
        _install_fake_query(monkeypatch, [_FakeAssistantMessage(content=[_FakeTextBlock(text=text)], error="invalid_request")])
        with pytest.raises(RuntimeError, match="^claude error: invalid_request$") as caught:
            await AnthropicKernel(CapturingEmitter()).run("x", KernelSpec(model="m"))
        assert caught.value.reason == reason


@pytest.mark.asyncio
async def test_kernel_raises_on_result_is_error(patched_sdk, monkeypatch):
    messages = [
        _FakeAssistantMessage(content=[_FakeTextBlock(text="partial")]),
        _FakeResultMessage(is_error=True, result="claude failed"),
    ]
    _install_fake_query(monkeypatch, messages)

    cap = CapturingEmitter()
    kernel = AnthropicKernel(cap)
    with pytest.raises(RuntimeError, match="claude result error"):
        await kernel.run("x", KernelSpec(model="m"))


@pytest.mark.asyncio
async def test_kernel_resume_passes_through_to_options(patched_sdk, monkeypatch):
    captured: dict[str, Any] = {}

    async def capturing_query(*, prompt, options):
        captured["options"] = options
        yield _FakeResultMessage(session_id="s")

    import kernels.anthropic.kernel as k

    monkeypatch.setattr(k, "query", capturing_query)

    cap = CapturingEmitter()
    kernel = AnthropicKernel(cap)
    await kernel.run(
        "prompt",
        KernelSpec(model="m", resume="prev-session-id", mcp_servers={"x": 1}),
    )

    opts = captured["options"]
    assert opts.resume == "prev-session-id"
    assert opts.mcp_servers == {"x": 1}
    assert opts.model == "m"


@pytest.mark.asyncio
async def test_kernel_passes_append_system_prompt_to_options(patched_sdk, monkeypatch):
    """Plan 05 phase 2: KernelSpec.append_system_prompt threads through
    to ClaudeAgentOptions so the SDK adds it to its default system
    prompt. ``None`` (the default) keeps the kwarg out of the options
    so we don't break callers running on an older SDK."""
    captured: dict[str, Any] = {}

    async def capturing_query(*, prompt, options):
        captured["options"] = options
        path = options.extra_args["append-system-prompt-file"]
        captured["path"] = path
        captured["content"] = pathlib.Path(path).read_text(encoding="utf-8")
        captured["mode"] = pathlib.Path(path).stat().st_mode & 0o777
        captured["dir_mode"] = pathlib.Path(path).parent.stat().st_mode & 0o777
        yield _FakeResultMessage(session_id="s")

    import kernels.anthropic.kernel as k

    monkeypatch.setattr(k, "query", capturing_query)

    cap = CapturingEmitter()
    kernel = AnthropicKernel(cap)
    await kernel.run(
        "prompt",
        KernelSpec(
            model="m",
            append_system_prompt="You are Alice. Talk to Friend. ✓ 🦙",
        ),
    )

    opts = captured["options"]
    # Default Claude Code prompt kept (preset with no ``append`` → the
    # SDK adds no argv flag); persona appended from a private file so it
    # never sits in the CLI's argv.
    assert opts.system_prompt == {"type": "preset", "preset": "claude_code"}
    assert captured["content"] == "You are Alice. Talk to Friend. ✓ 🦙"
    assert captured["mode"] == 0o600 and captured["dir_mode"] == 0o700
    # Removed once the turn is over.
    assert not pathlib.Path(captured["path"]).parent.exists()


@pytest.mark.asyncio
async def test_kernel_append_prompt_file_removed_on_error(patched_sdk, monkeypatch):
    captured: dict[str, Any] = {}

    async def failing_query(*, prompt, options):
        captured["path"] = options.extra_args["append-system-prompt-file"]
        raise RuntimeError("cli died")
        yield  # pragma: no cover

    import kernels.anthropic.kernel as k

    monkeypatch.setattr(k, "query", failing_query)
    with pytest.raises(RuntimeError, match="cli died"):
        await AnthropicKernel(CapturingEmitter()).run(
            "prompt", KernelSpec(model="m", append_system_prompt="persona")
        )
    assert not pathlib.Path(captured["path"]).parent.exists()


def test_real_sdk_cli_argv_has_no_persona_text(tmp_path) -> None:
    """Build the actual claude CLI command line with the real SDK
    transport: the persona must appear only as a file path."""
    from claude_agent_sdk._internal.transport.subprocess_cli import (
        SubprocessCLITransport,
    )

    persona = "PERSONA-SECRET-4411 user.about: private notes"
    f = tmp_path / "p.md"
    f.write_text(persona)
    opts = AnthropicKernel(CapturingEmitter())._build_options(
        KernelSpec(model="m", append_system_prompt=persona),
        append_system_prompt_path=str(f),
    )
    import dataclasses

    opts = dataclasses.replace(opts, cli_path="/usr/bin/true")
    t = SubprocessCLITransport(prompt="hi", options=opts)
    if getattr(t, "_cli_path", "x") is None:
        t._cli_path = "/usr/bin/true"
    try:
        cmd = t._build_command()
    except Exception as exc:  # noqa: BLE001 — CLI binary lookup etc.
        pytest.skip(f"SDK transport unavailable: {exc}")
    assert not any("PERSONA-SECRET-4411" in c for c in cmd)
    assert "--append-system-prompt" not in cmd
    i = cmd.index("--append-system-prompt-file")
    assert cmd[i + 1] == str(f)


def test_build_options_refuses_inline_append_prompt() -> None:
    with pytest.raises(ValueError):
        AnthropicKernel(CapturingEmitter())._build_options(
            KernelSpec(model="m", append_system_prompt="persona")
        )


@pytest.mark.asyncio
async def test_kernel_omits_append_system_prompt_when_none(patched_sdk, monkeypatch):
    captured: dict[str, Any] = {}

    async def capturing_query(*, prompt, options):
        captured["options"] = options
        yield _FakeResultMessage(session_id="s")

    import kernels.anthropic.kernel as k

    monkeypatch.setattr(k, "query", capturing_query)

    cap = CapturingEmitter()
    kernel = AnthropicKernel(cap)
    await kernel.run("prompt", KernelSpec(model="m"))

    opts = captured["options"]
    # Without a personae fragment the kernel must NOT set system_prompt
    # at all — the SDK's default preset stays in effect.
    assert not hasattr(opts, "system_prompt")


@pytest.mark.asyncio
async def test_kernel_without_correlation_id_omits_turn_id(patched_sdk, monkeypatch):
    messages = [
        _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
        _FakeResultMessage(session_id="s"),
    ]
    _install_fake_query(monkeypatch, messages)

    cap = CapturingEmitter()
    kernel = AnthropicKernel(cap)  # no correlation_id
    await kernel.run("x", KernelSpec(model="m"))

    for ev in cap.events:
        assert "turn_id" not in ev, f"event {ev} should not carry a turn_id"


def test_interrupt_goes_down_the_open_stdin_and_ends_the_run(monkeypatch, tmp_path):
    """What the CLI does then was tried with the real one: it ends the request and
    running tools, completes the transcript and answers with an error result."""
    from claude_agent_sdk import ResultMessage
    from kernels.anthropic import kernel as k

    sent = []

    async def fake_query(*, prompt, options):
        async for msg in prompt:
            sent.append(msg)
            if msg["type"] == "user":
                kernel.interrupt()
            else:
                yield ResultMessage(
                    subtype="error_during_execution", duration_ms=1, duration_api_ms=1, is_error=True,
                    num_turns=1, session_id="s1", total_cost_usd=0.0, usage={}, result=None,
                )

    monkeypatch.setattr(k, "query", fake_query)
    monkeypatch.setattr(k, "ResultMessage", ResultMessage)
    kernel = k.AnthropicKernel(CapturingEmitter())
    result = asyncio.run(asyncio.wait_for(kernel.run("hi", KernelSpec(model="m", end_on_result=True)), 5))
    assert [m["type"] for m in sent] == ["user", "control_request"] and sent[1]["request"] == {"subtype": "interrupt"}
    assert (result.error, result.session_id) == ("interrupted", "s1")


@pytest.mark.asyncio
@pytest.mark.parametrize("level,parent,told", [
    ("off", None, ["It isn't switched on. I'm doing it now."]),
    ("off", "t0", []),                    # a sub-agent's
    ("low", None, []), ("medium", None, []), (None, None, []),      # may be reasoning
])
async def test_what_she_wrote_before_a_tool_call_isnt_lost(patched_sdk, monkeypatch, level, parent, told):
    """30 December, 08:15 and 08:50: the answer came as a thinking block in front of two tool calls."""
    said = _FakeAssistantMessage(content=[_FakeThinkingBlock(thinking=""),
                                          _FakeThinkingBlock(thinking="It isn't switched on. I'm doing it now.\n\n"),
                                          _FakeToolUseBlock(name="Agent", input={}, id="t1")])
    said.parent_tool_use_id = parent
    _install_fake_query(monkeypatch, [said, _FakeResultMessage(session_id="s")])
    got: list[str] = []

    class Spy(NullHandler):
        async def on_update(self, text):
            got.append(text)

    class Old:                                # written before there was such a thing
        def __getattr__(self, name):
            if name == "on_update":
                raise AttributeError(name)
            return getattr(NullHandler(), name)

    await AnthropicKernel(CapturingEmitter()).run("x", KernelSpec(model="m", thinking=level), handlers=[Old(), Spy()])
    assert got == told
