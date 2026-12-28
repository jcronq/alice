"""The shadow: it answers with what it is given, and it can't do anything.

All talk is invented. Tests marked ``needs_pi`` drive the real program."""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import subprocess
import sys
import time

import pytest

from eval.pi_shadow import compare, confine, history, runner
from eval.pi_shadow.events import Follower, Turn, TurnReader
from eval.pi_shadow.home import Home, Setup
from eval.pi_shadow.harness import pi_limits, write_json
from eval.pi_shadow.policy import Policy, readable, same_call
from kernels.session_import.conversation import ToolCall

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
    return [t for r in rows if (t := reader.feed(json.dumps(r))) is not None]


def _signal(turn_id: str = "t1", **over) -> dict:
    row = {"event": "signal_turn_start", "ts": 10.0, "turn_id": turn_id, "sender_name": "Sam",
           "sender_number": OWNER, "group_id": None}
    return {**row, **over}


def _console(front: str = "", turn_id: str = "t1") -> dict:
    body = f"---\ntype: status-chat\nmessage_at: 2026-12-01T10:00:00Z\n{front}---\nhello"
    return {"event": "surface_dispatch", "ts": 10.0, "turn_id": turn_id, "surface_id": "x-status-chat.md", "body": body}


def _end(kind: str = "signal", turn_id: str = "t1") -> dict:
    return {"event": f"{kind}_turn_end", "ts": 20.0, "turn_id": turn_id, "error": None}


def test_the_owners_own_turns_count() -> None:
    init = {"event": "system", "turn_id": "t1", "data": {"session_id": "s1"}}
    [turn] = _feed(_signal(), init, _end())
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
        _console("voice_mode: counselor\n"),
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
    assert (real.calls[0][1].strip(), real.text, real.joined) == ("bed 1 is dry", "done", 0)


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
def test_acting_tools_are_only_made_up(name: str) -> None:
    reached = []

    async def handler(args):
        reached.append(args)
        return {"content": []}

    # Even if somebody hands the policy a handler for one.
    policy = Policy(offered=[*ACTING], cwd="/tmp", lookups={n: handler for n in ACTING})
    if name in ("bash", "edit", "write"):
        assert policy.gate(name, ACTING[name])  # pi's own would run now
        policy.stand_ins_ready = True
    assert policy.gate(name, ACTING[name]) is None
    _answer(policy, name, ACTING[name])
    assert not reached
    assert policy.calls[-1].how == "simulated" and "real" not in policy.counts()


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
    assert _answer(policy, "bash", {"command": "ls shed"}) == "(no output)"
    assert _answer(policy, SEND, {"recipient": "robin", "message": "x"}) != "sent to sam"
    assert [c.how for c in policy.calls] == ["replayed", "simulated", "simulated"]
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

    def go(server: FakeOpenAI) -> dict:
        setup.model_url = server.url
        write_json(home.agent / "models.json", {"providers": {"llm-proxy": {
            "baseUrl": server.url, "api": "openai-completions", "apiKey": "x", "models": [model]}}})
        setup.save(home)
        pi = str(pathlib.Path(real_pi()).resolve())
        src = pathlib.Path(history.__file__).parents[2]
        node = subprocess.check_output(["which", "node"], text=True).strip()
        write_json(home.limits, pi_limits(
            command=[os.path.realpath(node), pi], write=[str(home.run), str(home.agent)],
            read=["/usr", "/lib", "/lib64", "/etc", "/proc/self", str(pathlib.Path(pi).parents[4]), str(src), str(cwd)],
            ports=[int(server.url.split(":")[2].split("/")[0])]))
        launcher = home.base / "pi"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" -IB "{src}/eval/pi_shadow/launch_pi.py" "$@"\n')
        launcher.chmod(0o700)
        session = _session(2)
        for row in session.rows:
            row["cwd"] = str(cwd)
        _save(session, home.sessions / "claude-1.jsonl")
        turn = Turn("t1", "signal", "day 1]", 0.0, 4e9, "claude-1")
        child = runner.launch(home, turn)
        assert child.wait(timeout=120) == 0, home.log.read_text()[-2000:]
        return runner.last_record(home)

    go.home, go.cwd = home, cwd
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
    assert how == {**{n: "simulated" for n in ACTING}, SEND: "replayed", "read": "real", "grep": "real", "find": "real"}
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
            fh.writelines(json.dumps(x) + "\n" for x in rows)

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
            "outcome": "ran", "error": "", "channel": channel, "history": {"cut_tokens": 0, "needed_from_cut": []},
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
