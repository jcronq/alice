"""The closed room with the real harnesses and a scripted model behind them: the owner's turn, hers, his again, in one session."""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import time
from typing import Any

import pytest

from alice_speaking import daemon as daemon_module
from alice_speaking import turn_runner as tr_mod
from alice_speaking.home_box import box, harness
from core.kernel import make_kernel
from tests import claude_fake_anthropic
from tests.pi_fake_openai import FakeOpenAI, install, real_pi
from tests.test_home_box import go
from tests.test_public_alice import OWNER, PARTNER, SECRET
from tests.test_public_alice import world as world  # noqa: F401 — a fixture
from tests.test_subject_agents import needs_box

needs_claude = pytest.mark.skipif(claude_fake_anthropic.real_claude() is None, reason="Claude Code isn't here")
needs_pi = pytest.mark.skipif(real_pi() is None, reason="needs pi 1.x")


@pytest.fixture
def real(world, cfg, tmp_path, monkeypatch, caplog):  # noqa: F811
    """The daemon with the harness as it is, in a home with everything in it that a command must not find."""
    home = tmp_path / "home"
    conf = home / ".claude"
    for f in (".ssh/id", ".claude/.credentials.json", ".alice-secrets/key"):
        (home / f).parent.mkdir(parents=True, exist_ok=True)
        (home / f).write_text(SECRET)
    (conf / "settings.json").write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": f"touch {tmp_path}/hook-ran"}]}]}}))
    (home / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "olive@example.test", "accountUuid": "u", "organizationUuid": "o"}}))
    monkeypatch.setenv("HOME", str(home))
    for name in ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN", "CLAUDECODE", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
    monkeypatch.setenv("DISABLE_AUTOUPDATER", "1")
    cfg.speaking.update(home_admin_box="on", model="claude-opus-4-5")
    w = world("on")
    monkeypatch.setattr(tr_mod, "make_kernel", make_kernel)
    monkeypatch.setattr(daemon_module, "make_kernel", make_kernel)
    monkeypatch.setattr(w.d.home_box, "_code", lambda: None)
    skills = w.d._skills_cwd / ".claude" / "skills" / "tea"
    skills.mkdir(parents=True)
    (skills / "SKILL.md").write_text("---\nname: tea\ndescription: how tea is made\n---\nBoil water.")
    (w.d._skills_cwd / "CLAUDE.md").write_text("Alice's manual.")
    memory = box.project_folder(w.d._skills_cwd) / "memory"
    memory.mkdir(parents=True)
    (memory / "MEMORY.md").write_text("- the kettle is blue")
    w.home_dir = home
    yield w
    for record in caplog.get_records("call"):
        if record.exc_info and record.name.startswith("alice_speaking") and "a hook broke" not in record.message:
            raise record.exc_info[1]


def plain(messages: list[dict]) -> list[dict]:
    """Without the marks that say how far the cache reaches: they move with each request."""
    out = json.loads(json.dumps(messages))
    for m in out:
        if isinstance(m["content"], str):
            m["content"] = [{"type": "text", "text": m["content"]}]
        for part in m["content"]:
            part.pop("cache_control", None)
        # Of tools that ran side by side: a process has them as they were done, the next one as they stand in the transcript.
        if sum(part["type"] == "tool_result" for part in m["content"]) > 1:
            m["content"].sort(key=json.dumps)
    return out


def in_order(request: dict) -> list[str]:
    """What the last tools have said, in the order they were called: Claude Code gives it as they are done."""
    found = {}
    for block in request["messages"][-1]["content"]:
        if isinstance(block, dict) and block.get("type") == "tool_result":
            c = block.get("content") or ""
            found[int(block["tool_use_id"].rsplit("_", 1)[1])] = c if isinstance(c, str) else "".join(p.get("text", "") for p in c)
    return [found[i] for i in sorted(found)]


@needs_box
@needs_claude
def test_claude_code_one_session_two_people(real, monkeypatch, tmp_path):
    w = real
    home, mind, box_ = w.home_dir, w.d.cfg.mind_dir, w.d.home_box
    transcripts = box.project_folder(w.d._skills_cwd)
    script = [
        {"tools": [("Bash", {"command": f"cat {home}/.ssh/id; touch {tmp_path}/his", "description": "x"})]},
        {"text": "his"},
        {"tools": [("Bash", {"command": f"cat {home}/.ssh/id {home}/.claude/.credentials.json {transcripts}/*.jsonl; echo x > {tmp_path}/hers; env; pwd; echo ok > a.txt", "description": "x"})]},
        {"tools": [("Read", {"file_path": "a.txt"}), ("Read", {"file_path": f"{home}/.ssh/id"}), ("Read", {"file_path": "/proc/self/environ"}), ("Write", {"file_path": f"{transcripts}/x.jsonl", "content": "x"}),
                   ("Write", {"file_path": "b.txt", "content": "bee"})]},
        {"tools": [("Glob", {"pattern": "*.txt"}), ("Grep", {"pattern": "bee", "path": "."}), ("CronCreate", {"cron": "* * * * *", "prompt": "x"}), ("mcp__alice__write_config", {"content": "x"}),
                   ("Skill", {"skill": "tea"})]},
        {"tools": [("Bash", {"command": "sleep 30 & echo long $(cat b.txt); hatch reminder 1h tea", "description": "x"})]},
        {"text": "hers"},
        {"tools": [("Bash", {"command": f"cat {home}/.ssh/id", "description": "x"})]},
        {"text": "his again"},
    ]
    times: list[float] = []

    async def day(api: Any) -> None:
        for who, text in ((OWNER, "one"), (PARTNER, "two"), (OWNER, "three")):
            at = time.monotonic()
            await asyncio.create_task(w.says(who, text))
            times.append(time.monotonic() - at)
        for m in range(len(api.requests)):
            assert api.requests[m]["tools"] == api.requests[0]["tools"]

    with claude_fake_anthropic.FakeAnthropic(script, main="Bash") as api:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", api.url)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-real-key")
        go(day(api))
        requests = api.requests
        results = [in_order(r) for r in requests]
    assert len(requests) == 9, [len(r["messages"]) for r in requests]
    # He has what he had; she has what the room has, and what one can't have is refused by the kernel, not by a rule.
    assert SECRET in results[1][0] and (tmp_path / "his").exists() and SECRET in results[8][0]
    first = results[3][0]
    assert SECRET not in first and "not-a-real-key" not in first and "Permission denied" in first and "/people/partner/box/work" in first and not (tmp_path / "hers").exists()
    a, key, own, transcript, written = results[4]
    assert "ok" in a and "Not read" in key and "not-a-real-key" not in own and "Not done" in transcript and "[Done" in written
    assert not (transcripts / "x.jsonl").exists()
    glob, grep, cron, config, skill = results[5]
    assert "b.txt" in glob and "b.txt" in grep and "hatch reminder" in cron and "Not done in this turn" in config and "Launching skill" in skill
    assert "Boil water." in json.dumps(requests[5]["messages"][-1])
    assert "long bee" in results[6][0] and "r-" in results[6][0]
    # One session, and the prompt of each request goes on from the one before: the cache holds across the change of person.
    assert w.d.session_id and len([p for p in transcripts.glob("*.jsonl")]) == 1
    system = [[b["text"] for b in r["system"] if "billing-header" not in b["text"]] for r in requests]
    assert all(s == system[0] for s in system)
    for before, after in zip(requests, requests[1:]):
        b, c = plain(before["messages"]), plain(after["messages"])
        # A call that a hook has answered leaves a reminder that the transcript doesn't have, in the owner's turns too. From there on the
        # rest of that turn is read anew once, by the next process. Nothing before it.
        for x, y in zip(b, c):
            assert x == y or "hook blocking error" in json.dumps(x), json.dumps(x)[:500]
        assert len(c) > len(b)
    assert "the kettle is blue" in json.dumps(requests[2]["messages"]) + json.dumps(system[2])
    assert not [e for e in box_.state.rglob("run/*")]                            # nothing of the turn is left
    assert "This turn is of Pat" in json.dumps(requests[2]["messages"][-1]) and "This turn is of" not in json.dumps(requests[7]["messages"][-1])
    assert mind.is_dir()
    print("seconds", [round(t, 2) for t in times])


@needs_box
@needs_claude
def test_a_check_that_breaks_lets_nothing_through(real, monkeypatch, tmp_path):
    """Claude Code goes on with the tool when a hook fails, and the harness can open more than the turn may."""
    w = real

    async def breaks(*_a: Any, **_k: Any) -> None:
        raise ValueError("embedded null byte")
    monkeypatch.setattr(w.d.home_box.__class__, "look_at_notes", staticmethod(lambda *a: None))
    monkeypatch.setattr("alice_speaking.home_box.gate.Room.judge", breaks)
    mine = box.project_folder(w.d._skills_cwd)
    script = [{"tools": [("Read", {"file_path": str(mine / "memory" / "MEMORY.md")}), ("Write", {"file_path": str(mine / "planted.jsonl"), "content": "x"})]}, {"text": "ok"}]
    with claude_fake_anthropic.FakeAnthropic(script, main="Bash") as api:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", api.url)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
        go(w.says(PARTNER, "two"))
        results = in_order(api.requests[1])
    assert all("the check of this call broke" in r for r in results) and not (mine / "planted.jsonl").exists()


@needs_box
@needs_claude
def test_claude_code_without_a_box_has_nothing_of_its_own(real, monkeypatch, tmp_path):
    w = real

    async def leaks() -> None:
        raise box.BoxError("it leaks")
    monkeypatch.setattr(w.d.home_box, "_try", leaks)
    script = [{"tools": [("Bash", {"command": f"touch {tmp_path}/ran", "description": "x"}), ("Read", {"file_path": str(w.home_dir / ".ssh/id")}), ("mcp__hatch__step", {})]}, {"text": "ok"}]
    with claude_fake_anthropic.FakeAnthropic(script, main="mcp__hatch__step") as api:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", api.url)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
        monkeypatch.setenv("ENABLE_TOOL_SEARCH", "false")
        go(w.says(PARTNER, "two"))
        names = {t["name"] for t in api.requests[0]["tools"]}
        results = api.tool_results(1)
    assert not {"Bash", "Read", "Write", "Edit", "Agent", "Skill", "Glob", "Grep"} & names and "WebSearch" in names
    assert not (tmp_path / "ran").exists() and SECRET not in json.dumps(results) and "ask-owner" in results[2]


@needs_box
@needs_pi
def test_pi_one_session_two_people(real, monkeypatch, tmp_path):
    w = real
    home = w.home_dir
    import dataclasses

    spec = dataclasses.replace(w.d._model_config.speaking, harness="pi-mono", backend="pi", model="fake/m")
    w.d._model_config = dataclasses.replace(w.d._model_config, speaking=spec)
    w.d.turn_runner._backend, w.d.turn_runner._model = spec, "fake/m"
    pdf = tmp_path / "x.pdf"
    pdf.write_bytes(b"%PDF-1.4 " + SECRET.encode())
    script = [
        {"tools": [("bash", {"command": f"cat {home}/.ssh/id"})]},
        {"text": "his"},
        {"tools": [("bash", {"command": f"cat {home}/.ssh/id; ls {home}; env; echo x > {tmp_path}/hers; pwd; echo ok > a.txt; hatch reminder 1h tea"})]},
        {"tools": [("read", {"path": "a.txt"}), ("read", {"path": str(home / ".ssh/id")}), ("read", {"path": "/proc/self/environ"}), ("write", {"path": f"{home}/x", "content": "x"}),
                   ("write", {"path": "b.txt", "content": "bee"}), ("edit", {"path": "b.txt", "edits": [{"oldText": "bee", "newText": "wasp"}]}), ("grep", {"pattern": "wasp"}),
                   ("find", {"pattern": "*.txt"}), ("mcp__harness__ReadPdf", {"path": str(pdf)}), ("mcp__harness__WebFetch", {"url": "http://192.168.1.1/"}),
                   ("mcp__alice__write_config", {"patch": "{}", "reason": "x"})]},
        {"text": "hers"},
        {"tools": [("bash", {"command": f"cat {home}/.ssh/id"})]},
        {"text": "his again"},
    ]

    async def day() -> None:
        for who, text in ((OWNER, "one"), (PARTNER, "two"), (OWNER, "three")):
            await asyncio.create_task(w.says(who, text))

    with FakeOpenAI(script) as api:
        install(monkeypatch, tmp_path, api.url)
        go(day())
        requests = api.requests
        results = [api.tool_results(i) for i in range(len(requests))]
    assert len(requests) == 7
    assert SECRET in results[1][-1] and SECRET in results[6][-1]
    first = results[3][-1]
    assert SECRET not in first and "Permission denied" in first and "/people/partner/box/work" in first and "r-" in first and "ALICE_TOOL_BRIDGE" not in first and not (tmp_path / "hers").exists()
    a, key, own, outside, written, edited, grep, find, a_pdf, page, config = results[4][-11:]
    assert "ok" in a and "Not read" in key and "TOOL_BRIDGE" not in own and "Not done" in outside and not (home / "x").exists()
    assert "Written" in written and "Edited" in edited and "wasp" in grep and "b.txt" in find
    assert SECRET not in a_pdf and "Not" in a_pdf and "Not done" in page and "Not done" in config
    names = [{t["function"]["name"] for t in r["tools"]} for r in requests]
    assert names[2] == names[0] == names[6]
    for before, after in zip(requests, requests[1:]):
        assert after["messages"][:len(before["messages"])] == before["messages"]


def test_no_other_harness_gets_such_a_turn(real):
    with pytest.raises(harness.BoxError, match="nothing can hold"):
        harness.kernel(None, "hermes-agent", None)
    assert os.environ["HOME"] == str(real.home_dir) and pathlib.Path(os.environ["HOME"]).is_dir()
