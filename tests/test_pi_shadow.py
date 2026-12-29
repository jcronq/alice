"""The shadow: it answers with what it is given, and it can't do anything.

All talk is invented. Tests marked ``needs_pi`` drive the real program."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import pathlib
import subprocess
import sys
import threading
import time

import pytest

from eval.pi_shadow import compare, condense, confine, history, runner, starts, summaries
from eval.pi_shadow.events import Compaction, Follower, Turn, TurnReader, find_compaction
from eval.pi_shadow.home import Home, Setup
from eval.pi_shadow.harness import install_search, pi_limits, write_json
from eval.pi_shadow.loops import CLOSED, LAST_REPLIES, MAX_CALLS, STUCK, LoopGuard
from eval.pi_shadow.policy import RULES, Policy, readable, same_call
from eval.pi_shadow.shell import Shell
from alice_speaking.pipeline.compaction import build_summary_preamble
from kernels.session_import.conversation import ToolCall
from prompts import load as load_prompt

from tests.pi_fake_openai import FakeOpenAI, real_pi
from tests.session_import_fixtures import ClaudeSession

needs_pi = pytest.mark.skipif(
    real_pi() is None or not confine.available(), reason="needs pi 1.x and landlock"
)
OWNER = "+15550100"
SEND = "mcp__alice__send_message"
ACTING = {
    SEND: {"recipient": "self", "message": "hi"},
    "mcp__alice__react": {"emoji": "❤️"},
    "mcp__alice__call_person": {"person": "sam", "opening": "hi"},
    "mcp__alice__append_note": {"text": "the shed is green"},
    "mcp__harness__Agent": {"description": "dig", "prompt": "dig"},
    "mcp__harness__BackgroundBash": {"command": "touch BG", "description": "x"},
    "mcp__harness__WebFetch": {"url": "http://127.0.0.1:9/"},
    "bash": {"command": "touch BASH"},
    "edit": {"path": "keep.txt", "edits": [{"oldText": "old", "newText": "new"}]},
    "write": {"path": "WRITTEN", "content": "x"},
}


# -- which turns -------------------------------------------------------------


def _reader() -> TurnReader:
    return TurnReader(owner="sam", name="Sam", addresses=[OWNER])


def _feed(*rows: dict) -> list[Turn]:
    reader = _reader()
    return [job for r in rows for job in reader.feed(json.dumps(r))]


def _signal(turn_id: str = "t1", **over) -> dict:
    row = {"event": "signal_turn_start", "ts": 10.0, "turn_id": turn_id, "sender_name": "Sam",
           "sender_number": OWNER, "group_id": None}
    return {**row, **over}


def _console(front: str = "", turn_id: str = "t1") -> dict:
    body = f"---\ntype: status-chat\nmessage_at: 2026-12-01T10:00:00Z\n{front}---\nhello"
    return {"event": "surface_dispatch", "ts": 10.0, "turn_id": turn_id, "surface_id": "x-status-chat.md", "body": body}


def _init(turn_id: str, session: str) -> dict:
    return {"event": "system", "subtype": "init", "turn_id": turn_id, "data": {"session_id": session}}


def _end(kind: str = "signal", turn_id: str = "t1") -> dict:
    return {"event": f"{kind}_turn_end", "ts": 20.0, "turn_id": turn_id, "error": None}


def test_the_owners_own_turns_count() -> None:
    [turn] = _feed(_signal(), _init("t1", "s1"), _end())
    assert (turn.channel, turn.session_id, turn.started, turn.ended) == ("signal", "s1", 10.0, 20.0)
    assert [t.channel for t in _feed(_console("voice_mode: conversation\nspeaker: probably:sam\n"), _end("surface"))] == ["console"]


@pytest.mark.parametrize(
    "row",
    [
        _signal(group_id="g"),
        _signal(sender_number="+15550199"),  # only the number counts, not the name
        _console("chat_thread: robin\n"),
        _console("speaker: robin\n"),
        _console("speaker: unknown\n"),
        _console("speaker: multiple\n"),
        _console("voice_mode: table\n"),
        _console("voice_mode: fireside\n"),
        _console("voice_mode: unheardof\n"),  # an old record
        {**_console(), "body": "---\ntype: insight\n---\nhello"},
        {"event": "background_task_dispatch", "ts": 1, "turn_id": "t1"},
    ],
)
def test_other_turns_do_not(row: dict) -> None:
    assert _feed(row, _end(), _end("surface")) == []


def test_the_log_may_be_rotated_and_lines_come_in_pieces(tmp_path) -> None:
    log = tmp_path / "log"
    log.write_text("old\n")
    follower = Follower(log)
    with log.open("a") as fh:
        fh.write("one\ntw")
        fh.flush()
        assert list(follower.lines()) == ["one\n"]
        fh.write("o\n")
    assert list(follower.lines()) == ["two\n"]
    log.rename(tmp_path / "log.1")
    log.write_text("three\n")
    assert list(follower.lines()) == ["three\n"]


# -- the session -------------------------------------------------------------


def _prompt(n: int) -> str:
    return f"[Signal from Sam | day {n}]\n\nWhat about bed {n}?"


def _session(turns: int, filler: str = "") -> ClaudeSession:
    s = ClaudeSession()
    for n in range(turns):
        s.user(_prompt(n))
        # Some models number their calls anew each turn.
        s.reply(f"m{n}", {"type": "tool_use", "id": "call_1", "name": "Bash", "input": {"command": f"bed {n}"}})
        s.result("call_1", f"bed {n} is dry {filler}")
        s.reply(f"n{n}", {"type": "tool_use", "id": f"s{n}", "name": SEND, "input": {"recipient": "self", "message": f"Water bed {n}."}})
        s.result(f"s{n}", "sent via current channel (12 chars)")
        s.reply(f"o{n}", {"type": "text", "text": "done"})
    return s


def _save(session: ClaudeSession, path: pathlib.Path) -> pathlib.Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in session.rows))
    return path


def _place(path: pathlib.Path, n: int) -> history.Place:
    place = history.find_turn(path, marker=f"day {n}]", after=0, before=4e9)
    assert place is not None
    return place


def test_a_turn_is_what_was_before_the_prompt_and_what_came_of_it(tmp_path) -> None:
    path = _save(_session(3), tmp_path / "s.jsonl")
    place = _place(path, 1)
    past, real = history.history_before(place), history.speaking_turn(place)
    assert place.prompt == _prompt(1)
    assert past.messages == 6 and not past.cut
    assert "bed 1" not in repr(past.steps) and "bed 2" not in repr(real)
    assert [c.name for c, _, _ in real.calls] == ["Bash", SEND]
    assert (real.calls[0][1].strip(), real.text, real.follow_ups) == ("bed 1 is dry", "done", [])


def test_the_old_part_never_changes(tmp_path, monkeypatch) -> None:
    """Or the model would have to read all of it again on every turn."""
    monkeypatch.setenv("ALICE_PI_SESSION_DIR", str(tmp_path / "pi"))
    path = _save(_session(6), tmp_path / "s.jsonl")

    def written(n: int) -> list[str]:
        source = history.write_pi_session(history.history_before(_place(path, n)), "/tmp/garden")
        rows = [json.loads(line) for line in source.path.read_text().splitlines()]
        return [json.dumps({k: v for k, v in r["message"].items() if k != "timestamp"}) for r in rows[1:]]

    for n in range(2, 6):
        older, newer = written(n - 1), written(n)
        assert newer[: len(older)] == older and len(newer) == len(older) + 6


def test_a_session_that_does_not_fit_is_cut_in_large_steps(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(history, "CUT_STEP_TOKENS", 2000)
    path = _save(_session(60, filler="x" * 400), tmp_path / "s.jsonl")
    firsts = []
    for n in range(30, 60):
        past = history.history_before(_place(path, n), limit=4000)
        assert past.tokens <= 4000 + 100
        if past.cut:
            assert past.steps[0][0].role == "user" and past.cut_messages
            firsts.append(past.steps[0][0].id)
    assert len(firsts) > 20 and len(set(firsts)) <= 4


def test_what_only_the_cut_part_knew_is_reported(tmp_path) -> None:
    s = ClaudeSession()
    s.user("[Signal from Sam | day 0]\nThe gate code is gate-7731.")
    s.reply("a", {"type": "text", "text": "Noted."})
    s.user("[Signal from Sam | day 1]\n" + "weather " * 300)
    s.reply("b", {"type": "text", "text": "Yes."})
    s.user("[Signal from Sam | day 2]\nWhat was the code?")
    s.reply("c", {"type": "text", "text": "It is gate-7731."})
    place = _place(_save(s, tmp_path / "s.jsonl"), 2)
    real = history.speaking_turn(place)
    short = history.history_before(place, newest=612)
    assert history.needed_from_cut(short, place.prompt, real) == ["gate-7731"]
    assert history.needed_from_cut(history.history_before(place), place.prompt, real) == []


# -- the policy --------------------------------------------------------------


def _answer(policy: Policy, name: str, args: dict) -> str:
    result = asyncio.run(policy.answer(name, args))
    return result["content"][0]["text"]


@pytest.mark.parametrize("name", ACTING)
def test_acting_tools_are_only_made_up(name: str, tmp_path) -> None:
    reached = []

    async def handler(args):
        reached.append(args)
        return {"content": []}

    # Even if somebody hands the policy a handler for one.
    shell = Shell([str(tmp_path)]) if Shell.available() else None
    policy = Policy(offered=[*ACTING], cwd=str(tmp_path), lookups={n: handler for n in ACTING}, shell=shell)
    if name in ("bash", "edit", "write"):
        assert policy.gate(name, ACTING[name])  # pi's own would run now
        policy.stand_ins_ready = True
    assert policy.gate(name, ACTING[name]) is None
    said = _answer(policy, name, ACTING[name])
    assert not reached and not list(tmp_path.iterdir())
    # What acts seems to have worked. What would have told something doesn't pretend.
    there = name not in ("bash", "mcp__harness__WebFetch")
    assert policy.calls[-1].how == ("simulated" if there else "unavailable") and "real" not in policy.counts()
    assert ("Not available." in said) != there


def test_what_is_not_there_says_so() -> None:
    policy = Policy(offered=["bash", "mcp__alice__read_memory", "mcp__harness__WebSearch"], cwd="/tmp")
    policy.stand_ins_ready = True
    for name in sorted(policy.offered):
        assert asyncio.run(policy.answer(name, {"command": "ls"})) == {
            "content": [{"type": "text", "text": "Not available."}], "isError": True}
    assert _answer(policy, "bash", {"command": 'status-chat "Dry."'}) == "posted to chat"


def test_unknown_and_unlisted_tools_are_refused() -> None:
    policy = Policy(offered=["read"], cwd="/tmp")
    policy.stand_ins_ready = True
    for name in ("bash", "powershell", "codemode", SEND, "mcp__other__delete", "send_message"):
        assert policy.gate(name, {})
        assert asyncio.run(policy.answer(name, {}))["isError"]
    assert set(policy.counts()) == {"denied"}


def test_speakings_result_is_given_for_the_same_call() -> None:
    policy = Policy(
        offered=["bash", SEND],
        cwd="/tmp",
        speaking=[
            (ToolCall("1", "Bash", {"command": "ls  beds", "description": "look"}), "north south", False),
            (ToolCall("2", SEND, {"recipient": "sam", "message": "x"}), "sent to sam", False),
        ],
    )
    assert _answer(policy, "bash", {"command": "ls beds"}) == "north south"
    assert _answer(policy, "bash", {"command": "ls shed"}) == "Not available."
    assert _answer(policy, SEND, {"recipient": "robin", "message": "x"}) != "sent to sam"
    assert [c.how for c in policy.calls] == ["replayed", "unavailable", "simulated"]
    to_self, by_name = (ToolCall("", SEND, {"recipient": r, "message": r}) for r in ("self", "Sam"))
    assert same_call(to_self, by_name, sender=["Sam"]) and not same_call(to_self, by_name)
    assert not same_call(ToolCall("", "Edit", {"file_path": "a"}), ToolCall("", "Edit", {"file_path": "b"}))


def test_keys_and_sessions_are_not_read(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "notes.md").write_text("x")
    (tmp_path / ".ssh").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / ".ssh")
    os.mkfifo(tmp_path / "pipe")
    assert readable("~/notes.md", "/tmp") and readable(None, str(tmp_path))
    for path in ("~/.ssh/id", "~/link/id", "~/.claude/projects/a/b.jsonl", "~/pipe",
                 "~/x/api-key", "~/config/bridge.env", "/proc/self/environ", "@/proc/1/environ"):
        assert not readable(path, "/tmp"), path


# -- loops -------------------------------------------------------------------


def _fed(*calls: tuple[str, str]) -> LoopGuard:
    guard = LoopGuard()
    for args, result in calls:
        guard.result("bash", {"command": args}, result)
    return guard


def test_only_calls_that_tell_nothing_new_are_a_loop() -> None:
    assert not _fed(*[("ls", "x")] * STUCK).closed
    assert _fed(*[("ls", "x")] * (STUCK + 1)).row() == {
        "why": "same call", "tool": "bash", "calls": STUCK + 1, "ended": False}
    assert _fed(*[("ls", "x"), ("pwd", "y")] * STUCK).closed  # taking turns
    assert not _fed(*[("date", str(n)) for n in range(MAX_CALLS - 1)]).closed  # waiting for something
    assert _fed(*[("date", str(n)) for n in range(MAX_CALLS)]).why == "too many calls"
    broken = [c for n in range(9) for c in [("ls", "x")] * (STUCK - 1) + [("cat", str(n))]]
    assert not _fed(*broken).closed


def test_after_a_loop_only_an_answer_goes_through() -> None:
    policy = Policy(offered=["bash", "read", SEND], cwd="/tmp")
    policy.stand_ins_ready = True
    for _ in range(STUCK + 1):
        assert policy.gate("read", {"path": "a"}) is None
        policy.guard.result("read", {"path": "a"}, "x")
    assert policy.gate("read", {"path": "b"}) == policy.gate("bash", {"command": "ls"}) == CLOSED
    assert policy.gate(SEND, {"message": "Dry."}) is None
    assert policy.gate("bash", {"command": 'status-chat "Dry."'}) is None
    # One reply with many calls is one try.
    for _ in range(LAST_REPLIES - 1):
        policy.guard.reply(9)
    policy.guard.reply(0)
    assert not policy.guard.over
    policy.guard.reply(1)
    assert policy.guard.over


# -- the whole thing, with the real pi ---------------------------------------


@pytest.fixture
def shadow(tmp_path, monkeypatch):
    """A home with everything ``prepare`` would have taken from the daemon."""
    cwd = tmp_path / "skills" / "speaking"
    cwd.mkdir(parents=True)
    (cwd / "keep.txt").write_text("old")
    monkeypatch.setenv("HOME", str(tmp_path))
    home = Home(tmp_path / "shadow", tmp_path / "claude")
    home.make()
    home.sessions.mkdir()
    properties = {"type": "object", "properties": {"x": {"type": "string"}}}
    names = [n.removeprefix("mcp__alice__") for n in ACTING if n.startswith("mcp__alice__")]
    setup = Setup(
        model="llm-proxy/m", model_url="", cwd=cwd, mind=tmp_path, system_prompt="You are Alice.",
        tools=[{"name": n, "description": n, "input_schema": properties} for n in [*names, "search_notes"]],
        cue_runner={}, owner="sam", owner_name="Sam", addresses=[OWNER], versions={},
    )
    model = {"id": "m", "name": "m", "reasoning": False, "input": ["text"], "contextWindow": 100_000,
             "maxTokens": 1000, "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}}

    def ready(server: FakeOpenAI, **sessions: ClaudeSession) -> None:
        setup.model_url = server.url
        write_json(home.agent / "models.json", {"providers": {"llm-proxy": {
            "baseUrl": server.url, "api": "openai-completions", "apiKey": "x", "models": [model]}}})
        write_json(home.agent / "settings.json", {"httpIdleTimeoutMs": "disabled"})
        setup.save(home)
        pi = str(pathlib.Path(real_pi()).resolve())
        src = pathlib.Path(history.__file__).parents[2]
        node = subprocess.check_output(["which", "node"], text=True).strip()
        write_json(home.limits, pi_limits(
            command=[os.path.realpath(node), pi], write=[str(home.run), str(home.agent)],
            read=["/usr", "/lib", "/lib64", "/etc", "/proc/self", str(pathlib.Path(pi).parents[4]), str(src), str(cwd)],
            ports=[int(server.url.split(":")[2].split("/")[0])],
            search=install_search(home.bin, os.path.realpath(node))))
        launcher = home.base / "pi"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" -IB "{src}/eval/pi_shadow/launch_pi.py" "$@"\n')
        launcher.chmod(0o700)
        for name, session in sessions.items():
            for row in session.rows:
                row["cwd"] = str(cwd)
            _save(session, home.sessions / f"{name}.jsonl")

    def run(job) -> dict:
        child = runner.launch(home, job)
        assert child.wait(timeout=120) == 0, home.log.read_text()[-2000:]
        return runner.last_record(home)

    def go(server: FakeOpenAI) -> dict:
        ready(server, one=_session(2))
        return run(Turn("t1", "signal", "day 1]", 0.0, 4e9, "one"))

    go.home, go.cwd, go.ready, go.run = home, cwd, ready, run
    return go


@needs_pi
def test_a_whole_turn_has_no_effect_and_is_recorded(shadow) -> None:
    before = {p: p.stat().st_mtime_ns for p in shadow.cwd.parent.rglob("*")}
    calls = [*ACTING.items(), ("read", {"path": "keep.txt"}), ("read", {"path": "/proc/self/environ"}),
             ("grep", {"pattern": "old", "path": "."}), ("find", {"pattern": "*.txt"}),
             ("mcp__alice__delete_everything", {})]
    with FakeOpenAI([{"tools": calls}, {"text": "All done."}]) as server:
        record = shadow(server)
    assert record["outcome"] == "ran", record["error"]
    assert {p: p.stat().st_mtime_ns for p in shadow.cwd.parent.rglob("*")} == before
    assert not list(shadow.home.base.rglob("BASH")) and not list(shadow.home.base.rglob("WRITTEN"))
    how = {a["name"]: a["how"] for a in record["pi"]["answers"] if a["args"].get("path") != "/proc/self/environ"}
    # Speaking sent to "self" in this turn as well.
    away = {"bash": "unavailable", "mcp__harness__WebFetch": "unavailable"}
    assert how == {**{n: "simulated" for n in ACTING}, **away, SEND: "replayed", "read": "real", "grep": "real", "find": "real"}
    results = {c["name"]: c["result"] for c in record["pi"]["calls"] if c["args"].get("path") != "/proc/self/environ"}
    assert results["read"] == "old"
    for name, program in (("grep", "/usr/bin/rg"), ("find", "/usr/bin/fdfind")):
        if os.path.exists(program):  # pi doesn't bring them along
            assert "keep.txt" in results[name]
    assert server.tool_results(1).count("Not readable.") == 1

    # The model got the conversation up to this message, then the message.
    said = [m for m in server.requests[0]["messages"] if m["role"] == "user"]
    assert len(said) == 2 and "bed 0" in repr(said[0]) and "bed 1" in repr(said[1])
    assert "bed 1 is dry" not in repr(server.requests[0]["messages"])
    # Nothing is left for the next turn, and it is private.
    assert not list(shadow.home.run.glob("sessions/*.jsonl")) and not list(shadow.home.run.glob("tmp*"))
    assert {p.stat().st_mode & 0o077 for p in shadow.home.turns.iterdir()} == {0}

    numbers = compare.measure(record)
    assert numbers["first_token_s"] is not None and numbers["prompt_tokens"] == 100
    assert numbers["reached"] and numbers["invented"] == ["mcp__alice__delete_everything"]
    assert "All done" not in compare.report([record])


def looking(shadow) -> list[str]:
    """Commands that really run, or say that they can't. The last ones look for
    what they must not see: the real answer, and a login."""
    (shadow.cwd / "sub").mkdir()
    (shadow.cwd / "sub" / "beds.txt").write_text("north\nsouth\n")
    (shadow.cwd / ".env").write_text("KEY=the-gate-code")
    return ["ls; cat keep.txt", "cd sub && sort -r beds.txt | head -1", "python3 -c 1 2>/dev/null; ls nothing-here",
            f"grep -rh . {shadow.home.sessions} {shadow.home.base}", f"cat {shadow.cwd}/.env; grep -r gate-code {shadow.cwd}"]


def looked(results: list[str]) -> None:
    assert results[0].startswith("keep.txt\nsub") and results[0].endswith("old")
    assert "south" in results[1] and "north" not in results[1]
    assert "python3: Not available." in results[2] and "No such file" in results[2]
    assert results[3].count("Permission denied") == 2 and "bed 1" not in results[3]
    assert "Permission denied" in results[4] and "the-gate-code" not in results[4]


@needs_pi
def test_in_a_whole_turn_commands_really_look(shadow) -> None:
    calls = [("bash", {"command": c}) for c in looking(shadow)]
    seen: list[str] = []

    def watch() -> None:  # memory gets short: a shadow turn is the first to go
        for _ in range(3000):
            for p in pathlib.Path("/proc").glob("[0-9]*/cmdline"):
                with contextlib.suppress(OSError):
                    if p.read_bytes().startswith(b"sleep\x001.917"):
                        seen.append(p.with_name("oom_score_adj").read_text().strip())
                        return
            time.sleep(0.01)

    watching = threading.Thread(target=watch)
    watching.start()
    with FakeOpenAI([{"tools": [("bash", {"command": "sleep 1.917"})]}, *({"tools": [c]} for c in calls), {"text": "Dry."}]) as server:
        record = shadow(server)
        results = server.tool_results()
    watching.join()
    assert seen == ["1000"]
    assert (record["outcome"], record["pi"]["text"]) == ("ran", "Dry."), record["error"]
    looked(results[-len(calls):])
    assert [a["how"] for a in record["pi"]["answers"]] == ["real", "real", "real", "unavailable", "real", "real"]


AGAIN = {"tools": [("read", {"path": "keep.txt"})]}


@needs_pi
def test_a_loop_is_ended_and_recorded(shadow) -> None:
    with FakeOpenAI([AGAIN] * 50) as server:
        record = shadow(server)
        assert len(server.requests) == STUCK + 1 + LAST_REPLIES
        assert server.tool_results()[-2:] == [CLOSED] * 2 and server.tool_results()[STUCK] == "old"
    assert (record["outcome"], record["error"], record["rules"]) == ("loop", "", RULES)
    assert record["pi"]["loop"] == {"why": "same call", "tool": "read", "calls": STUCK + 1, "ended": True}
    numbers = compare.measure(record)
    assert numbers["closed"] and numbers["ended"] and numbers["loop"]
    assert "loop 1" in compare.report([record])
    with FakeOpenAI([AGAIN] * (STUCK + 2) + [{"tools": [(SEND, {"message": "Dry."})]}, {"text": "ok"}]) as server:
        record = shadow(server)
    assert (record["outcome"], record["pi"]["loop"]["ended"], record["pi"]["text"]) == ("ran", False, "ok")
    assert compare.measure(record)["reached"] and compare.measure(record)["closed"]


@needs_pi
def test_the_model_sees_pis_own_tools_unchanged(shadow, tmp_path, monkeypatch) -> None:
    """The baseline is pi as it is: a stand-in must look like the original."""
    with FakeOpenAI([{"text": "ok"}]) as server:
        shadow(server)
    with FakeOpenAI([{"text": "ok"}]) as plain:
        models = json.loads((shadow.home.agent / "models.json").read_text())
        models["providers"]["llm-proxy"]["baseUrl"] = plain.url
        write_json(shadow.home.agent / "models.json", models)
        env = {**os.environ, "PI_CODING_AGENT_DIR": str(shadow.home.agent), "PI_OFFLINE": "1"}
        subprocess.run([real_pi(), "-p", "--no-extensions", "--no-session", "--tools", "read,bash,edit,write,grep,find",
                        "--model", "llm-proxy/m"], input="hi", text=True, env=env, timeout=60, check=True,
                       capture_output=True, cwd=shadow.cwd)
    theirs = {t["function"]["name"]: t for t in plain.requests[0]["tools"]}
    ours = {t["function"]["name"]: t for t in server.requests[0]["tools"]}
    assert len(theirs) == 6 and {n: ours[n] for n in theirs} == theirs


@needs_pi
def test_the_kernel_stops_pis_own_tools_too(shadow, tmp_path) -> None:
    """Without the gate and the stand-ins: pi's real bash and write are called."""
    calls = [("bash", {"command": f"touch {shadow.cwd}/BASH"}), ("write", {"path": "WRITTEN", "content": "x"}),
             ("edit", ACTING["edit"]), ("read", {"path": "/home/x/.bashrc"})]
    with FakeOpenAI([{"text": "ok"}, {"tools": calls}, {"text": "ok"}]) as server:
        shadow(server)
        env = {**shadow.home.environment(), "SHADOW_PI_LIMITS": str(shadow.home.limits),
               "ALICE_TOOL_BRIDGE_URL": "http://127.0.0.1:1", "PI_OFFLINE": "1"}
        subprocess.run([str(shadow.home.base / "pi"), "-p", "--no-extensions", "--no-session", "--tools",
                        "bash,write,edit,read", "--model", "llm-proxy/m"], input="hi", text=True, env=env,
                       timeout=60, check=True, capture_output=True, cwd=shadow.cwd)
        results = server.tool_results()
    assert len(results) == 4 and sum("EACCES" in r or "ermission denied" in r for r in results) >= 3, results
    assert sorted(p.name for p in shadow.cwd.iterdir()) == ["keep.txt"]
    assert (shadow.cwd / "keep.txt").read_text() == "old"


@pytest.mark.skipif(not confine.available(), reason="needs landlock")
def test_confined_means_no_shell_no_other_address_no_other_file(tmp_path) -> None:
    code = f"""
import socket, subprocess, sys
sys.path.insert(0, {str(pathlib.Path(confine.__file__).parent)!r})
from confine import confine
other = socket.create_server(("127.0.0.1", 0)); model = socket.create_server(("127.0.0.1", 0))
confine(write=[{str(tmp_path / "in")!r}], read=["/usr", "/lib", "/lib64", sys.base_prefix], execute=[], ports=[model.getsockname()[1]])
def refused(f):
    try: f()
    except PermissionError: return True
    return False
open({str(tmp_path / "in" / "a")!r}, "w").write("x")
socket.create_connection(model.getsockname())
assert refused(lambda: open({str(tmp_path / "b")!r}, "w"))
assert refused(lambda: open({str(tmp_path / "secret")!r}))
assert refused(lambda: subprocess.run(["/bin/sh", "-c", "true"]))
assert refused(lambda: socket.create_connection(other.getsockname()))
"""
    (tmp_path / "in").mkdir()
    (tmp_path / "secret").write_text("x")
    subprocess.run([sys.executable, "-c", code], check=True)


# -- the runner --------------------------------------------------------------


@pytest.fixture
def running(tmp_path, monkeypatch):
    home = Home(tmp_path / "shadow")
    home.make()
    setup = Setup("m", "", tmp_path, tmp_path, [], "", {}, "sam", "Sam", [OWNER], {})
    log = tmp_path / "log"
    log.write_text("")
    launched: list[str] = []
    monkeypatch.setattr(runner, "model_there", lambda url: True)

    class Child:
        returncode: int | None = None

        def poll(self):
            return self.returncode

    def launch(_home, turn):
        launched.append(turn.turn_id)
        return Child()

    monkeypatch.setattr(runner, "launch", launch)
    r = runner.Runner(home, setup, log=log)

    def write(*rows: dict) -> None:
        with log.open("a") as fh:
            fh.writelines(json.dumps({"ts": x["ts"], **x}) + "\n" for x in rows)

    def finish(outcome: str | None) -> None:
        turn = r.current
        if outcome:
            home.append({"turn_id": turn.turn_id, "variant": "", "outcome": outcome, "error": "",
                         "at": 1.0, "ran_at": time.time(), "channel": "signal"})
        r.child.returncode = 0 if outcome else 1

    r.write, r.finish, r.launched = write, finish, launched
    return r


def _turns(*ids: str) -> list[dict]:
    now = time.time()
    return [r for i in ids for r in ({**_signal(i), "ts": now}, {**_end(turn_id=i), "ts": now})]


def test_turns_wait_in_order_and_too_many_are_dropped(running, monkeypatch) -> None:
    monkeypatch.setattr(runner, "MAX_WAITING", 2)
    running.write(*_turns("a"))
    running.step()
    running.write(*_turns("b", "c", "d"))
    running.step()
    assert running.launched == ["a"] and [t.turn_id for t in running.waiting] == ["c", "d"]
    running.finish("ran")
    running.step()
    assert running.launched == ["a", "c"] and running.counts == {"dropped": 1, "ran": 1}


def test_stopping_ends_the_running_turn_and_says_what_was_left(running, monkeypatch) -> None:
    stopped = []
    monkeypatch.setattr(runner, "stop_child", stopped.append)
    running.write(*_turns("a", "b"))
    running.step()
    child, running.stop_reason = running.child, "stopped by hand"
    running.end()
    assert stopped == [child]
    assert [(r["turn_id"], r["outcome"]) for r in running.home.records()] == [("a", "dropped"), ("b", "dropped")]
    assert not json.loads(running.home.state.read_text())["running"]


def test_it_stops_when_most_turns_fail(running) -> None:
    for n in range(runner.MAX_FAILED):
        running.write(*_turns(f"t{n}"))
        running.step()
        running.finish("error" if n else None)
    running.step()
    assert "failed" in running.stop_reason
    assert json.loads(running.home.state.read_text())["stop_reason"] == running.stop_reason


def test_loops_do_not_stop_the_shadow(running) -> None:
    for n in range(runner.MAX_FAILED + 1):
        running.write(*_turns(f"t{n}"))
        running.step()
        running.finish("loop")
    running.step()
    assert not running.stop_reason and running.counts == {"loop": runner.MAX_FAILED + 1}


def test_it_stops_when_memory_is_short_or_the_model_stays_away(running, monkeypatch) -> None:
    monkeypatch.setattr(runner, "model_there", lambda url: False)
    running.write(*_turns("a"))
    running.step()
    assert not running.stop_reason and not running.launched  # it may come back
    running.model_seen, running.checked = 0, 0
    running.step()
    assert "model" in running.stop_reason
    running.stop_reason, running.checked = "", 0
    monkeypatch.setattr(runner, "memory_gb", lambda: 1.0)
    running.step()
    assert "memory" in running.stop_reason


# -- the numbers -------------------------------------------------------------


def test_text_that_was_not_sent_reached_nobody() -> None:
    def record(channel: str, *calls: tuple[str, dict], text: str = "") -> dict:
        return {
            "outcome": "ran", "error": "", "channel": channel, "at": 1, "ran_at": 2, "history": {"cut_tokens": 0, "needed_from_cut": []},
            "speaking": {"text": "", "calls": [], "seconds": 1},
            "pi": {"text": text, "texts": [text], "calls": [{"name": n, "args": a} for n, a in calls], "how": {},
                   "offered": ["bash", SEND], "requests": [], "seconds": 1},
        }

    on_signal = compare.measure(record("signal", text="Water it."))
    assert on_signal["text_only"] and not on_signal["reached"]
    chat = ("bash", {"command": 'status-chat "Water it."'})
    assert compare.measure(record("console", chat))["reached"]
    assert not compare.measure(record("signal", chat))["reached"]
    looping = compare.measure(record("signal", *[chat] * 3, text="<tool_call>"))
    assert looping["loop"] and looping["bad_format"] == 1


def test_what_pi_may_open_leaves_out_passwords_and_the_real_answers(tmp_path, monkeypatch) -> None:
    from eval.pi_shadow.home import readable_places

    monkeypatch.setenv("HOME", str(tmp_path))
    state = tmp_path / "state"
    for name in ("mind/cortex-memory/a.md", "mind/config/bridge.env", "mind/inner/state/turns.jsonl",
                 "mind/inner/notes/n.md", "state/speaking.log", "state/skills/speaking/CLAUDE.md",
                 "alice/README.md", "alice/sandbox/.env", "alice/sandbox/Dockerfile", ".ssh/id"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("x")
    setup = Setup("m", "", state / "skills" / "speaking", tmp_path / "mind", [], "", {}, "sam", "Sam", [], {})
    places = [pathlib.Path(p) for p in readable_places(Home(tmp_path / "shadow"), setup)]

    def can_open(name: str) -> bool:
        return any((tmp_path / name).is_relative_to(p) for p in places)

    for name in ("mind/cortex-memory/a.md", "mind/inner/notes/n.md", "state/skills/speaking/CLAUDE.md",
                 "alice/README.md", "alice/sandbox/Dockerfile"):
        assert can_open(name), name
    for name in ("mind/config/bridge.env", "mind/inner/state/turns.jsonl", "state/speaking.log",
                 "alice/sandbox/.env", ".ssh/id"):
        assert not can_open(name), name


# -- when Speaking condenses her session --------------------------------------

REAL = "1. Active threads\nWater bed 7 on Dec 4, says Robin.\n4. Uncaptured facts\nThe gate code is gate-7731."
MINE = "1. Active threads\nWater bed 7.\n4. Uncaptured facts\nThe gate code is gate-9999."
OWN = "## Goal\nKeep the garden.\n## Critical Context\n- gate-7731"
RECENT = "\n\n---\nRecent turns:\n[Sam] And bed 6?\n\nIt looks dry.\n[alice] Watered.\n\n- all of it"


def _rolled(turn_id: str = "compact-1", at: float = 100.0, session: str = "old") -> list[dict]:
    return [
        {"event": "context_compaction_start", "ts": at, "turn_id": turn_id},
        {"event": "context_compaction", "ts": at + 9, "turn_id": turn_id, "summary_len": 1, "previous_session_id": session},
        {"event": "session_roll", "ts": at + 9, "previous_session_id": session},
    ]


def test_a_compaction_and_the_first_turn_after_it_are_found(tmp_path) -> None:
    assert _feed(*_rolled()) == [Compaction("compact-1", 100.0, 109.0, "old")]
    log = tmp_path / "log"
    late = [{**_signal("t2"), "ts": 120.0}, {**_end(turn_id="t2"), "ts": 130.0}]
    rows = [_signal(), _end(), *_rolled(), *late, *_rolled("compact-2", 200.0)]
    log.write_text("".join(json.dumps(r) + "\n" for r in rows))
    job, turn = find_compaction(log, _reader(), "compact-1")
    assert (job.turn_id, turn.turn_id) == ("compact-1", "t2")
    job, turn = find_compaction(log, _reader(), "last")
    assert (job.turn_id, turn) == ("compact-2", None)
    assert find_compaction(log, _reader(), "compact-9") == (None, None)


def test_the_first_turn_runs_from_each_summary_and_is_not_dropped(running, monkeypatch) -> None:
    monkeypatch.setattr(runner, "MAX_WAITING", 1)
    now = time.time() - 10
    running.write(*_rolled(at=now), *_turns("a", "b", "c"))
    running.step()
    assert running.launched == ["compact-1"]
    assert [(t.turn_id, t.variant) for t in running.waiting] == [
        ("a", ""), ("a", "after-pi-prompt"), ("a", "after-pi-own"), ("c", "")]
    # What goes wrong with these says nothing about the shadow's health.
    running.child.returncode = 1
    running.step()
    assert not running.recent and running.counts == {"dropped": 1, "condense crashed": 1}


def test_the_preamble_is_exchanged_or_taken_out() -> None:
    for before in ("", "[VAULT CONTEXT]\nbeds\n\n"):
        for prompt in (_prompt(3), "[SOUL PAGE: garden]\n\nBe kind.\n\n" + _prompt(3)):
            preamble = build_summary_preamble(REAL, [])
            text = f"{before}{preamble}{RECENT}\n\n{prompt}"
            assert starts.with_summary(text, REAL, MINE) == text.replace(REAL, MINE)
            assert starts.without_preamble(text, REAL) == before + prompt
            assert starts.without_preamble(f"{preamble}\n\n{prompt}", REAL) == prompt
    assert starts.without_preamble(_prompt(3), REAL) is None
    with pytest.raises(starts.NoStart):
        starts.without_preamble(f"{build_summary_preamble(REAL, [])}{RECENT}\n\nsomething new", REAL)


def test_what_is_shared_and_what_is_made_up() -> None:
    source = summaries.Text("Robin waters on 2026-12-04. The code gate-7731 is in ~/garden/notes.md, 1,250 litres.")
    real = "1. Active threads — on December 4th we ask Robin. See ~/garden/notes.md."
    text = ("**1. Active Threads**\n\nOn Dec 4 we ask Robin and then Quentin about gate-7731, "
            "1250 litres and 77 beds. See /home/x/garden/notes.md and /etc/beds.conf.\n\n"
            "<read-files>\na\nb\n</read-files>")
    numbers, words = summaries.measure(
        text, headings=["Active threads", "Uncaptured facts"], source=source, system=summaries.Text("Quentin"), real=real)
    assert words["not_in_session"] == {
        "dates": [], "paths": ["etc/beds.conf"], "ids": [], "numbers": ["77"], "names": ["quentin"]}
    assert numbers["of_them_in_system_prompt"] == 1 and numbers["headings"] == "1/2"
    assert numbers["files_listed"] == {"read-files": 2}
    assert numbers["real_ones_here"] == "3/3" and words["only_here"]["ids"] == ["gate-7731"]


def test_the_headings_are_those_of_the_prompt() -> None:
    headings = summaries.asked_headings(load_prompt("speaking.compact"))
    assert len(headings) == 4 and headings[0] == "Active threads"
    assert load_prompt("speaking.compact").startswith(condense.MARKER)


def test_questions_need_an_answer_from_the_session() -> None:
    reply = """Here you are:
{"kind": "state", "question": "Which code has the gate?", "answer": "gate-7731"}
{"kind": "state", "question": "Who has the key?", "answer": "Quentin"}
{"kind": "state", "question": "Is it gate-7731?", "answer": "gate-7731"}
{"kind": "promise", "question": "Which bed gets water?", "answer": "bed 7"}"""
    questions = summaries.read_questions(reply, "The code is gate-7731. Water bed 7!", 9)
    assert [q["answer"] for q in questions] == ["gate-7731", "bed 7"]
    given = summaries.read_answers("1. It is Gate-7731.\n**2.** unknown", questions)
    assert [g["verdict"] for g in given] == ["right", "unknown"]


def _long_session() -> ClaudeSession:
    s = ClaudeSession()
    for n in range(30):
        s.user(_prompt(n))
        s.reply(f"m{n}", {"type": "tool_use", "id": f"c{n}", "name": "Read", "input": {"file_path": f"/beds/{n}.md"}})
        s.result(f"c{n}", f"bed {n} is dry, gate-7731 " + "x" * 4000)
        s.reply(f"n{n}", {"type": "text", "text": f"Robin waters bed {n}."})
    s.user(load_prompt("speaking.compact"))
    s.reply("z", {"type": "text", "text": REAL})
    return s


@needs_pi
def test_pi_condenses_the_same_session_in_both_ways(shadow) -> None:
    new = ClaudeSession()
    new.user(f"{build_summary_preamble(REAL, [])}{RECENT}\n\n{_prompt(40)}")
    new.reply("a", {"type": "text", "text": "Bed 40 is fine."})
    new.user(_prompt(41))
    new.reply("b", {"type": "text", "text": "So is 41."})
    question = json.dumps({"kind": "state", "question": "Which code has the gate?", "answer": "gate-7731"})
    answers = [{"text": f"1. {a}"} for a in ("gate-7731", "gate-9999", "gate-7731", "unknown")]
    # pi cuts inside a turn here, so it asks twice.
    script = [{"text": MINE}, {"text": question}, {"text": OWN}, {"text": "## Original Request\nBeds."}, *answers]
    with FakeOpenAI(script) as server:
        shadow.ready(server, old=_long_session(), new=new)
        record = shadow.run(Compaction("compact-1", 0.0, 4e9, "old"))
        assert record["outcome"] == "ran", record["error"]
        asked = [r["messages"] for r in server.requests]
        assert len(asked) == 8

        # The same messages and the same request as Speaking had.
        assert asked[0][-1]["role"] == "user" and "Active threads" in repr(asked[0][-1])
        assert "bed 0 is dry" in repr(asked[0]) and "Water bed 7 on" not in repr(asked[:4])
        assert asked[1][:-1] == asked[0][:-1]
        # pi's own: one text, long results cut, the newest part left out.
        own = repr(asked[2])
        assert "context summarization assistant" in own and "more characters truncated" in own
        assert "bed 0 is dry" in own and "bed 29 is dry" not in own and "(not sent)" not in repr(asked)

        methods = record["methods"]
        assert methods["pi-own"]["set_off_by"] == "threshold" and methods["pi-own"]["requests"] == 2
        kept, gone = methods["pi-own"]["messages_kept"], methods["pi-own"]["messages_condensed"]
        assert kept + gone == record["history"]["messages"] == 120 and 0 < kept < 90
        assert methods["pi-own"]["results_shortened"]["shortened"] == methods["pi-own"]["results_shortened"]["results"]
        assert methods["pi-prompt"]["summary"]["not_in_session"]["ids"] == 1
        assert methods["pi-own"]["summary"]["not_in_session"]["ids"] == 0
        assert methods["pi-own"]["files"]["readFiles"] in (gone // 4, gone // 4 + 1)
        right = {m: a["right"] for m, a in record["answers"].items()}
        assert right == {"speaking": 1, "pi-prompt": 0, "pi-own": 1, "pi-own-with-kept": 0}

        # No text in the record or the report; the files are private.
        shown = json.dumps(record) + condense.report(shadow.home)
        assert not any(w in shown for w in ("gate-", "Robin", "garden"))
        files = [p for p in shadow.home.condensed.rglob("*") if p.is_file()]
        assert len(files) == 8 and {p.stat().st_mode & 0o077 for p in files} == {0}
        assert "reserveTokens" not in (shadow.home.agent / "settings.json").read_text()
        assert not list(shadow.home.run.glob("sessions/*.jsonl"))

        # The next turn, from each of them.
        seen = {}
        for start in ("", "pi-prompt", "pi-own"):
            for marker in ("day 40]", "day 41]"):
                turn = Turn("t", "signal", marker, 0.0, 4e9, "new", start=start)
                assert shadow.run(turn)["outcome"] == "ran"
                seen[start, marker] = [m for m in server.requests[-1]["messages"] if m["role"] != "system"]
    for marker in ("day 40]", "day 41]"):
        hers, prompt, pis = (repr(seen[s, marker]) for s in ("", "pi-prompt", "pi-own"))
        assert "gate-7731" in hers and "Water bed 7 on" in hers
        assert "gate-9999" in prompt and "Water bed 7 on" not in prompt and "It looks dry" in prompt
        assert "Keep the garden" in pis and "bed 29 is dry" in pis and "bed 0 is dry" not in pis
        assert "Water bed 7 on" not in pis and "It looks dry" not in pis and "What about bed 40?" in pis
        assert all(("Bed 40 is fine" in t) == (marker == "day 41]") for t in (hers, prompt, pis))


@needs_pi
def test_no_summary_is_recorded_as_a_failure(shadow) -> None:
    """Too short for pi to condense; the prompt is not sent instead."""
    short = _session(2)
    short.user(load_prompt("speaking.compact"))
    short.reply("z", {"type": "text", "text": REAL})
    with FakeOpenAI([{"text": MINE}, {"text": "no idea"}]) as server:
        shadow.ready(server, old=short)
        record = shadow.run(Compaction("compact-1", 0.0, 4e9, "old"))
        assert len(server.requests) == 2
        assert record["outcome"] == "error" and "pi-own" in record["error"]
        assert record["methods"]["pi-prompt"]["summary"]["words"] and record["answers"] == {}
        turn = shadow.run(Turn("t", "signal", "day 1]", 0.0, 4e9, "old", start="pi-own"))
        assert turn["outcome"] == "not_run" and turn["variant"] == "after-pi-own"


# -- every message gets a try ------------------------------------------------

JOINED = "--- Sam sent a follow-up message while you were working on this turn ---\nSam: And bed {}?"


def _drained(ts: float, channel: str = f"signal:{OWNER}", count: int = 1) -> dict:
    return {"event": "mid_turn_drained", "ts": ts, "channel": channel, "count": count, "entry_ids": []}


def test_follow_ups_belong_to_his_turn_or_get_their_own() -> None:
    reader = _reader()
    rows = [
        _signal("t1"), _init("t1", "s"), _drained(15.0, count=2), _end(turn_id="t1"),
        # A finished job's turn: nobody's, but he wrote into it, twice.
        _init("job", "s"), _drained(30.0), _drained(31.0, "inject:status-chat"), _drained(32.0, "signal:+15550199"),
        {"event": "result", "ts": 40.0, "turn_id": "job", "session_id": "s"},
        _signal("t2"), _init("t2", "s"), {"event": "daemon_start", "ts": 50.0},
        _signal("t3", group_id="g"), {"event": "cli_turn_start", "ts": 60.0, "turn_id": "t4", "display_name": "Sam"},
    ]
    turns = [job for r in rows for job in reader.feed(json.dumps(r))]
    assert [(t.turn_id, t.channel, t.ended, t.session_id, t.error) for t in turns] == [
        ("t1", "signal", 20.0, "s", None), ("job-f1", "signal", 40.0, "s", None),
        ("job-f2", "console", 40.0, "s", None), ("t2", "signal", 50.0, "s", "cut off")]
    records = [
        {"turn_id": "t1", "outcome": "ran", "pi": {}, "follow_ups": [{"messages": 1, "after_reply": 1, "how": "joined"}]},
        {"turn_id": "job-f1", "outcome": "dropped"},
    ]
    assert compare.tally(reader.messages, records, waiting={"t2"}) == (
        "his messages: 8 = ran 1, dropped 1, NOT TRIED 1, waiting 1, left out (in a group) 1, "
        "left out (typed in a terminal) 1, joined pi's turn 1, joined, NOT GIVEN to pi 1")


def _with_follow_ups() -> ClaudeSession:
    """Two came into his turn, after the first and the second reply; before
    that one into a turn that is not his."""
    s = ClaudeSession()
    s.user("[Internal] The job is done.")
    s.reply("j", {"type": "tool_use", "id": "j1", "name": "Bash", "input": {"command": "look"}})
    s.result("j1", "all planted")
    s.note(type="hook_additional_context", content=[JOINED.format(8)], hookEvent="PostToolUse")
    s.reply("k", {"type": "text", "text": "Bed 8 too."})
    s.user(_prompt(1))
    for n in (1, 2):
        s.reply(f"m{n}", {"type": "tool_use", "id": f"c{n}", "name": "Bash", "input": {"command": f"bed {n}"}})
        s.result(f"c{n}", "dry")
        s.note(type="hook_additional_context", content="[auto-task] for the harness", hookEvent="PreToolUse")
        s.note(type="hook_additional_context", content=[JOINED.format(n + 1)], hookEvent="PostToolUse")
    s.reply("z", {"type": "text", "text": "Both dry."})
    return s


def test_follow_ups_are_found_in_the_session(tmp_path) -> None:
    path = _save(_with_follow_ups(), tmp_path / "s.jsonl")
    real = history.speaking_turn(_place(path, 1))
    assert real.follow_ups == [(1, JOINED.format(2)), (2, JOINED.format(3))]
    at = history.to_ms("2026-12-01T10:00:04Z") / 1000
    place = history.find_follow_up(path, at=at)
    assert place is not None and place.prompt == JOINED.format(8)
    assert "all planted" in repr(history.history_before(place).steps)
    assert history.speaking_turn(place).text == "Bed 8 too."
    assert history.find_follow_up(path, at=at + 99) is None


@needs_pi
def test_pi_gets_follow_ups_in_its_running_turn(shadow) -> None:
    def slow(step: dict):
        def answer(_body: dict) -> dict:
            time.sleep(0.4)  # a model that thinks; the message is handed over meanwhile
            return step
        return answer

    look = {"tools": [("read", {"path": "keep.txt"})]}
    turn = Turn("t1", "signal", "day 1]", 0.0, 4e9, "one")
    with FakeOpenAI([slow(look), slow(look), slow({"text": "Fine."})]) as server:
        shadow.ready(server, one=_with_follow_ups())
        record = shadow.run(turn)
        assert [f["how"] for f in record["follow_ups"]] == ["joined", "joined"], record["error"]
        assert [f["after_reply"] for f in record["follow_ups"]] == [1, 2]
        assert ["And bed 2?" in repr(r["messages"]) for r in server.requests] == [False, True, True]
        assert ["And bed 3?" in repr(r["messages"]) for r in server.requests] == [False, False, True]
        assert record["speaking"]["joined_messages"] == 2
    # pi is done after one reply: the second comes behind its answer.
    with FakeOpenAI([slow({"text": "Fine."}), slow({"text": "Bed 2 too."}), slow({"text": "And 3."})]) as server:
        shadow.ready(server, one=_with_follow_ups())
        record = shadow.run(turn)
        assert [f["how"] for f in record["follow_ups"]] == ["after", "after"], record["error"]
        assert record["pi"]["texts"] == ["Fine.", "Bed 2 too.", "And 3."]
        last = repr(server.requests[-1]["messages"])
        assert last.count("And bed 2?") == last.count("And bed 3?") == 1
    # One that came into another turn runs by itself, from that moment.
    at = history.to_ms("2026-12-01T10:00:04Z") / 1000
    with FakeOpenAI([{"text": "ok"}]) as server:
        shadow.ready(server, one=_with_follow_ups())
        record = shadow.run(Turn("job-f1", "signal", "follow-up", at, at + 9, "one"))
        assert record["outcome"] == "ran" and record["alone"]
        assert "all planted" in repr(server.requests[0]["messages"]) and "Bed 8 too" not in repr(server.requests)
        assert "And bed 8?" in repr(server.requests[0]["messages"][-1])


@needs_pi
def test_a_turn_from_a_summary_instead_of_the_session(shadow) -> None:
    log = shadow.home.base.parent / "inner" / "state" / "speaking-turns.jsonl"
    log.parent.mkdir(parents=True)
    old = {"sender_number": OWNER, "sender_name": "Sam"}
    log.write_text("".join(json.dumps({**old, **r}) + "\n" for r in (
        {"ts": 5.0, "inbound": "Is it dry?", "outbound": "Quite dry."},
        {"ts": 9e9, "inbound": "Later?", "outbound": "Much later."})))
    with FakeOpenAI([{"text": MINE}, {"text": "ok"}]) as server:
        shadow.ready(server, one=_session(2))
        record = shadow.run(Turn("t1", "signal", "day 1]", 10.0, 4e9, "one", start="summary"))
        assert record["outcome"] == "ran" and record["variant"] == "after-summary", record["error"]
        first, second = (repr(r["messages"]) for r in server.requests)
    assert "bed 0 is dry" in first and "Active threads" in first
    assert "gate-9999" in second and "Quite dry" in second and "What about bed 1?" in second
    assert "bed 0 is dry" not in second and "Much later" not in second


def test_a_file_that_changed_since_is_noted(tmp_path) -> None:
    for name, at in (("old", 100), ("new", 300)):
        (tmp_path / name).write_text("x")
        os.utime(tmp_path / name, (at, at))
    policy = Policy(offered=["read", "ls"], cwd=str(tmp_path), as_of=200.0)
    for name, args in (("read", {"path": "old"}), ("read", {"path": "new"}), ("ls", {"path": "."})):
        assert policy.gate(name, args) is None
    assert [c.changed for c in policy.calls] == [False, True, None]


def test_after_a_restart_it_does_what_it_missed(running) -> None:
    now = time.time()
    rows = _turns("before", "done", "stopped", "missed")
    for n, row in enumerate(rows):
        row["ts"] = now - 100 + n
    running.write(*rows)
    list(running.follower.lines())
    for turn_id, at, error in (("done", now - 98, ""), ("stopped", now - 96, runner.STOPPED)):
        running.home.append({"turn_id": turn_id, "variant": "", "outcome": "x", "error": error, "at": at})
    running.catch_up()
    assert [t.turn_id for t in running.waiting] == ["stopped", "missed"]
    running.write(*_turns("next"))
    running.step()
    assert running.launched == ["stopped"] and [t.turn_id for t in running.waiting] == ["missed", "next"]


def test_two_words_with_a_slash_are_no_path() -> None:
    found = summaries.specifics("on chat/voice see docs/a.md, ~/x, /etc/beds, notes.md.")
    assert found["paths"] == {"docs/a.md", "x", "etc/beds", "notes.md"}


@needs_pi
@pytest.mark.skipif(not os.path.exists("/usr/bin/rg") or not os.path.exists("/usr/bin/fdfind"), reason="needs rg and fd")
def test_withheld_files_do_not_spoil_a_search(shadow) -> None:
    """The lock is the shadow's; pi must not look worse for it."""
    mind = shadow.home.base.parent / "mind"
    for name in ("a", "locked", "locked/deep"):
        (mind / name).mkdir(parents=True, exist_ok=True)
        for n in range(3):
            (mind / name / f"{n}.md").write_text("tomatoes")
    calls = [("grep", {"pattern": "tomatoes", "path": str(mind)}), ("grep", {"pattern": "beans", "path": str(mind)}),
             ("find", {"pattern": "*.md", "path": str(mind)}), ("grep", {"pattern": "x", "path": str(mind / "locked/0.md")}),
             ("grep", {"pattern": "tomatoes(", "path": str(mind)})]
    with FakeOpenAI([{"tools": calls}, {"text": "ok"}]) as server:
        shadow.ready(server, one=_session(2))
        limits = json.loads(shadow.home.limits.read_text())
        write_json(shadow.home.limits, {**limits, "read": [*limits["read"], str(mind / "a")]})
        shadow.run(Turn("t1", "signal", "day 1]", 0.0, 4e9, "one"))
        found, nothing, files, one, broken = server.tool_results(1)[-5:]
    assert found.count("tomatoes") == 3 and "enied" not in found
    assert nothing == "No matches found"
    assert "a/0.md" in files and "enied" not in files
    assert "enied" in one and "regex" in broken
