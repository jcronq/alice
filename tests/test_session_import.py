"""Importing other harnesses' sessions into pi (:mod:`kernels.session_import`).

Every conversation here is invented. The tests at the end drive the real pi
against a fake model endpoint; they skip where pi 1.x is not installed.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import stat
import subprocess
from typing import Any

import pytest

from core.events import CapturingEmitter
from core.kernel import KernelSpec
from kernels import session_import as si
from kernels.pi.kernel import PiKernel
from kernels.session_import.conversation import Image, Message, Text, ToolCall
from tests import pi_fake_openai
from tests.session_import_fixtures import (
    PNG,
    ClaudeSession,
    call,
    codex_message,
    codex_rollout,
    garden,
    hermes_db,
    hermes_message,
    hermes_session,
    text,
    thinking,
)


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Empty stores for every harness, a working directory, a pi session dir."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pi-agent"))
    (tmp_path / "work").mkdir()
    (tmp_path / "sessions").mkdir()
    return tmp_path


def read(home: pathlib.Path, sid: str, cwd: Any = None) -> Any:
    reader, source = si._find(sid, str(cwd or home / "work"))
    return reader.read(source)


def do_import(home: pathlib.Path, sid: str, **kw: Any) -> Any:
    return si.import_session(sid, cwd=home / "work", session_dir=home / "sessions", **kw)


def pi_rows(home: pathlib.Path, pi_id: str) -> list[dict]:
    [path] = (home / "sessions").glob(f"*_{pi_id}.jsonl")
    return [json.loads(line) for line in path.read_text().splitlines()]


def said(messages: list[Message]) -> list[str]:
    """``role: text`` per message; calls as ``name(args)``."""
    out = []
    for m in messages:
        parts = []
        for b in m.blocks:
            if isinstance(b, Text):
                parts.append(b.text)
            elif isinstance(b, ToolCall):
                parts.append(f"{b.name}({json.dumps(b.args)})")
            else:
                parts.append("<image>")
        out.append(f"{m.role}: " + " | ".join(parts))
    return out


def pi_said(rows: list[dict]) -> list[str]:
    out = []
    for r in rows:
        if r["type"] == "compaction":
            out.append(f"summary: {r['summary']}")
        if r["type"] == "message":
            m = r["message"]
            parts = [b.get("text") or b.get("name") or f"<{b['type']}>" for b in m["content"]]
            out.append(f"{m['role']}: " + " | ".join(parts))
    return out


def assert_valid_pi(rows: list[dict]) -> None:
    """One chain, unique ids, each call followed by its own result."""
    assert rows[0]["type"] == "session" and rows[0]["version"] == 3
    ids = [r["id"] for r in rows[1:]]
    assert len(set(ids)) == len(ids)
    assert [r["parentId"] for r in rows[1:]] == [None, *ids[:-1]]
    waiting: list[tuple[str, str]] = []
    for r in rows[1:]:
        if r["type"] != "message":
            continue
        m = r["message"]
        if m["role"] == "toolResult":
            assert waiting.pop(0) == (m["toolCallId"], m["toolName"])
        else:
            assert not waiting
            if m["role"] == "assistant":
                waiting = [(b["id"], b["name"]) for b in m["content"] if b["type"] == "toolCall"]
    assert not waiting


# -- Claude Code -------------------------------------------------------------


def test_claude_reads_turns_calls_images_and_drops_thinking(home) -> None:
    garden(str(home / "work")).save(home / "claude")
    conv = read(home, "claude-1")
    assert said(conv.messages) == [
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
    assert conv.messages[4].blocks[1] == Image(PNG, "image/png")
    assert conv.messages[0].at == 1_796_119_201_000
    assert conv.left_out == {"thinking_blocks": 1}


def test_claude_follows_the_active_branch(home) -> None:
    s = ClaudeSession(cwd=str(home / "work"))
    first = s.user("start")
    s.reply("m1", text("abandoned answer"))
    s.user("abandoned question")
    s.user("asked again", parent=first)
    s.reply("side", text("a sub-agent talking"), isSidechain=True)
    s.reply("m2", text("kept answer"))
    s.save(home / "claude")
    conv = read(home, "claude-1")
    assert said(conv.messages) == ["user: start", "user: asked again", "assistant: kept answer"]
    assert conv.left_out == {"side_conversation_entries": 1}


def test_claude_starts_at_the_last_compaction(home) -> None:
    s = ClaudeSession(cwd=str(home / "work"))
    s.user("ancient")
    s.compact("first summary")
    s.user("old")
    kept = [s.user("kept word for word"), *s.reply("m1", text("kept answer"))]
    s.add("system", parent=None, subtype="compact_boundary")
    boundary = s.rows[-1]
    summary = s.user("second summary", isCompactSummary=True)
    boundary["compactMetadata"] = {"preservedMessages": {"anchorUuid": summary, "uuids": kept}}
    s.user("new question")
    path = s.save(home / "claude")
    expected = ["user: kept word for word", "assistant: kept answer", "user: new question"]
    conv = read(home, "claude-1")
    assert (conv.summary, said(conv.messages)) == ("second summary", expected)

    # Older files name only the first and last of the kept messages.
    boundary["compactMetadata"] = {
        "preservedSegment": {"anchorUuid": summary, "headUuid": kept[0], "tailUuid": kept[-1]}
    }
    assert s.save(home / "claude") == path
    assert said(read(home, "claude-1").messages) == expected


def test_claude_keeps_what_was_said_during_a_turn(home) -> None:
    s = ClaudeSession(cwd=str(home / "work"))
    s.user("dig the bed")
    s.reply("m1", call("t1", "Bash", command="dig"))
    s.note(type="queued_command", prompt="only the left half")
    s.result("t1", "done")
    s.note(type="hook_additional_context", content=["and water it"])
    s.note(type="date", newDate="2026-12-01")
    s.save(home / "claude")
    conv = read(home, "claude-1")
    pi_id = do_import(home, "claude-1").pi_session_id
    rows = pi_rows(home, pi_id)
    assert_valid_pi(rows)
    assert pi_said(rows) == [
        "user: dig the bed",
        "assistant: bash",
        "toolResult: done",
        "user: only the left half",
        "user: and water it",
    ]
    assert conv.left_out == {"harness_notes": 1}


def test_claude_skips_error_notices_and_retracted_replies(home) -> None:
    s = ClaudeSession(cwd=str(home / "work"))
    s.user("hello")
    [bad] = s.reply("m1", text("half a reply"))
    s.add("system", subtype="model_refusal_fallback", retractedMessageUuids=[bad])
    s.add("assistant", isApiErrorMessage=True, message={"id": "e", "model": "<synthetic>", "content": [text("API error")]})
    s.reply("m2", text("a whole reply"))
    s.save(home / "claude")
    conv = read(home, "claude-1")
    assert said(conv.messages) == ["user: hello", "assistant: a whole reply"]
    assert conv.left_out == {"retracted_messages": 1, "error_notices": 1}


@pytest.mark.parametrize("damage", [b'{"type":"assistant","uuid":"x","mess', b"\xff\xfe\x00garbage"])
def test_half_written_last_line_is_skipped(home, damage) -> None:
    path = garden(str(home / "work")).save(home / "claude")
    with path.open("ab") as fh:
        fh.write(damage)
    result = do_import(home, "claude-1")
    assert (result.status, result.messages) == ("new", 9)
    assert result.left_out["unreadable_lines"] == 1


def test_damaged_line_in_the_middle_costs_only_itself(home) -> None:
    s = ClaudeSession(cwd=str(home / "work"))
    s.user("one")
    s.reply("m1", text("two"))
    s.user("three")
    path = s.save(home / "claude")
    lines = path.read_text().splitlines()
    lines[2] = lines[2][:40]
    path.write_text("\n".join(lines) + "\n")
    assert said(read(home, "claude-1").messages) == ["user: one", "user: three"]


# -- Codex -------------------------------------------------------------------


def test_codex_reads_messages_calls_and_rollbacks(home) -> None:
    codex_rollout(
        home / "codex",
        str(home / "work"),
        [
            ("turn_context", {"model": "gpt-x"}),
            codex_message("developer", "be terse"),
            codex_message("user", "<environment_context>\n<cwd>/x</cwd>"),
            codex_message("user", "count the beans"),
            ("response_item", {"type": "reasoning", "summary": [], "encrypted_content": "zzz"}),
            ("response_item", {"type": "function_call", "name": "shell", "arguments": '{"command": ["count"]}', "call_id": "c1"}),
            ("response_item", {"type": "function_call_output", "call_id": "c1", "output": [
                {"type": "input_text", "text": "42"}, {"type": "input_image", "image_url": f"data:image/png;base64,{PNG}"}]}),
            codex_message("assistant", "There are 42."),
            codex_message("user", "a mistake"),
            codex_message("assistant", "answer to the mistake"),
            ("event_msg", {"type": "thread_rolled_back", "num_turns": 1}),
            codex_message("user", "thanks"),
        ],
    )
    conv = read(home, "codex-1")
    assert said(conv.messages) == [
        "user: count the beans",
        'assistant: shell({"command": ["count"]})',
        "tool: 42 | <image>",
        "assistant: There are 42.",
        "user: thanks",
    ]
    assert conv.messages[1].model == "gpt-x"
    assert conv.left_out == {"harness_notes": 2, "thinking_blocks": 1}


def test_codex_compaction(home) -> None:
    before = [codex_message("user", "old question"), codex_message("assistant", "old answer")]
    replacement = [codex_message("user", "old question")[1], codex_message("user", "Another model said:\nthe gist")[1]]
    after = codex_message("user", "new question")
    compacted = {"message": "the gist", "replacement_history": replacement}
    codex_rollout(home / "codex", str(home / "work"), [*before, ("compacted", compacted), after])
    conv = read(home, "codex-1")
    assert conv.summary == "the gist"
    assert said(conv.messages) == ["user: old question", "user: new question"]

    # OpenAI's own compaction is encrypted: the original messages stay.
    codex_rollout(home / "codex", str(home / "work"), [*before, ("compacted", {"message": ""}), after])
    conv = read(home, "codex-1")
    assert (conv.summary, len(conv.messages)) == ("", 3)
    assert conv.left_out == {"encrypted_summaries": 1}


@pytest.mark.parametrize(
    "meta", [{"history_base": {"thread_id": "x"}}, {"source": {"subagent": "review"}}]
)
def test_codex_refuses_what_it_cannot_read_whole(home, meta) -> None:
    codex_rollout(home / "codex", str(home / "work"), [codex_message("user", "hi")], **meta)
    with pytest.raises(si.SessionImportError):
        do_import(home, "codex-1")


# -- Hermes Agent ------------------------------------------------------------


def test_hermes_reads_live_rows(home) -> None:
    cwd = str(home / "work")
    db = hermes_db(home / "hermes")
    hermes_session(db, "h1", cwd)
    hermes_message(db, "h1", "system", "you are a gardener")
    hermes_message(db, "h1", "user", "taken back", active=0)
    hermes_message(db, "h1", "user", [{"type": "text", "text": "what is this?"},
                                      {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{PNG}"}}])
    calls = [{"id": "c0", "type": "function", "function": {"name": "look", "arguments": '{"close": true}'}}]
    hermes_message(db, "h1", "assistant", "", tool_calls=json.dumps(calls), reasoning="hmm")
    hermes_message(db, "h1", "tool", "a bean", tool_call_id="c0", tool_name="look")
    # Local models reuse call ids.
    hermes_message(db, "h1", "assistant", "Once more.", tool_calls=json.dumps(calls))
    hermes_message(db, "h1", "tool", "a pea", tool_call_id="c0", tool_name="look")
    conv = read(home, "h1")
    assert said(conv.messages) == [
        "user: what is this? | <image>",
        'assistant: look({"close": true})',
        "tool: a bean",
        'assistant: Once more. | look({"close": true})',
        "tool: a pea",
    ]
    assert conv.left_out == {"harness_notes": 1, "thinking_blocks": 1}
    rows = pi_rows(home, do_import(home, "h1").pi_session_id)
    assert_valid_pi(rows)
    assert [s for s in pi_said(rows) if s.startswith("toolResult")] == ["toolResult: a bean", "toolResult: a pea"]


def test_hermes_follows_a_compaction_into_the_next_session(home) -> None:
    cwd = str(home / "work")
    db = hermes_db(home / "hermes")
    hermes_session(db, "h1", cwd, end_reason="compression")
    hermes_message(db, "h1", "user", "long ago")
    hermes_session(db, "h1-agent", cwd, parent_session_id="h1", model_config='{"_delegate_from": "h1"}')
    hermes_message(db, "h1-agent", "user", "sub-agent work")
    hermes_session(db, "h2", cwd, parent_session_id="h1")
    hermes_message(db, "h2", "user", "the gist", _compressed_summary=1)
    hermes_message(db, "h2", "user", "and now?")
    conv = read(home, "h1")
    assert (conv.summary, said(conv.messages)) == ("the gist", ["user: and now?"])


# -- who may be found --------------------------------------------------------


def test_an_id_is_only_found_for_its_own_directory(home) -> None:
    other = home / "other"
    other.mkdir()
    garden(str(other)).save(home / "claude")
    codex_rollout(home / "codex", str(other), [codex_message("user", "hi")])
    db = hermes_db(home / "hermes")
    hermes_session(db, "h1", str(other))
    hermes_session(db, "chat", str(home / "work"), chat_id="12345")  # somebody's messenger chat
    hermes_session(db, "nowhere", None)
    for sid in ("claude-1", "codex-1", "h1", "chat", "nowhere", "unknown"):
        assert do_import(home, sid) is None
        assert not si.can_import(sid, home / "work")
    for sid in ("claude-1", "codex-1", "h1"):
        assert si.can_import(sid, other)
    assert list((home / "sessions").glob("*.jsonl")) == []


def test_directories_that_share_a_name_are_told_apart(home) -> None:
    # Claude Code stores /…/a/b and /…/a-b in the same folder.
    (home / "a" / "b").mkdir(parents=True)
    (home / "a-b").mkdir()
    garden(str(home / "a" / "b")).save(home / "claude")
    assert si.can_import("claude-1", home / "a" / "b")
    assert not si.can_import("claude-1", home / "a-b")


@pytest.mark.parametrize("sid", ["../claude-1", "*", "", "a/b", ".."])
def test_ids_that_are_paths_or_patterns_find_nothing(home, sid) -> None:
    garden(str(home / "work")).save(home / "claude")
    codex_rollout(home / "codex", str(home / "work"), [codex_message("user", "hi")])
    assert not si.can_import(sid, home / "work")


# -- the pi session ----------------------------------------------------------


def test_import_writes_a_private_session_and_leaves_the_source_alone(home) -> None:
    source = garden(str(home / "work")).save(home / "claude")
    before = (hashlib.sha256(source.read_bytes()).digest(), source.stat().st_mtime_ns)
    result = do_import(home, "claude-1")
    assert (hashlib.sha256(source.read_bytes()).digest(), source.stat().st_mtime_ns) == before
    assert (result.harness, result.status, result.messages) == ("claude-code", "new", 9)
    [path] = (home / "sessions").glob("*.jsonl")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    rows = pi_rows(home, result.pi_session_id)
    assert_valid_pi(rows)
    assert result.pi_session_id != "claude-1"
    assert "secret plan" not in path.read_text() and "signature" not in path.read_text()
    calls = [b for r in rows[1:] if r["message"]["role"] == "assistant" for b in r["message"]["content"] if b["type"] == "toolCall"]
    assert [(c["name"], c["arguments"]) for c in calls] == [
        ("read", {"path": "/plants/tomato.txt"}),
        ("bash", {"command": "weigh beans", "timeout": 5.0}),
        ("mcp__alice__water_plants", {"bed": 2}),
    ]


def test_a_call_that_never_got_a_result_gets_a_stand_in(home) -> None:
    s = ClaudeSession(cwd=str(home / "work"))
    s.user("go")
    s.reply("m1", call("t1", "Edit", file_path="/f", old_string="a", new_string="b"))
    s.user("still there?")
    s.save(home / "claude")
    result = do_import(home, "claude-1")
    rows = pi_rows(home, result.pi_session_id)
    assert_valid_pi(rows)
    assert result.left_out == {"calls_without_result": 1}
    assert rows[2]["message"]["content"][0]["arguments"] == {"path": "/f", "edits": [{"oldText": "a", "newText": "b"}]}
    assert rows[3]["message"]["isError"] is True


def test_importing_twice_changes_nothing(home) -> None:
    garden(str(home / "work")).save(home / "claude")
    first = do_import(home, "claude-1")
    before = pi_rows(home, first.pi_session_id)
    second = do_import(home, "claude-1")
    assert (second.pi_session_id, second.status) == (first.pi_session_id, "current")
    assert pi_rows(home, first.pi_session_id) == before


def test_source_grew_before_pi_went_on(home) -> None:
    s = garden(str(home / "work"))
    s.save(home / "claude")
    first = do_import(home, "claude-1")
    s.user("and the peas?")
    s.save(home / "claude")
    second = do_import(home, "claude-1")
    assert (second.pi_session_id, second.status, second.messages) == (first.pi_session_id, "rewritten", 10)
    rows = pi_rows(home, first.pi_session_id)
    assert_valid_pi(rows)
    assert pi_said(rows)[-1] == "user: and the peas?"


def _pi_goes_on(home: pathlib.Path, pi_id: str, words: str) -> None:
    [path] = (home / "sessions").glob(f"*_{pi_id}.jsonl")
    last = json.loads(path.read_text().splitlines()[-1])["id"]
    entry = {"type": "message", "id": "0a1b2c3d", "parentId": last, "timestamp": "2026-12-02T00:00:00.000Z",
             "message": {"role": "user", "content": [text(words)], "timestamp": 1}}
    with path.open("a") as fh:
        fh.write(json.dumps(entry) + "\n")


def test_source_grew_after_pi_went_on(home) -> None:
    s = garden(str(home / "work"))
    s.save(home / "claude")
    pi_id = do_import(home, "claude-1").pi_session_id
    _pi_goes_on(home, pi_id, "said under pi")
    s.user("said under Claude")
    s.reply("m9", text("answered there"))
    s.save(home / "claude")
    second = do_import(home, "claude-1")
    assert (second.status, second.messages) == ("continued", 2)
    rows = pi_rows(home, pi_id)
    assert_valid_pi(rows)
    assert pi_said(rows)[-4:] == [
        "assistant: Three kilos of beans, and bed two is watered.",
        "user: said under pi",
        "user: said under Claude",
        "assistant: answered there",
    ]
    assert do_import(home, "claude-1").status == "current"


def test_source_was_compacted_after_pi_went_on(home) -> None:
    s = garden(str(home / "work"))
    s.save(home / "claude")
    pi_id = do_import(home, "claude-1").pi_session_id
    _pi_goes_on(home, pi_id, "said under pi")
    s.compact("the gist")
    s.user("after the summary")
    s.save(home / "claude")
    assert do_import(home, "claude-1").status == "continued"
    rows = pi_rows(home, pi_id)
    assert_valid_pi(rows)
    tail = pi_said(rows)[-3:]
    assert tail[0] == "user: said under pi" and tail[1].endswith("the gist") and tail[2] == "user: after the summary"


def test_source_that_is_gone_resumes_the_earlier_import(home) -> None:
    path = garden(str(home / "work")).save(home / "claude")
    first = do_import(home, "claude-1")
    path.unlink()
    assert do_import(home, "claude-1").pi_session_id == first.pi_session_id
    (home / "other").mkdir()
    assert si.import_session("claude-1", cwd=home / "other", session_dir=home / "sessions") is None


# -- a smaller model ---------------------------------------------------------


def _small_model(home: pathlib.Path, window: int) -> str:
    (home / "pi-agent").mkdir(exist_ok=True)
    models = {"providers": {"small": {"models": [{"id": "org/m", "contextWindow": window}]}}}
    (home / "pi-agent" / "models.json").write_text(json.dumps(models))
    return "small/org/m"


def test_small_model_gets_the_summary_and_the_newest_whole_steps(home) -> None:
    s = ClaudeSession(cwd=str(home / "work"))
    s.compact("the gist")
    for n in range(40):
        s.user(f"question {n}")
        s.reply(f"m{n}", call(f"t{n}", "Bash", command=f"look {n}"))
        s.result(f"t{n}", f"result {n} " + "x" * 2000)
        s.reply(f"n{n}", text(f"answer {n}"))
    s.save(home / "claude")
    result = do_import(home, "claude-1", model=_small_model(home, 32_000))
    rows = pi_rows(home, result.pi_session_id)
    assert_valid_pi(rows)
    lines = pi_said(rows)
    assert lines[0].startswith("summary: the gist\n\n[This conversation was carried over from Claude Code. ")
    assert rows[1]["firstKeptEntryId"] == rows[1]["id"]
    assert lines[-1] == "assistant: answer 39"
    assert lines[1].startswith("user: question ")
    assert result.messages + result.left_out["older_messages"] == 160
    assert f"{result.left_out['older_messages']} older messages after this summary" in lines[0]
    assert 5_000 < sum(len(line) for line in lines) / 4 <= 8_000 + 200


def test_cut_inside_a_long_turn_keeps_its_request(home) -> None:
    s = ClaudeSession(cwd=str(home / "work"))
    s.user("the one request")
    for n in range(40):
        s.reply(f"m{n}", call(f"t{n}", "Bash", command=f"look {n}"))
        s.result(f"t{n}", f"result {n} " + "x" * 2000)
    s.save(home / "claude")
    result = do_import(home, "claude-1", model=_small_model(home, 32_000))
    rows = pi_rows(home, result.pi_session_id)
    assert_valid_pi(rows)
    lines = pi_said(rows)
    assert lines[1] == "user: the one request"
    assert lines[-1].startswith("toolResult: result 39 ")
    assert result.messages + result.left_out["older_messages"] == 81


def test_one_huge_result_is_shortened_not_dropped(home) -> None:
    s = ClaudeSession(cwd=str(home / "work"))
    s.user("read it")
    s.reply("m1", call("t1", "Read", file_path="/big"))
    s.result("t1", "begin " + "x" * 500_000 + " end")
    s.save(home / "claude")
    result = do_import(home, "claude-1", model=_small_model(home, 32_000))
    rows = pi_rows(home, result.pi_session_id)
    assert_valid_pi(rows)
    assert result.left_out["shortened_steps"] == 1
    body = rows[-1]["message"]["content"][0]["text"]
    assert body.startswith("begin ") and body.endswith(" end") and len(body) < 40_000


# -- by hand -----------------------------------------------------------------


def test_command_takes_a_path_and_prints_no_content(home) -> None:
    path = garden(str(home / "work")).save(home / "claude")
    root = pathlib.Path(__file__).parents[1]
    argv = [root / "bin" / "pi-import-session", "--session-dir", home / "sessions"]
    done = subprocess.run([*argv, path], capture_output=True, text=True, check=True)
    result = json.loads(done.stdout)
    assert (result["status"], result["messages"]) == ("new", 9)
    assert "tomato" not in done.stdout + done.stderr
    assert pi_rows(home, result["pi_session_id"])[0]["cwd"] == str(home / "work")
    by_id = subprocess.run([*argv, "claude-1", "--cwd", home / "work"], capture_output=True, text=True, check=True)
    assert json.loads(by_id.stdout)["status"] == "current"
    assert subprocess.run([*argv, "claude-1", "--cwd", home], capture_output=True).returncode == 1

    db = hermes_db(home / "hermes")
    hermes_session(db, "h1", str(home / "work"))
    hermes_message(db, "h1", "user", "hello")
    db_path = home / "hermes" / "state.db"
    assert subprocess.run([*argv, db_path], capture_output=True).returncode == 1
    subprocess.run([*argv, f"{db_path}#h1"], capture_output=True, check=True)


# -- failures ----------------------------------------------------------------


def test_failed_import_reports_the_error_type_only(home, monkeypatch) -> None:
    garden(str(home / "work")).save(home / "claude")

    def broken(*_a: Any) -> Any:
        raise ValueError("quotes the tomatoes")

    monkeypatch.setattr(si.claude_code.ClaudeCodeReader, "read", broken)
    events = CapturingEmitter()
    got = si.import_for_resume(
        "claude-1", cwd=home / "work", session_dir=home / "sessions", model="", emit=events.emit
    )
    assert got is None
    [event] = events.events
    assert (event["event"], event["error"], event["reason"]) == ("pi_session_import_failed", "ValueError", "")
    assert list((home / "sessions").glob("*.jsonl")) == []


# -- the real pi -------------------------------------------------------------

needs_pi = pytest.mark.skipif(pi_fake_openai.real_pi() is None, reason="pi 1.x not installed")


def _plain(message: dict) -> str:
    content = message.get("content") or ""
    if isinstance(content, list):
        content = "".join(p.get("text") or f"<{p['type']}>" for p in content)
    for c in message.get("tool_calls") or []:
        content += f"[{c['function']['name']}]"
    return f"{message['role']}: {content}"


@pytest.mark.asyncio
@needs_pi
async def test_pi_goes_on_with_a_claude_session(home, monkeypatch) -> None:
    garden(str(home / "work")).save(home / "claude")
    spec = KernelSpec(model="fake/m", allowed_tools=["Read"], cwd=home / "work", resume="claude-1", max_seconds=60)
    with pi_fake_openai.FakeOpenAI([{"text": "Two."}, {"text": "Still two."}]) as api:
        pi_fake_openai.install(monkeypatch, home, api.url)
        events = CapturingEmitter()
        first = await PiKernel(events).run("How many beds?", spec)
        assert (first.text, first.is_error) == ("Two.", False)
        [imported] = events.of_kind("pi_session_imported")
        assert first.session_id == imported["session_id"]
        assert not events.of_kind("pi_resume_file_missing")

        # The next turn resumes pi's own session: no second import.
        events = CapturingEmitter()
        spec.resume = first.session_id
        second = await PiKernel(events).run("Sure?", spec)
        assert second.session_id == first.session_id
        assert not events.of_kind("pi_session_imported")

    history = [_plain(m) for m in api.requests[0]["messages"] if m["role"] != "system"]
    earlier = [
        "user: How are the tomatoes?",
        "assistant: Let me look.[read]",
        "tool: ripe on Friday",
        "assistant: They are ripe on Friday.",
        "user: And these two?<image_url>",
        "assistant: [bash][mcp__alice__water_plants]",  # neither tool is offered in this turn
        "tool: 3 kilos",
        "tool: watered",
        "assistant: Three kilos of beans, and bed two is watered.",
    ]
    assert history == [*earlier, "user: How many beds?"]
    assert "secret plan" not in json.dumps(api.requests[0])
    ids = [c["id"] for m in api.requests[0]["messages"] for c in m.get("tool_calls") or []]
    assert ids == [m["tool_call_id"] for m in api.requests[0]["messages"] if m["role"] == "tool"]
    history = [_plain(m) for m in api.requests[1]["messages"] if m["role"] != "system"]
    assert history == [*earlier, "user: How many beds?", "assistant: Two.", "user: Sure?"]


@pytest.mark.asyncio
@needs_pi
async def test_pi_gets_the_summary_of_a_compacted_session_first(home, monkeypatch) -> None:
    s = ClaudeSession(cwd=str(home / "work"))
    s.user("ancient")
    s.compact("the gist")
    s.user("newer")
    s.reply("m1", thinking("hm"), text("noted"))
    s.save(home / "claude")
    spec = KernelSpec(model="fake/m", allowed_tools=["Read"], cwd=home / "work", resume="claude-1", max_seconds=60)
    with pi_fake_openai.FakeOpenAI([{"text": "ok"}]) as api:
        pi_fake_openai.install(monkeypatch, home, api.url)
        await PiKernel(CapturingEmitter()).run("go on", spec)
    history = [_plain(m) for m in api.requests[0]["messages"] if m["role"] != "system"]
    assert history[0].startswith("user: ") and "the gist" in history[0]
    assert history[1:] == ["user: newer", "assistant: noted", "user: go on"]


@pytest.mark.asyncio
@needs_pi
async def test_a_broken_session_starts_fresh(home, monkeypatch) -> None:
    s = ClaudeSession(cwd=str(home / "work"))
    s.add("system", subtype="informational")
    s.save(home / "claude")
    spec = KernelSpec(model="fake/m", allowed_tools=["Read"], cwd=home / "work", resume="claude-1", max_seconds=60)
    with pi_fake_openai.FakeOpenAI([{"text": "hello"}]) as api:
        pi_fake_openai.install(monkeypatch, home, api.url)
        events = CapturingEmitter()
        result = await PiKernel(events).run("hi", spec)
    assert (result.text, result.is_error) == ("hello", False)
    [failed] = events.of_kind("pi_session_import_failed")
    assert failed["error"] == "SessionImportError"
    assert events.of_kind("pi_resume_file_missing")
