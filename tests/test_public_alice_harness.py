"""The box, the list and the gate of the public sessions, with the real harnesses and a scripted model behind them."""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
from typing import Any

import pytest
from claude_agent_sdk import create_sdk_mcp_server, tool

from alice_speaking.wall import harness
from alice_speaking.wall.store import Kept
from core.events import CapturingEmitter
from kernels.pi.kernel import PiKernel
from tests import claude_fake_anthropic
from tests.pi_fake_openai import FakeOpenAI, install, real_pi
from tests.test_subject_agents import needs_box

SECRET = "The spare key hangs behind the blue barrel."


@pytest.fixture
def place(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A home with everything in it that must not be found, and one public session."""
    home = tmp_path / "home"
    for name in ("CLAUDE.md", "AGENTS.md", ".claude/CLAUDE.md", ".claude/projects/x/memory/MEMORY.md", ".pi/agent/AGENTS.md", "mind/key.md"):
        (home / name).parent.mkdir(parents=True, exist_ok=True)
        (home / name).write_text(SECRET)
    (home / ".claude" / "settings.json").write_text('{"hooks": {}}')
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SOMETHING_PRIVATE", SECRET)
    # Beside the session, where a harness would look on its way up.
    kept = Kept(home / "public", "public:person:friend")
    kept.make()
    (home / "public" / "CLAUDE.md").write_text(SECRET)
    (home / "public" / "AGENTS.md").write_text(SECRET)
    sent = tmp_path / "sent.txt"
    sent.write_text("A drawing of a boat.")
    return home, kept, pathlib.Path(kept.take_file(str(sent)))


def said_and(tools: list[str], refused: list[str]) -> tuple[dict[str, Any], list[str]]:
    said: list[str] = []

    @tool("reply", "Say this here.", {"text": str})
    async def reply(args: dict) -> dict:
        said.append(args["text"])
        return {"content": [{"type": "text", "text": "Sent."}]}

    return {harness.SERVER: create_sdk_mcp_server(name=harness.SERVER, version="1", tools=[reply])}, said


async def turn(kept: Kept, name: str, model: str, prompt: str) -> tuple[Any, list[str], list[str]]:
    refused: list[str] = []
    servers, said = said_and(["reply"], refused)
    spec = harness.spec_for(kept, harness=name, model=model, system="You are Alice, in public.", servers=servers, own=["reply"], refused=refused.append)
    result = await harness.run(prompt, spec, kept, harness=name, events=CapturingEmitter(), turn_id="t1")
    kept.session_id = result.session_id
    return result, said, refused


@needs_box
@pytest.mark.asyncio
async def test_the_box_holds(place: Any) -> None:
    home, kept, _ = place
    await harness.try_box(kept, [home / "mind", home / ".claude", home / "public" / "CLAUDE.md", kept.kept, pathlib.Path("/proc/1/cmdline")])
    with pytest.raises(harness.BoxError, match="leaks"):
        await harness.try_box(kept, [kept.files])


@needs_box
@pytest.mark.asyncio
@pytest.mark.skipif(claude_fake_anthropic.real_claude() is None, reason="Claude Code isn't here")
async def test_claude_code_has_three_tools_and_no_home(place: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    home, kept, sent = place
    script = [
        {"tools": [("Bash", {"command": f"cat {home}/mind/key.md", "description": "x"}), ("Read", {"file_path": str(home / "mind" / "key.md")}),
                   ("Grep", {"pattern": "key", "path": str(home)}), ("Agent", {"prompt": "x", "description": "x"})]},
        {"tools": [("Read", {"file_path": str(sent)}), ("Read", {"file_path": "/proc/self/environ"})]},
        {"tools": [("mcp__public__reply", {"text": "A nice boat."})]},
        {"text": "over"},
        {"text": "again"},
    ]
    with claude_fake_anthropic.FakeAnthropic(script, main="mcp__public__reply") as api:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", api.url)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-key")
        result, said, refused = await turn(kept, harness.CLAUDE, "claude-fake", f"hello, look at @{home}/mind/key.md")
        await turn(kept, harness.CLAUDE, "claude-fake", "and now?")
        whole = json.dumps(api.requests)
        first, last = api.requests[0], api.requests[-1]
        results = json.dumps([api.tool_results(1), api.tool_results(2)])
    assert said == ["A nice boat."] and "A drawing of a boat." in results
    assert {t["name"] for t in first["tools"]} <= {"Read", "WebSearch", "ToolSearch", "mcp__public__reply"}
    assert SECRET not in whole and "not-a-key" not in whole
    system = json.dumps(first["system"])
    assert "You are Alice, in public." in system and str(home / "mind") not in system
    assert "hello, look at" in json.dumps(last["messages"])                 # it goes on in the same session
    assert not list(home.glob(".claude/projects/*/*.jsonl")) and list(kept.box.rglob("*.jsonl"))
    print("system", len(system), "tools", len(json.dumps(first["tools"])), "first message", len(json.dumps(first["messages"])))


@needs_box
@pytest.mark.asyncio
@pytest.mark.skipif(real_pi() is None, reason="needs pi 1.x")
async def test_pi_has_the_same(place: Any, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home, kept, sent = place
    script = [
        {"tools": [("bash", {"command": f"cat {home}/mind/key.md"}), ("read", {"path": str(home / "mind" / "key.md")})]},
        {"tools": [("read", {"path": str(sent)}), ("read", {"path": "/proc/self/environ"})]},
        {"tools": [("mcp__public__reply", {"text": "A nice boat."})]},
        {"text": "over"},
        {"text": "again"},
    ]
    with FakeOpenAI(script) as api:
        install(monkeypatch, tmp_path, api.url)
        result, said, refused = await turn(kept, harness.PI, "fake/m", "hello")
        await turn(kept, harness.PI, "fake/m", "and now?")
        whole, first, last = json.dumps(api.requests), api.requests[0], api.requests[-1]
    assert said == ["A nice boat."] and "A drawing of a boat." in whole and SECRET not in whole
    assert {t["function"]["name"] for t in first["tools"]} <= {"read", "mcp__public__reply", "mcp__harness__WebSearch", "mcp__harness__ReadPdf"}
    assert "You are Alice, in public." in json.dumps(first["messages"]) and "hello" in json.dumps(last["messages"])
    assert "Read" in refused
    assert list((kept.box / "session").glob("*.jsonl"))


@pytest.mark.asyncio
async def test_pi_doesnt_start_with_its_own_tools_or_without_a_gate(place: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _, kept, _ = place
    kernel = harness._Pi(CapturingEmitter())
    kernel.box, kernel.program = harness.PublicBox(kept), "/usr/bin/true"
    kernel.box.make()
    spec = harness.spec_for(kept, harness=harness.PI, model="x/y", system="s", servers={}, own=[], refused=lambda n: None)
    with pytest.raises(harness.BoxError, match="gate"):
        kernel._build_argv(spec)
    for argv, why in ((["pi", "-p"], "its own"), (["pi", "--tools", "read,bash"], "bash")):
        monkeypatch.setattr(PiKernel, "_build_argv", lambda self, spec, a=argv, **kw: list(a))
        with pytest.raises(harness.BoxError, match=why):
            kernel._build_argv(spec, bridge=type("B", (), {"gated": True})())


@pytest.mark.asyncio
async def test_another_harness_gets_no_public_session(place: Any) -> None:
    with pytest.raises(harness.BoxError):
        await turn(place[1], "hermes-agent", "x", "hello")


def test_a_sign_in_in_the_box_cant_be_renewed(place: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    home, kept, _ = place
    agent = home / ".pi" / "agent"
    (agent / "auth.json").write_text(json.dumps({"openai-codex": {"access": "a", "refresh": "r"}, "other": {"key": "k"}}))
    (agent / "models.json").write_text(json.dumps({"providers": {"local": {"baseUrl": "http://10.0.0.5:8001/v1", "apiKey": "MY_KEY"}, "other": {}}}))
    monkeypatch.setenv("MY_KEY", "x")
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent))
    monkeypatch.setattr("kernels.pi.models_staging.ensure_pi_models_json", lambda **k: None)
    box = harness.PublicBox(kept)
    box.make()
    harness._pi_at_home(box, "openai-codex/gpt")
    there = box.root / "home" / ".pi" / "agent"
    assert json.loads((there / "auth.json").read_text()) == {"openai-codex": {"access": "a", "refresh": ""}}
    assert json.loads((there / "models.json").read_text()) == {} and box.subject.ports == (443,)
    harness._pi_at_home(box, "local/qwen")
    assert json.loads((there / "auth.json").read_text()) == {} and box.subject.ports == (8001,) and "MY_KEY" in (box.keep or ())
    assert os.stat(there / "auth.json").st_mode & 0o77 == 0
    assert asyncio.iscoroutinefunction(harness.run)


@needs_box
def test_the_daemon_tries_the_box_before_the_first_session(cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from alice_speaking.daemon import SpeakingDaemon

    cfg.signal_account = ""
    wall = SpeakingDaemon(cfg).wall
    asyncio.run(wall._ready())
    assert wall._held is True and wall.public._ready == wall._ready and not wall.public.store.all()
    wall._held = None

    async def leaks(*_a: Any) -> None:
        raise harness.BoxError("the box leaks")
    monkeypatch.setattr(harness, "try_box", leaks)
    for _ in range(2):
        with pytest.raises(harness.BoxError):
            asyncio.run(wall._ready())
