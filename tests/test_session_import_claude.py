"""Moving a conversation to Claude Code, and back and forth
(:mod:`kernels.session_import`). Every conversation here is invented.

Claude Code's session format is undocumented. The tests that need the real CLI
hold what we rely on: it resumes a file we wrote and asks the model (a fake
endpoint) with the whole conversation in order. If one fails after an update of
claude-agent-sdk, look at ``claude_code_writer.py`` first.
"""

from __future__ import annotations

import json
import pathlib
import re
import stat
from typing import Any

import pytest

from core.events import CapturingEmitter
from core.kernel import KernelSpec
from core.sdk_compat import looks_like_missing_session
from kernels import session_import as si
from kernels.anthropic.kernel import AnthropicKernel
from kernels.pi.kernel import PiKernel
from tests import fake_anthropic, pi_fake_openai
from tests.fake_anthropic import FakeAnthropic
from tests.session_import_fixtures import (  # noqa: F401
    PNG,
    ClaudeSession,
    assert_valid_pi,
    call,
    codex_message,
    codex_rollout,
    garden,
    home_fixture,
    pi_rows,
    said,
    text,
)

needs_claude = pytest.mark.skipif(fake_anthropic.bundled_claude() is None, reason="no bundled Claude Code")
needs_pi = pytest.mark.skipif(pi_fake_openai.real_pi() is None, reason="pi 1.x not installed")

GARDEN = [
    "user: How are the tomatoes?",
    'assistant: Let me look. | Read({"file_path": "/plants/tomato.txt"})',
    "tool: ripe on Friday",
    "assistant: They are ripe on Friday.",
    "user: And these two? | <image>",
    'assistant: Bash({"command": "weigh beans", "timeout": 5000}) | mcp__alice__water_plants({"bed": 2})',
    "tool: 3 kilos",
    "tool: watered",
    "assistant: Three kilos of beans, and bed two is watered.",
]


class PiSession:
    """Writes entries the way pi does."""

    def __init__(self, cwd: str, sid: str = "0199-pi-1") -> None:
        self.sid = sid
        self.rows: list[dict] = [
            {"type": "session", "version": 3, "id": sid, "timestamp": "2026-12-01T10:00:00.000Z", "cwd": cwd}
        ]

    def add(self, kind: str, **fields: Any) -> str:
        n = len(self.rows)
        parent = self.rows[-1]["id"] if n > 1 else None
        self.rows.append(
            {"type": kind, "id": f"{n:08x}", "parentId": parent, "timestamp": f"2026-12-01T10:{n:02d}:00.000Z", **fields}
        )
        return self.rows[-1]["id"]

    def say(self, role: str, *content: dict, **fields: Any) -> str:
        return self.add("message", message={"role": role, "content": list(content), "timestamp": 1, **fields})

    def save(self, home: pathlib.Path) -> pathlib.Path:
        path = home / "sessions" / f"2026-12-01T10-00-00-000Z_{self.sid}.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in self.rows))
        return path


def pi_call(cid: str, name: str, **args: Any) -> dict:
    return {"type": "toolCall", "id": cid, "name": name, "arguments": args}


def pi_garden(home: pathlib.Path) -> PiSession:
    """The conversation of ``garden``, held under pi."""
    s = PiSession(str(home / "work"))
    s.add("model_change", provider="local", modelId="m")
    s.say("system", text("You are a gardener."))
    s.say("user", text("How are the tomatoes?"))
    s.say("assistant", {"type": "thinking", "thinking": "secret plan"}, text("Let me look."),
          pi_call("call_1|fc_long", "read", path="/plants/tomato.txt"), stopReason="toolUse", model="m")
    s.say("toolResult", text("ripe on Friday"), toolCallId="call_1|fc_long", toolName="read", isError=False)
    s.say("assistant", text("half a"), stopReason="aborted")
    s.say("assistant", text("They are ripe on Friday."), stopReason="stop", model="m")
    s.say("user", text("And these two?"), {"type": "image", "data": PNG, "mimeType": "image/png"})
    s.say("assistant", pi_call("a", "bash", command="weigh beans", timeout=5),
          pi_call("b", "mcp__alice__water_plants", bed=2), stopReason="toolUse", model="m")
    s.say("toolResult", text("3 kilos"), toolCallId="a", toolName="bash", isError=False)
    s.say("toolResult", text("watered"), toolCallId="b", toolName="mcp__alice__water_plants", isError=False)
    s.say("assistant", text("Three kilos of beans, and bed two is watered."), stopReason="stop", model="m")
    return s


def move(home: pathlib.Path, sid: str, to: str, **kw: Any) -> Any:
    return si.import_session(sid, to=to, cwd=home / "work", **kw)


def read(home: pathlib.Path, harness: str, sid: str) -> Any:
    source = si.READERS[harness].find(sid, str(home / "work"))
    return si.READERS[harness].read(source)


def claude_rows(home: pathlib.Path, sid: str) -> list[dict]:
    [path] = (home / "claude" / "projects").glob(f"*/{sid}.jsonl")
    return [json.loads(line) for line in path.read_text().splitlines()]


def assert_valid_claude(rows: list[dict], sid: str) -> None:
    """What the API demands of the messages, and Claude Code of the entries."""
    assert {r["sessionId"] for r in rows} == {sid}
    uuids = [r["uuid"] for r in rows if "uuid" in r]
    assert len(set(uuids)) == len(uuids)
    assert "secret plan" not in json.dumps(rows)
    used = [b["id"] for r in rows for b in _content(r) if b["type"] == "tool_use"]
    assert len(set(used)) == len(used)
    assert all(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", i) for i in used)
    assert sorted(used) == sorted(b["tool_use_id"] for r in rows for b in _content(r) if b["type"] == "tool_result")


def _content(row: dict) -> list[dict]:
    content = (row.get("message") or {}).get("content")
    return content if isinstance(content, list) else []


# -- reading pi --------------------------------------------------------------


def test_pi_reads_the_conversation_in_shared_terms(home) -> None:
    s = pi_garden(home)
    s.save(home)
    conv = read(home, "pi", s.sid)
    assert said(conv.messages) == GARDEN
    assert conv.left_out == {"thinking_blocks": 1, "error_notices": 1}


def test_pi_follows_branch_compaction_and_edits(home) -> None:
    s = PiSession(str(home / "work"))
    s.say("user", text("ancient"))
    kept = s.say("user", text("kept"))
    s.add("compaction", summary="the gist", firstKeptEntryId=kept, tokensBefore=9)
    fork = s.say("user", text("after"))
    s.say("user", text("abandoned"))
    s.say("user", text("asked again"))
    s.rows[-1]["parentId"] = fork
    s.add("custom_message", customType="x", content="from an extension", display=False)
    edited = s.say("user", text("before the edit"))
    s.add("context_edit", targetId=edited, replacement={"content": "after the edit"})
    gone = s.say("user", text("taken out"))
    s.add("context_edit", targetId=gone, replacement=None)
    s.say("bashExecution", command="ls", output="beans", exitCode=0)
    s.save(home)
    conv = read(home, "pi", s.sid)
    assert conv.summary == "the gist"
    assert said(conv.messages) == [
        "user: kept",
        "user: after",
        "user: asked again",
        "user: from an extension",
        "user: after the edit",
        "user: Ran `ls`\nbeans",
    ]


# -- the Claude Code session -------------------------------------------------


def test_pi_session_becomes_a_new_claude_session(home) -> None:
    s = pi_garden(home)
    source = s.save(home)
    before = source.read_bytes()
    result = move(home, s.sid, "claude-code")
    assert (result.status, result.source_harness, result.messages) == ("copied", "pi", 9)
    assert source.read_bytes() == before
    rows = claude_rows(home, result.session_id)
    assert_valid_claude(rows, result.session_id)
    assert said(read(home, "claude-code", result.session_id).messages) == GARDEN
    [path] = (home / "claude" / "projects").glob("*/*.jsonl")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    # Parallel results in one message, right after their calls.
    kinds = [(r["type"], [b["type"] for b in _content(r)]) for r in rows]
    assert ("user", ["tool_result", "tool_result"]) in kinds


def test_summary_and_small_window_on_the_way_to_claude(home) -> None:
    s = PiSession(str(home / "work"))
    s.add("compaction", summary="the gist", firstKeptEntryId="none", tokensBefore=9)
    for n in range(50):
        s.say("user", text(f"question {n}"))
        s.say("assistant", text(f"answer {n} " + "x" * 20_000), stopReason="stop")
    s.save(home)
    result = move(home, s.sid, "claude-code")
    conv = read(home, "claude-code", result.session_id)
    assert conv.summary.startswith("the gist\n\n[This conversation was carried over from pi. ")
    assert said(conv.messages)[-1].startswith("assistant: answer 49 ")
    assert result.messages == len(conv.messages) == 100 - result.left_out["older_messages"]


def test_codex_session_goes_to_claude_too(home) -> None:
    codex_rollout(home / "codex", str(home / "work"), [codex_message("user", "hi"), codex_message("assistant", "hello")])
    result = move(home, "codex-1", "claude-code")
    assert said(read(home, "claude-code", result.session_id).messages) == ["user: hi", "assistant: hello"]


# -- there and back ----------------------------------------------------------


def _go_on_in_claude(home: pathlib.Path, sid: str, question: str, answer: str, day: int) -> None:
    [path] = (home / "claude" / "projects").glob(f"*/{sid}.jsonl")
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    talk = [r for r in rows if r["type"] in ("user", "assistant")]
    parent = max(talk, key=lambda r: r["timestamp"])["uuid"]
    common = {"sessionId": sid, "cwd": str(home / "work")}
    q = {"type": "user", "uuid": f"q{day}", "parentUuid": parent, "timestamp": f"2026-12-{day:02d}T00:00:00.000Z",
         "message": {"role": "user", "content": question}, **common}
    a = {"type": "assistant", "uuid": f"a{day}", "parentUuid": f"q{day}", "timestamp": f"2026-12-{day:02d}T00:00:01.000Z",
         "message": {"id": f"msg{day}", "role": "assistant", "model": "claude-x", "content": [
             {"type": "thinking", "thinking": "native thought", "signature": "c2ln"}, text(answer)]}, **common}
    with path.open("a") as fh:
        fh.write(json.dumps(q) + "\n" + json.dumps(a) + "\n")


def _go_on_in_pi(home: pathlib.Path, sid: str, question: str, answer: str, day: int) -> None:
    [path] = (home / "sessions").glob(f"*_{sid}.jsonl")
    last = json.loads(path.read_text().splitlines()[-1])["id"]
    rows = []
    # pi notes the thinking level when it opens a session.
    for n, (kind, body) in enumerate([
        ("thinking_level_change", {"thinkingLevel": "off"}),
        ("message", {"message": {"role": "user", "content": [text(question)], "timestamp": 1}}),
        ("message", {"message": {"role": "assistant", "content": [text(answer)], "stopReason": "stop", "timestamp": 1}}),
    ]):
        rows.append({"type": kind, "id": f"d{day:02d}{n:05x}", "parentId": last, "timestamp": f"2026-12-{day:02d}T00:00:0{n}.000Z", **body})
        last = rows[-1]["id"]
    with path.open("a") as fh:
        fh.write("".join(json.dumps(r) + "\n" for r in rows))


def test_back_and_forth_loses_doubles_and_reorders_nothing(home) -> None:
    garden(str(home / "work")).save(home / "claude")
    expected = list(GARDEN)
    sid, seen = "claude-1", ["claude-1"]
    for day in range(2, 10):
        to = "pi" if day % 2 == 0 else "claude-code"
        result = move(home, sid, to)
        assert (result.status, result.diverged) == ("copied", [])
        assert result.messages == (9 if day == 2 else 2)  # only what is new
        sid = result.session_id
        assert sid not in seen
        seen.append(sid)
        assert said(read(home, to, sid).messages) == expected
        go_on = _go_on_in_pi if to == "pi" else _go_on_in_claude
        go_on(home, sid, f"question {day}", f"answer {day}", day)
        expected += [f"user: question {day}", f"assistant: answer {day}"]
        # Whichever id is asked for, the conversation goes on from here.
        for old in seen:
            assert move(home, old, to).session_id == sid
    assert_valid_pi(pi_rows(home, seen[-2]))
    # What Claude thought itself went along on its own side, and nowhere else.
    assert "native thought" in json.dumps(claude_rows(home, seen[-1]))
    assert "native thought" not in json.dumps(pi_rows(home, seen[-2]))


def test_going_back_without_a_word_said_returns_to_the_same_session(home) -> None:
    garden(str(home / "work")).save(home / "claude")
    pi_id = move(home, "claude-1", "pi").session_id
    [path] = (home / "sessions").glob(f"*_{pi_id}.jsonl")
    last = json.loads(path.read_text().splitlines()[-1])["id"]
    with path.open("a") as fh:  # opened, nothing said
        fh.write(json.dumps({"type": "thinking_level_change", "id": "aaaaaaaa", "parentId": last}) + "\n")
    result = move(home, pi_id, "claude-code")
    assert (result.status, result.session_id) == ("current", "claude-1")


def test_going_back_after_a_compaction_there(home) -> None:
    garden(str(home / "work")).save(home / "claude")
    pi_id = move(home, "claude-1", "pi").session_id
    [path] = (home / "sessions").glob(f"*_{pi_id}.jsonl")
    last = json.loads(path.read_text().splitlines()[-1])["id"]
    with path.open("a") as fh:
        fh.write(json.dumps({"type": "compaction", "id": "cccccccc", "parentId": last, "summary": "the gist",
                             "firstKeptEntryId": "cccccccc", "timestamp": "2026-12-02T00:00:00.000Z"}) + "\n")
    _go_on_in_pi(home, pi_id, "new question", "new answer", 3)
    result = move(home, pi_id, "claude-code")
    conv = read(home, "claude-code", result.session_id)
    assert (result.continues, conv.summary) == ("", "the gist")
    assert said(conv.messages) == ["user: new question", "assistant: new answer"]


def test_both_went_on_takes_the_newest_and_keeps_the_other(home) -> None:
    source = garden(str(home / "work")).save(home / "claude")
    pi_id = move(home, "claude-1", "pi").session_id
    _go_on_in_claude(home, "claude-1", "claude question", "claude answer", 2)
    _go_on_in_pi(home, pi_id, "pi question", "pi answer", 3)
    before = source.read_bytes()
    events = CapturingEmitter()
    new = si.resume_in("claude-code", "claude-1", cwd=home / "work", model="", emit=events.emit)
    [diverged, imported] = events.events
    assert (diverged["event"], diverged["kept"]) == ("session_diverged", ["claude-code:claude-1"])
    assert (imported["event"], imported["continues"]) == ("session_imported", "claude-1")
    assert said(read(home, "claude-code", new).messages) == [*GARDEN, "user: pi question", "assistant: pi answer"]
    assert source.read_bytes() == before
    assert si.resume_in("claude-code", new, cwd=home / "work", model="", emit=events.emit) == new
    assert len(events.events) == 2


def test_moves_stay_within_the_working_directory(home) -> None:
    s = pi_garden(home)
    s.save(home)
    new = move(home, s.sid, "claude-code").session_id
    (home / "other").mkdir()
    for sid in (s.sid, new):
        for to in ("pi", "claude-code"):
            assert si.resume_in(to, sid, cwd=home / "other", model="", emit=lambda *a, **k: None) is None
            assert not si.can_resume(to, sid, home / "other")


# -- the real Claude Code ----------------------------------------------------


def _asked(request: dict) -> list[str]:
    """The conversation as the API got it, without Claude Code's reminders."""
    out = []
    for m in request["messages"]:
        content = m["content"] if isinstance(m["content"], list) else [text(m["content"])]
        parts = []
        for b in content:
            if b["type"] == "text" and not b["text"].startswith("<system-reminder>"):
                parts.append(b["text"])
            elif b["type"] == "tool_use":
                parts.append(f"{b['name']}#{b['id']}")
            elif b["type"] == "tool_result":
                inner = b["content"] if isinstance(b["content"], str) else "".join(c["text"] for c in b["content"])
                parts.append(f"{inner}#{b['tool_use_id']}")
            elif b["type"] != "text":
                parts.append(f"<{b['type']}>")
        if parts:
            out.append(f"{m['role']}: " + " | ".join(parts))
    return out


def _spec(home: pathlib.Path, resume: str) -> KernelSpec:
    return KernelSpec(model="claude-sonnet-4-5", allowed_tools=["Read"], cwd=home / "work", resume=resume, max_seconds=90)


@pytest.mark.asyncio
@needs_claude
async def test_claude_code_goes_on_with_a_pi_session(home, monkeypatch) -> None:
    s = pi_garden(home)
    s.save(home)
    with FakeAnthropic(["Two beds.", "Still two."]) as api:
        fake_anthropic.install(monkeypatch, home, api.url)
        events = CapturingEmitter()
        first = await AnthropicKernel(events).run("How many beds?", _spec(home, s.sid))
        assert (first.text, first.is_error) == ("Two beds.", False)
        [imported] = events.of_kind("session_imported")
        assert first.session_id == imported["session_id"]
        events = CapturingEmitter()
        second = await AnthropicKernel(events).run("Sure?", _spec(home, first.session_id))
        assert (second.text, second.session_id) == ("Still two.", first.session_id)
        assert not events.of_kind("session_imported")
    asked = _asked(api.requests[0])
    ids = [b["id"] for m in api.requests[0]["messages"] if isinstance(m["content"], list) for b in m["content"] if b["type"] == "tool_use"]
    earlier = [
        "user: How are the tomatoes?",
        f"assistant: Let me look. | Read#{ids[0]}",
        f"user: ripe on Friday#{ids[0]}",
        "assistant: They are ripe on Friday.",
        "user: And these two? | <image>",
        f"assistant: Bash#{ids[1]} | mcp__alice__water_plants#{ids[2]}",
        f"user: 3 kilos#{ids[1]} | watered#{ids[2]}",
        "assistant: Three kilos of beans, and bed two is watered.",
    ]
    assert asked == [*earlier, "user: How many beds?"]
    assert "secret plan" not in json.dumps(api.requests[0])
    assert _asked(api.requests[1]) == [*earlier, "user: How many beds?", "assistant: Two beds.", "user: Sure?"]


@pytest.mark.asyncio
@needs_claude
async def test_claude_code_gets_summary_and_a_reply_first_conversation(home, monkeypatch) -> None:
    s = PiSession(str(home / "work"))
    s.add("compaction", summary="the gist", firstKeptEntryId="none", tokensBefore=9)
    s.say("assistant", text("noted"), stopReason="stop")
    s.save(home)
    bare = PiSession(str(home / "work"), "0199-pi-2")
    bare.say("assistant", text("good morning"), stopReason="stop")
    bare.save(home)
    with FakeAnthropic(["ok", "ok"]) as api:
        fake_anthropic.install(monkeypatch, home, api.url)
        await AnthropicKernel(CapturingEmitter()).run("go on", _spec(home, s.sid))
        await AnthropicKernel(CapturingEmitter()).run("hello", _spec(home, bare.sid))
    asked = _asked(api.requests[0])
    assert "the gist" in asked[0] and asked[1:] == ["assistant: noted", "user: go on"]
    asked = _asked(api.requests[1])
    assert asked[0].startswith("user: ") and asked[1:] == ["assistant: good morning", "user: hello"]


@pytest.mark.asyncio
@needs_claude
@needs_pi
async def test_real_claude_real_pi_and_back(home, monkeypatch) -> None:
    with FakeAnthropic(["one", "three"]) as claude, pi_fake_openai.FakeOpenAI([{"text": "two"}]) as openai:
        fake_anthropic.install(monkeypatch, home, claude.url)
        pi_fake_openai.install(monkeypatch, home, openai.url)
        spec = _spec(home, "")
        first = await AnthropicKernel(CapturingEmitter()).run("say one", spec)
        spec.model, spec.resume = "fake/m", first.session_id
        second = await PiKernel(CapturingEmitter()).run("say two", spec)
        spec.model, spec.resume = "claude-sonnet-4-5", second.session_id
        events = CapturingEmitter()
        third = await AnthropicKernel(events).run("say three", spec)
    assert (first.text, second.text, third.text) == ("one", "two", "three")
    [imported] = events.of_kind("session_imported")
    assert (imported["continues"], imported["messages"]) == (first.session_id, 2)
    assert len({first.session_id, second.session_id, third.session_id}) == 3
    assert _asked(claude.requests[1]) == [
        "user: say one", "assistant: one", "user: say two", "assistant: two", "user: say three",
    ]


@pytest.mark.asyncio
@needs_claude
@pytest.mark.parametrize("known", [False, True])
async def test_a_session_claude_code_does_not_take_is_reported_as_missing(home, monkeypatch, known) -> None:
    """The daemon starts fresh with its recap on this kind of error."""
    s = pi_garden(home)
    if known:
        s.save(home)
    with FakeAnthropic([(400, "invalid_request_error")] * 20) as api:
        fake_anthropic.install(monkeypatch, home, api.url)
        events = CapturingEmitter()
        with pytest.raises(RuntimeError) as failure:
            await AnthropicKernel(events).run("hi", _spec(home, s.sid if known else "0b1a5b0e-6a53-4b1c-9d5e-2f1f3a1c7b60"))
    assert looks_like_missing_session(failure.value)
    [rejected] = events.of_kind("resume_rejected")
    assert rejected["imported"] is known


@pytest.mark.asyncio
@needs_claude
async def test_an_outage_does_not_give_up_the_conversation(home, monkeypatch) -> None:
    s = pi_garden(home)
    s.save(home)
    with FakeAnthropic([(401, "authentication_error")] * 20) as api:
        fake_anthropic.install(monkeypatch, home, api.url)
        events = CapturingEmitter()
        with pytest.raises(Exception) as failure:
            await AnthropicKernel(events).run("hi", _spec(home, s.sid))
    assert not looks_like_missing_session(failure.value)
    assert not events.of_kind("resume_rejected")


def test_compacted_claude_session_survives_the_way_back(home) -> None:
    s = ClaudeSession(cwd=str(home / "work"))
    s.user("ancient")
    kept = [s.user("kept"), *s.reply("m1", call("t1", "Bash", command="ls"))]
    kept.append(s.result("t1", "beans"))
    s.add("system", parent=None, subtype="compact_boundary")
    boundary = s.rows[-1]
    summary = s.user("the gist", isCompactSummary=True)
    boundary["compactMetadata"] = {"preservedMessages": {"anchorUuid": summary, "uuids": kept}}
    s.save(home / "claude")
    pi_id = move(home, "claude-1", "pi").session_id
    _go_on_in_pi(home, pi_id, "q", "a", 2)
    conv = read(home, "claude-code", move(home, pi_id, "claude-code").session_id)
    assert conv.summary == "the gist"
    assert said(conv.messages) == ["user: kept", 'assistant: Bash({"command": "ls"})', "tool: beans", "user: q", "assistant: a"]
