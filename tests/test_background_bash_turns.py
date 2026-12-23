"""Background commands must not hold a Speaking turn open or break the next.

``FakeCli`` stands in for ``claude_agent_sdk.query`` and copies what the
real SDK 0.2.110 / CLI 2.1.191 pair does (checked against the real CLI
with a scripted API, 2026-12-22):

* a string prompt closes the CLI's stdin at the first result; a streamed
  prompt keeps it open until the stream finishes;
* once stdin is closed, every tool call is rejected as if the user had
  declined, because hooks and MCP tools answer over stdin;
* the CLI echoes the prompt, uuid included, when it starts on it, if
  ``--replay-user-messages`` was given.
"""

from __future__ import annotations

import asyncio
import os
import pathlib
import time
from typing import Any

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from alice_speaking import daemon as daemon_module
from alice_speaking.internal import BackgroundTaskCompleteEvent
from alice_speaking.internal import bg_command
from core.kernel import KernelSpec, NullHandler
from kernels.anthropic import kernel as kernel_module

REJECTED = (
    "The user doesn't want to take this action right now. STOP what you are "
    "doing and wait for the user to tell you how to proceed."
)


class FakeSignal:
    async def aclose(self) -> None:
        pass


def _text(text: str) -> AssistantMessage:
    return AssistantMessage(content=[TextBlock(text=text)], model="m")


def _result(num_turns: int = 1) -> ResultMessage:
    return ResultMessage(
        subtype="success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=False,
        num_turns=num_turns,
        session_id="s1",
        usage={"input_tokens": 1, "output_tokens": 1},
    )


class FakeCli:
    def __init__(self, script, *, echoes: bool = True) -> None:
        self.script = script
        self.echoes = echoes
        self.stdin_open = True
        self.closed = False
        self.options: Any = None
        self.prompt = ""

    def __call__(self, *, prompt: Any, options: Any):
        return self._run(prompt, options)

    async def _run(self, prompt: Any, options: Any):
        self.options = options
        held = not isinstance(prompt, str)
        if held:
            message = await anext(prompt)
            self.prompt = message["message"]["content"]
            prompt_uuid = message.get("uuid")
        else:
            self.prompt, prompt_uuid = prompt, None
        try:
            async for msg in self.script(self):
                if msg == "PROMPT":
                    if self.echoes and "replay-user-messages" in options.extra_args:
                        yield UserMessage(content=self.prompt, uuid=prompt_uuid)
                    continue
                if isinstance(msg, ResultMessage) and not held:
                    self.stdin_open = False
                yield msg
        finally:
            self.closed = True

    def tool_call(self) -> list[Any]:
        ok = self.stdin_open
        return [
            AssistantMessage(
                content=[ToolUseBlock(id="t1", name="Bash", input={"command": "ls"})],
                model="m",
            ),
            UserMessage(
                content=[
                    ToolResultBlock(
                        tool_use_id="t1",
                        content="fine" if ok else REJECTED,
                        is_error=not ok,
                    )
                ]
            ),
        ]


@pytest.fixture
def daemon(cfg, monkeypatch):
    monkeypatch.setattr(daemon_module, "SignalClient", lambda **kw: FakeSignal())
    return daemon_module.SpeakingDaemon(cfg)


def _events(daemon, monkeypatch) -> list[tuple[str, dict]]:
    seen: list[tuple[str, dict]] = []
    emit = daemon.events.emit

    def spy(event: str, **fields: Any) -> None:
        seen.append((event, fields))
        emit(event, **fields)

    monkeypatch.setattr(daemon.events, "emit", spy)
    return seen


def _turn(daemon, limit: float = 5.0) -> str:
    async def go() -> str:
        return await asyncio.wait_for(
            daemon._run_turn("hi", turn_id="t", outbound_recipient=None), limit
        )

    return asyncio.run(go())


# ------------------------------------------------------------------ turn end


def test_turn_ends_at_its_result_while_a_command_still_runs(daemon, monkeypatch):
    async def script(cli):
        yield "PROMPT"
        yield _text("the answer")
        yield _result()
        await asyncio.sleep(3600)  # the CLI waiting for its command

    cli = FakeCli(script)
    monkeypatch.setattr(kernel_module, "query", cli)
    assert _turn(daemon) == "the answer"
    assert cli.closed


def test_leftover_notification_does_not_reject_the_next_turns_tools(
    daemon, monkeypatch
):
    """The 22:41 turn: a resumed session first reports the command that
    was cut off, with an empty result, and only then runs the prompt."""

    async def script(cli):
        yield _result(num_turns=0)
        yield "PROMPT"
        for msg in cli.tool_call():
            yield msg
        yield _text("the answer")
        yield _result()

    seen = _events(daemon, monkeypatch)
    monkeypatch.setattr(kernel_module, "query", FakeCli(script))
    assert _turn(daemon) == "the answer"
    results = [f for e, f in seen if e == "tool_result"]
    assert [r["is_error"] for r in results] == [False]
    assert [e for e, _ in seen].count("result") == 1


def test_text_about_a_leftover_task_is_not_the_reply(daemon, monkeypatch):
    async def script(cli):
        yield _text("that old command stopped")
        yield _result()
        yield "PROMPT"
        yield _text("the answer")
        yield _result()

    monkeypatch.setattr(kernel_module, "query", FakeCli(script))
    assert _turn(daemon) == "the answer"


def test_cli_without_prompt_echo_still_ends_the_turn(daemon, monkeypatch):
    async def script(cli):
        yield "PROMPT"
        yield _text("the answer")
        yield _result()
        await asyncio.sleep(3600)

    monkeypatch.setattr(kernel_module, "UNMATCHED_RESULT_GRACE_S", 0.05, raising=False)
    monkeypatch.setattr(kernel_module, "query", FakeCli(script, echoes=False))
    assert _turn(daemon) == "the answer"


def test_stuck_turn_still_hits_the_time_limit(daemon, monkeypatch):
    async def script(cli):
        yield "PROMPT"
        await asyncio.sleep(3600)

    daemon.cfg.speaking["turn_max_seconds"] = 1
    cli = FakeCli(script)
    monkeypatch.setattr(kernel_module, "query", cli)
    _turn(daemon)
    assert daemon.turn_runner.last_interrupted == "timeout"
    assert cli.closed


def test_workers_still_continue_after_their_own_command(monkeypatch):
    """Agent workers keep the old behaviour: read until the CLI exits."""

    async def script(cli):
        yield _text("waiting")
        yield _result()
        yield _text("command finished")
        yield _result()

    class Events:
        def emit(self, *a: Any, **k: Any) -> None:
            pass

    monkeypatch.setattr(kernel_module, "query", FakeCli(script))
    result = asyncio.run(
        kernel_module.AnthropicKernel(Events()).run(
            "go", KernelSpec(model="m"), [NullHandler()]
        )
    )
    assert "command finished" in result.text


def test_prompt_says_automatic_rejections_are_not_a_person(daemon):
    daemon.turn_runner._system_prompt = "PERSONA"
    prompt = daemon.turn_runner._build_spec().append_system_prompt
    assert prompt.startswith("PERSONA")
    assert "not a decision by a person" in " ".join(prompt.split())


# ------------------------------------------------------- background commands


def _hook(daemon, **tool_input: Any):
    return daemon._pretooluse_hook(
        {"tool_name": "Bash", "tool_input": tool_input, "cwd": "/"}, "t1", None
    )


def test_background_bash_runs_in_the_daemon_and_reports_back(
    daemon, monkeypatch, tmp_path
):
    turns: list[str] = []

    async def run_turn(prompt: str, **kw: Any) -> str:
        turns.append(prompt)
        return ""

    async def go() -> None:
        started = time.monotonic()
        out = await _hook(
            daemon,
            command="sleep 0.3; echo all done; exit 3",
            run_in_background=True,
            description="watch",
        )
        assert time.monotonic() - started < 0.25
        decision = out["hookSpecificOutput"]
        assert decision["permissionDecision"] == "deny"
        assert "WAS started" in decision["permissionDecisionReason"]
        assert "nobody declined it" in decision["permissionDecisionReason"]
        assert [w["description"] for w in daemon._list_workers()] == ["watch"]

        event = await asyncio.wait_for(daemon._queue.get(), 5)
        assert isinstance(event, BackgroundTaskCompleteEvent)
        assert event.is_error and "Exit code 3" in event.result_text
        assert "all done" in event.result_text
        assert daemon._list_workers() == []

        monkeypatch.setattr(daemon, "_run_turn", run_turn)
        await daemon._background_task_source.handle(daemon, event)

    asyncio.run(go())
    assert len(turns) == 1
    assert "all done" in turns[0] and "Background command" in turns[0]
    assert "REPORT CHECK FAILED" not in turns[0]


def test_successful_command_owes_no_worker_report(daemon, monkeypatch):
    turns: list[str] = []
    seen = _events(daemon, monkeypatch)

    async def run_turn(prompt: str, **kw: Any) -> str:
        turns.append(prompt)
        return ""

    async def go() -> None:
        await _hook(daemon, command="echo fixed", run_in_background=True)
        event = await asyncio.wait_for(daemon._queue.get(), 5)
        assert not event.is_error
        monkeypatch.setattr(daemon, "_run_turn", run_turn)
        await daemon._background_task_source.handle(daemon, event)

    asyncio.run(go())
    assert "REPORT CHECK FAILED" not in turns[0]
    assert "background_task_pending_verify" not in [e for e, _ in seen]


def test_foreground_bash_is_left_alone(daemon):
    assert asyncio.run(_hook(daemon, command="ls")) == {}
    assert asyncio.run(_hook(daemon, command="ls", run_in_background=False)) == {}


def _gone(pid: int) -> bool:
    try:
        state = pathlib.Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1]
    except OSError:
        return True
    return state.split()[0] == "Z"


@pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="needs /proc")
def test_time_limit_stops_the_whole_command(tmp_path):
    async def go() -> tuple[bool, str, int]:
        cmd = await bg_command.BackgroundCommand.start(
            "sleep 60 & echo $!; wait",
            log_path=tmp_path / "x.log",
            cwd=None,
            timeout=0.5,
        )
        is_error, summary = await cmd.wait()
        return is_error, summary, int(cmd.output_tail())

    is_error, summary, child = asyncio.run(go())
    assert is_error and "time limit" in summary
    deadline = time.monotonic() + 3
    while not _gone(child) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _gone(child)


def test_timeout_matches_the_bash_tool():
    assert bg_command.timeout_seconds(None) == 1800
    assert bg_command.timeout_seconds(60_000) == 60
    assert bg_command.timeout_seconds(99_999_999) == 7200
