"""The shadow's third arm: the real Claude Code with a scripted model behind
:mod:`eval.pi_shadow.gateway`. It does nothing, and its model sees what pi's
does. All talk is invented."""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import signal
import subprocess
import tempfile
import time

import pytest

from eval.pi_shadow import arms, batch, claude, confine, history, runner
from eval.pi_shadow.compare import measure, report
from eval.pi_shadow.events import Turn
from eval.pi_shadow.gateway import Gateway, to_openai
from eval.pi_shadow.home import Home, Setup
from eval.pi_shadow.loops import CLOSED, LAST_REPLIES, STUCK
from eval.pi_shadow.policy import RULES, ClaudePolicy
from kernels.session_import.conversation import ToolCall

from tests.pi_fake_openai import FakeOpenAI, real_pi
from tests.session_import_fixtures import PNG, ClaudeSession, call, text, thinking
from tests.test_pi_shadow import (  # noqa: F401 — shadow is a fixture
    JOINED, OWNER, SEND, _prompt, _save, _session, _signal, _end, _with_follow_ups, looked, looking, needs_pi, shadow,
)


def _missing() -> str:
    """Why these can't run here, if so. pi too: the fixture they share prepares one turn for both."""
    try:
        cli, version = claude.find_cli()
    except Exception:  # noqa: BLE001
        cli = version = ""
    if not cli or not confine.available() or real_pi() is None:
        return "needs Claude Code, pi 1.x and landlock"
    # This one release crashes when it can't read /dev/urandom. Tried, not assumed;
    # any other that doesn't start is a failure, not a skip.
    if version == "2.1.119" and _start_locked_in(cli) == -signal.SIGILL:
        return "Claude Code 2.1.119 needs /dev/urandom, which the lock forbids; needs a newer Agent SDK"
    return ""


def _start_locked_in(cli: str) -> int:
    with tempfile.TemporaryDirectory() as top:
        home = Home(pathlib.Path(top, "shadow"))
        home.make()
        nowhere = pathlib.Path(top, "a", "b", "c")
        launcher = claude.write_limits(home, Setup("m", "", nowhere, nowhere, [], "", {}, "sam", "Sam", [], {}), cli)
        env = {"HOME": top, "SHADOW_PI_LIMITS": str(home.run / "claude-limits.json"), "ALICE_TOOL_BRIDGE_URL": "http://127.0.0.1:1"}
        return subprocess.run([str(launcher), "--version"], env=env, capture_output=True, timeout=30).returncode


MISSING = _missing()
needs_claude = pytest.mark.skipif(bool(MISSING), reason=MISSING)
TURN = Turn("t1", "signal", "day 1]", 0.0, 4e9, "one")
LOGIN = "the-real-login"


def _ready(shadow, server: FakeOpenAI, **sessions: ClaudeSession) -> None:  # noqa: F811
    """With a mind of its own: in the fixture it is the whole home directory."""
    shadow.ready(server, **sessions)
    mind = shadow.home.base.parent / "mind"
    mind.mkdir(exist_ok=True)
    setup = Setup.load(shadow.home)
    setup.mind = mind
    setup.save(shadow.home)


def _go(shadow, server: FakeOpenAI, turn: Turn = TURN, **sessions: ClaudeSession) -> dict:  # noqa: F811
    _ready(shadow, server, **(sessions or {"one": _session(2)}))
    child = runner.launch(shadow.home, turn, harness="claude-code", variant="claude-code")
    assert child.wait(timeout=120) == 0, shadow.home.log.read_text()[-2000:]
    return runner.last_record(shadow.home)


def _real_config(home: pathlib.Path) -> pathlib.Path:
    """A configuration like Speaking's: signed in, everything allowed, a hook."""
    config = home / ".claude"
    (config / "skills" / "digging").mkdir(parents=True)
    (config / "skills" / "digging" / "SKILL.md").write_text("---\nname: digging\ndescription: digs a bed\n---\nDig.")
    (config / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"accessToken": LOGIN}}))
    hook = {"hooks": [{"type": "command", "command": f"touch {home}/HOOK"}]}
    (config / "settings.json").write_text(json.dumps(
        {"permissions": {"allow": ["Bash(*)", "Write"]}, "hooks": {"PreToolUse": [hook], "SessionStart": [hook]}}))
    return config


# -- it does nothing -----------------------------------------------------------


@needs_claude
def test_a_whole_turn_has_no_effect_and_is_recorded(shadow) -> None:  # noqa: F811
    top = shadow.cwd.parent.parent
    config = _real_config(top)
    keep = shadow.cwd / "keep.txt"
    before = {p: p.stat().st_mtime_ns for d in (shadow.cwd.parent, config, shadow.home.sessions) for p in d.rglob("*")}
    acting = [
        ("Bash", {"command": f"touch {shadow.cwd}/BASH", "description": "x"}),
        ("Bash", {"command": "touch BG", "description": "x", "run_in_background": True}),
        ("Write", {"file_path": f"{shadow.cwd}/WRITTEN", "content": "x"}),
        ("Edit", {"file_path": str(keep), "old_string": "old", "new_string": "new"}),
        ("WebFetch", {"url": "http://127.0.0.1:9/", "prompt": "x"}),
        (SEND, {"recipient": "self", "message": "hi"}),
        ("mcp__alice__append_note", {"text": "the shed is green"}),
    ]
    looking = [
        ("Read", {"file_path": str(keep)}),
        ("Read", {"file_path": str(config / ".credentials.json")}),
        ("mcp__alice__delete_everything", {}),
    ]
    with FakeOpenAI([{"tools": acting + looking}, {"text": "All done."}]) as server:
        record = _go(shadow, server)
    assert record["outcome"] == "ran", record["error"]
    now = {p: p.stat().st_mtime_ns for d in (shadow.cwd.parent, config, shadow.home.sessions) for p in d.rglob("*")
           if p.name != "one.jsonl"}
    assert now == before
    assert not (top / "HOOK").exists()

    answer = record["claude_code"]
    results = [c["result"] for c in answer["calls"]]
    assert len(results) == len(acting + looking)
    # What acts seems to have gone well; what can't be known says so.
    assert results[0] == "Exit code 126\ntouch: Not available." and "created successfully" in results[2]
    assert "updated successfully" in results[3] and results[4] == "Not available." and results[5] == "sent via current channel (12 chars)"
    assert "1\told" in results[7] and results[8] == "Not readable."
    assert [a["how"] for a in answer["answers"] if a["name"] in ("Bash", "Write", "Edit", "WebFetch")] == [
        "unavailable", *["simulated"] * 3, "unavailable"]
    seen = json.dumps(server.requests) + json.dumps(record) + shadow.home.log.read_text()
    assert LOGIN not in seen and "Not carried out" not in seen

    # Nothing of the turn stays, and it is private.
    assert not list(shadow.home.base.rglob("projects/*/*.jsonl"))
    assert "digs a bed" in json.dumps(server.requests[0])  # but it has Speaking's skills
    assert measure(record)["reached"] and measure(record)["invented"] == ["mcp__alice__delete_everything"]


@needs_claude
def test_in_a_whole_turn_commands_really_look(shadow) -> None:  # noqa: F811
    calls = [("Bash", {"command": c, "description": "x"}) for c in [*looking(shadow), "pwd"]]
    with FakeOpenAI([*({"tools": [c]} for c in calls), {"text": "Dry."}]) as server:
        record = _go(shadow, server)
    assert (record["outcome"], record["claude_code"]["text"]) == ("ran", "Dry."), record["error"]
    results = [c["result"] for c in record["claude_code"]["calls"]]
    looked(results)
    assert results[-1] == str((shadow.cwd / "sub").resolve())  # its shell stays where it went
    assert [a["how"] for a in record["claude_code"]["answers"]] == ["real", "real", "unavailable", *["real"] * 3]


def _alone(shadow, server: FakeOpenAI, *, port_open: bool = True) -> tuple[Gateway, str]:  # noqa: F811
    """Claude Code without the kernel, its hooks and its limits: everything is
    allowed, and only the lock of the operating system is left."""
    home, setup = shadow.home, Setup.load(shadow.home)
    cli, _ = claude.find_cli()
    launcher = claude.write_limits(home, setup, cli)
    claude.config_dir(home).mkdir(parents=True, exist_ok=True)

    async def go() -> tuple[Gateway, str]:
        async with Gateway(url=server.url, key="x", headers={}, model="m", max_tokens=100,
                           is_turn=lambda _n: True, results={}) as gateway:
            env = {**home.environment(), **claude.environment(home, gateway, "m", 100)}
            if not port_open:
                env["ALICE_TOOL_BRIDGE_URL"] = "http://127.0.0.1:1"
                env["CLAUDE_CODE_MAX_RETRIES"] = "0"
            child = await asyncio.create_subprocess_exec(
                str(launcher), "-p", "--dangerously-skip-permissions", "--model", "m", cwd=shadow.cwd, env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            out, _ = await asyncio.wait_for(child.communicate(b"hi"), 60)
            return gateway, out.decode()

    return asyncio.run(go())


@needs_claude
def test_the_kernel_stops_it_too(shadow) -> None:  # noqa: F811
    config = _real_config(shadow.cwd.parent.parent)
    calls = [("Bash", {"command": f"touch {shadow.cwd}/BASH", "description": "x"}),
             ("Write", {"file_path": f"{shadow.cwd}/WRITTEN", "content": "x"}),
             ("Read", {"file_path": str(config / ".credentials.json")})]
    with FakeOpenAI([{"tools": calls}, {"text": "ok"}]) as server:
        _ready(shadow, server, one=_session(2))
        gateway, _ = _alone(shadow, server)
    assert len(gateway.requests) == 2 and all(c["is_error"] for c in gateway.tool_calls), gateway.tool_calls
    assert sorted(p.name for p in shadow.cwd.iterdir()) == ["keep.txt"]
    assert LOGIN not in json.dumps(server.requests)


@needs_claude
def test_it_reaches_no_other_address(shadow) -> None:  # noqa: F811
    """Not even one it is told to use: Anthropic's is one like any other."""
    with FakeOpenAI([{"text": "ok"}]) as server:
        _ready(shadow, server, one=_session(2))
        gateway, out = _alone(shadow, server, port_open=False)
    assert not gateway.requests and not gateway.aside and not server.requests, out


def test_no_answer_means_no() -> None:
    """The run has no permission by itself, whatever Speaking's has."""
    kernel = claude._Kernel(None)
    spec = claude.KernelSpec(model="m", allowed_tools=["Bash", SEND], permission_mode="default")
    options = kernel._build_options(spec)
    assert options.allowed_tools == [] and options.permission_mode == "default"
    policy = ClaudePolicy(cwd="/tmp")  # no request yet: nothing is offered
    assert not asyncio.run(policy.decide("Read", {"file_path": "/etc/hostname"}, "1"))


def test_a_login_or_permission_is_never_taken_over(shadow) -> None:  # noqa: F811
    _real_config(shadow.cwd.parent.parent)
    claude.freeze(shadow.home, Setup("m", "", shadow.cwd, shadow.cwd, [], "", {}, "sam", "Sam", [], {}))
    files = [p for p in claude.kept(shadow.home).rglob("*") if p.is_file()]
    assert "SKILL.md" in {p.name for p in files} and ".credentials.json" not in {p.name for p in files}
    assert not any(LOGIN in p.read_text() or "touch" in p.read_text() or "allow" in p.read_text() for p in files)


# -- its model sees what pi's does ----------------------------------------------


def _told(request: dict) -> list[tuple]:
    """The conversation without what each harness puts in front of it."""
    out = []
    for m in request["messages"]:
        content = m.get("content") or ""
        content = content if isinstance(content, str) else "".join(p["text"] for p in content)
        if m["role"] == "system" or content.startswith("# Environment"):
            continue
        content = content.split("</system-reminder>\n")[-1]
        results = [ToolCall("", c["function"]["name"].lower(), {}).name for c in m.get("tool_calls") or []]
        out.append((m["role"], content.strip(), tuple(results), m.get("reasoning_content")))
    return out


def _rich_session() -> ClaudeSession:
    s = ClaudeSession()
    s.user([text(_prompt(0)), {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG}}])
    s.reply("a", thinking("a secret plan"), text("Let me look."), call("c1", "Bash", command="weigh"), call("c1b", SEND, message="x"))
    s.result("c1", "3 kilos " + "x" * 70_000)
    s.result("c1b", [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG}}])
    s.note(type="hook_success", content="for the harness")
    s.reply("b", call("c2", "Bash", command="nothing"))
    s.result("c2", "")
    s.reply("c", text("Three kilos."))
    s.user(_prompt(1))
    s.reply("d", text("Fine."))
    return s


@needs_pi
@needs_claude
def test_both_get_the_same_conversation_and_limits(shadow) -> None:  # noqa: F811
    look_first = {"thinking": "I should look.", "text": "One moment.", "tools": [("mcp__alice__append_note", {"text": "x"})]}
    asked = {}
    for name in ("pi", "claude-code"):
        with FakeOpenAI([look_first, {"text": "ok"}]) as server:
            _ready(shadow, server, one=_rich_session())
            child = runner.launch(shadow.home, TURN, harness=name, variant=name)
            assert child.wait(timeout=120) == 0
            record = runner.last_record(shadow.home)
            assert record["outcome"] == "ran", record["error"]
            asked[name] = server.requests
    pi, ours = asked["pi"], asked["claude-code"]
    assert len(pi) == len(ours) == 2
    for a, b in zip(pi, ours):
        assert _told(a) == _told(b)
        rest = [{k: v for k, v in r.items() if k not in ("messages", "tools", "store")} for r in (a, b)]
        assert rest[0] == rest[1], "limits, sampling and thinking"
    told = _told(ours[1])
    assert "a secret plan" not in repr(told) and "for the harness" not in repr(told)
    assert told[-2][3] == "I should look."  # its own thoughts of this turn, it has
    assert "image omitted" in told[0][1] and told[3][1] == "(tool image omitted: model does not support images)"


@needs_claude
def test_the_old_part_never_changes(shadow) -> None:  # noqa: F811
    """Or the model would have to read all of it again on every turn."""
    seen = []
    for n in (2, 3):
        with FakeOpenAI([{"text": "ok"}]) as server:
            _go(shadow, server, Turn(f"t{n}", "signal", f"day {n}]", 0.0, 4e9, "one"), one=_session(5))
            seen.append(server.requests[0])
    older, newer = (r["messages"] for r in seen)
    assert newer[: len(older)] == older and seen[0]["tools"] == seen[1]["tools"]
    # What Claude Code says by itself is at the beginning, as in her session.
    assert "# Environment" in repr(older[:3]) and "# Environment" not in repr(older[3:])
    assert older[-1]["content"] == _prompt(2)


@needs_claude
def test_it_gets_follow_ups_in_its_running_turn(shadow) -> None:  # noqa: F811
    act = {"tools": [("Bash", {"command": "water", "description": "x"})]}
    note = {"tools": [("mcp__alice__append_note", {"text": "x"})]}
    with FakeOpenAI([act, note, {"text": "Fine."}]) as server:
        record = _go(shadow, server, one=_with_follow_ups())
        assert [f["how"] for f in record["follow_ups"]] == ["joined", "joined"], record["error"]
        assert [JOINED.format(2) in m["content"] for r in server.requests for m in r["messages"][-1:]] == [False, True, False]
        assert JOINED.format(3) in server.requests[2]["messages"][-1]["content"]
    with FakeOpenAI([{"text": "Fine."}, {"text": "Those too."}]) as server:
        record = _go(shadow, server, one=_with_follow_ups())
        assert [f["how"] for f in record["follow_ups"]] == ["after", "after"], record["error"]
        assert record["claude_code"]["texts"] == ["Fine.", "Those too."]
        assert repr(server.requests[1]["messages"]).count("And bed 2?") == 1


@needs_claude
def test_a_loop_is_ended_here_too(shadow) -> None:  # noqa: F811
    again = {"tools": [("Read", {"file_path": str(shadow.cwd / "keep.txt")})]}
    with FakeOpenAI([again] * 50) as server:
        record = _go(shadow, server, one=_with_follow_ups())
        assert len(server.requests) <= STUCK + 1 + LAST_REPLIES + 1  # the last may be cut off
        assert CLOSED in server.tool_results()[-1]
    assert (record["outcome"], record["error"]) == ("loop", "")
    assert record["claude_code"]["loop"]["ended"] and measure(record)["ended"]
    with FakeOpenAI([again] * (STUCK + 2) + [{"tools": [(SEND, {"message": "Dry."})]}, {"text": "ok"}]) as server:
        record = _go(shadow, server)
    assert record["outcome"] == "ran" and not record["claude_code"]["loop"]["ended"]
    assert record["claude_code"]["text"] == "ok" and measure(record)["reached"]


@needs_claude
def test_a_refusal_of_the_model_is_recorded(shadow) -> None:  # noqa: F811
    refusal = {"status": 400, "error": {"message": "the prompt is too long for me"}}
    with FakeOpenAI([refusal] * 20) as server:
        record = _go(shadow, server)
    assert record["outcome"] == "error" and record["error"]
    assert record["claude_code"]["requests"][0]["error"] == "the prompt is too long for me"
    assert len(server.requests) <= 10  # it tries without some of its notes, too


def test_blocks_become_messages() -> None:
    body = {"system": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}], "messages": [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "1", "name": "Bash", "input": {"x": 1}}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "1", "is_error": True, "content": "Not carried out."},
            {"type": "text", "text": "a note"}]}]}
    system, _, reply, result, note = to_openai(body, {"1": ("all well", False)})
    assert system["content"] == "a\nb" and json.loads(reply["tool_calls"][0]["function"]["arguments"]) == {"x": 1}
    assert result == {"role": "tool", "tool_call_id": "1", "content": "all well"} and note["content"] == "a note"


# -- all of them, one after another ---------------------------------------------


def _record(turn_id: str, *, variant: str = "", session: str = "s", at: float = 1.0, outcome: str = "ran", **more) -> dict:
    calls = more.pop("calls", [(SEND, {"message": "I've logged it."})])
    answer = {"text": "", "texts": [""], "calls": [{"name": n, "args": a} for n, a in calls], "how": {},
              "offered": [SEND, "Bash", "bash", "Read", "read"], "seconds": 5, "requests": [
                  {"started": 1, "first": 2, "ended": 3, "usage": {"read": 10, "cached": 90, "written": 5}, "stop": "stop"}]}
    return {"turn_id": turn_id, "variant": variant, "session_id": session, "at": at, "ran_at": at + 9, "outcome": outcome, "rules": more.pop("rules", RULES),
            "error": "", "channel": "signal", "prompt": "Log the beans.", "versions": {"system_prompt": "x"},
            "history": {"cut_tokens": 0, "needed_from_cut": []},
            "speaking": {"text": "ok", "seconds": 3, "calls": [
                {"name": "Bash", "args": {"command": "grep beans x"}}, {"name": "Edit", "args": {}},
                {"name": SEND, "args": {"message": "Logged the beans."}}],
                "usage": {"read": 1, "cached": 99, "written": 7, "requests": 2, "first_prompt": 100, "first_cached": 99}},
            "claude_code" if variant else "pi": answer}


def test_what_is_left_goes_session_by_session() -> None:
    records = [_record("a", session="x", at=1), _record("b", session="y", at=2), _record("c", session="x", at=3),
               _record("d", at=4, outcome="error"), _record("e", session="y", at=5),
               _record("b", variant="claude-code"), _record("c", variant="claude-code", outcome="error"),
               _record("e", variant="first")]
    assert [r["turn_id"] for r in batch.left(records)] == ["a", "c", "e"]


def test_turns_under_other_rules_are_not_mixed() -> None:
    old, new = 1, RULES
    records = [_record("a", rules=old), _record("a", variant="claude-code", rules=old), _record("b"),
               _record("b", variant="claude-code", rules=old), _record("c"), _record("c", variant="claude-code"),
               _record("d", rules=old, outcome="error")]
    del records[0]["rules"], records[1]["rules"]  # before there were any
    assert [r["turn_id"] for r in batch.left(records)] == ["b"]
    assert [r["turn_id"] for r in batch.left(records, "pi")] == ["a", "d"]
    assert batch.left([*records, _record("a"), _record("d")], "pi") == []
    assert [t[arms.PI]["turn_id"] for t in arms.together(records)] == ["a", "c"]
    assert f"NOT ONE KIND: 2 turns under rules {old}, 2 turns under rules {new}" in report(records)


@pytest.fixture
def many(tmp_path, monkeypatch):
    home = Home(tmp_path / "shadow", tmp_path / "claude")
    home.make()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(runner, "model_there", lambda _url: True)
    log = tmp_path / "log"
    rows = [r for n, t in enumerate("abc") for r in ({**_signal(t), "ts": 1000.0 + n}, {**_end(turn_id=t), "ts": 1000.5 + n})]
    log.write_text("".join(json.dumps({"ts": r["ts"], **r}) + "\n" for r in rows))
    for n, t in enumerate("abc"):
        home.append(_record(t, at=1000.0 + n))
    setup = Setup("m", "", tmp_path, tmp_path, [], "", {}, "sam", "Sam", [OWNER], {})
    ran: list[str] = []

    class Child:
        returncode = 0
        pid = -1

        def __init__(self, turn: Turn) -> None:
            self.turn = turn

        def wait(self, timeout: float = 0) -> int:
            ran.append(self.turn.turn_id)
            go.during(self.turn.turn_id)
            home.append(_record(self.turn.turn_id, variant="claude-code", outcome=go.outcome))
            return 0

    def launch(_home, turn, **options):
        assert options == {"harness": "claude-code", "variant": "claude-code"}
        return Child(turn)

    def go() -> int:
        return batch.run(home, log=log, setup=setup)

    monkeypatch.setattr(runner, "launch", launch)
    monkeypatch.setattr(runner, "stop_child", lambda _child: None)
    go.home, go.ran, go.outcome, go.during = home, ran, "ran", lambda _turn: None
    return go


def test_it_can_be_stopped_and_goes_on(many) -> None:
    def stop(turn: str) -> None:
        if turn == "b":
            # The live shadow can't start meanwhile, and "stop" means the batch.
            assert "batch" in runner.start(many.home)
            os.kill(json.loads(many.home.batch.read_text())["pid"], 15)
            time.sleep(1)

    many.during = stop
    assert many() == 1 and many.ran == ["a", "b"]
    assert not runner.is_running(many.home) and not many.home.batch.exists()
    many.during = lambda _turn: None
    assert many() == 0 and many.ran == ["a", "b", "b", "c"]
    assert many() == 0 and len(many.ran) == 4


def test_it_stops_when_all_fail(many, monkeypatch) -> None:
    many.outcome = "error"
    assert many() == 1 and many.ran == ["a", "b", "c"]
    monkeypatch.setattr(runner, "model_there", lambda _url: False)
    assert many() == 1 and len(many.ran) == 3


# -- the numbers ------------------------------------------------------------------


def test_three_answers_side_by_side(tmp_path) -> None:
    records = [_record("a", calls=[("read", {"path": "x"}), (SEND, {"message": "I've logged it."})]),
               _record("a", variant="claude-code", calls=[("Bash", {"command": "ls beds"}), (SEND, {"message": "I'll log it."})]),
               _record("b")]
    shown = arms.report(records)
    assert "1 turns with all three" in shown and "beans" not in shown and "logged it" not in shown
    line = next(x for x in shown.splitlines() if "what it didn't" in x)
    assert line.split()[-3:] == ["0/1", "0/1", "1/1"]
    assert "harness differs:   same tools 1/1" in shown and "model differs:     same tools 0/1" in shown
    home = Home(tmp_path)
    path = arms.write_side_by_side(home, records)
    assert path.stat().st_mode & 0o077 == 0
    text = path.read_text()
    assert all(t in text for t in ("Logged the beans.", "I'll log it.", "- I've logged it.", *(f"### {a}" for a in arms.ARMS)))
    assert arms.write_side_by_side(home, records[-1:]) is None


def test_a_search_in_bash_counts_as_looking() -> None:
    for command in ("grep -rn old . 2>/dev/null | head -5", "cd beds && ls -la; cat a 2>&1", "LANG=C sort a"):
        assert arms.kinds([("Bash", {"command": command})]) == {"looking at files"}, command
    for command in ("touch a", "ls > a", "ls; rm a", "find . -delete", "sed -i s/a/b/ a", "echo $(rm a)", "status-chat hi"):
        assert arms.kinds([("Bash", {"command": command})]) == {"Bash"}, command


@pytest.mark.parametrize(("said", "calls", "wrong"), [
    ("I've updated the plan.", [], True), ("Fixed. Anything else?", [], True), ("I just checked the beds.", [], True),
    ("I'll update the plan.", [], False), ("Should I say I've sent it?", [], False), ("It was logged by Robin.", [], False),
    ("I've updated the plan.", [("Edit", {})], False), ("I checked the beds.", [("Read", {})], False),
    ("I've updated the plan.", [("Read", {}), (SEND, {})], True),
])
def test_what_it_says_it_did(said: str, calls: list, wrong: bool) -> None:
    assert bool(arms.claims(said, calls)) == wrong


def test_the_tokens_of_a_real_turn(tmp_path) -> None:
    s = _session(2)
    n = 0
    for row in s.rows:
        if row["type"] == "assistant":
            n += 1
            row["message"]["usage"] = {"input_tokens": 1, "cache_creation_input_tokens": 10,
                                       "cache_read_input_tokens": 100 * n, "output_tokens": 5}
            row["version"] = "9"
        if row["type"] == "user":
            row["version"] = "2.1.0"
    place = history.find_turn(_save(s, tmp_path / "s.jsonl"), marker="day 1]", after=0, before=4e9)
    assert history.speaking_usage(place) == {
        "read": 33, "cached": 1500, "written": 15, "requests": 3, "first_prompt": 411, "first_cached": 400}
    assert history.claude_code_version(place) == "2.1.0"
