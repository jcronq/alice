"""Only one of her talks: a fork tells the main session, and that one tells people.

The real daemon with a model that does as it is told. Signal and the household are made up."""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from alice_speaking import only_informs, session_fork, signal_group, soul
from alice_speaking.call_answer import CallAnswer
from alice_speaking.internal import SurfaceEvent
from alice_speaking.internal.bg_command import BackgroundCommand
from alice_speaking.only_informs import Tell
from alice_speaking.outbound_privacy import OutboundRefused
from alice_speaking.pipeline import outbox as outbox_module
from alice_speaking.transports import ChannelRef
from prompts import load as load_prompt
from status_site import cli
from tests.house import GROUP, OWNER
from tests.test_session_fork import ROBIN, Told, job, running, tries, until

TWELVE = "Counted.\nTELL Robin [soon]: There are twelve boats"


@pytest.fixture
def told(cfg, monkeypatch, tmp_path):
    return lambda **kw: Told(cfg, monkeypatch, tmp_path, **kw)


async def through(t, *events, turns: int = 1) -> None:
    """The work is done, and the main session has dealt with what came of it."""
    async with running(t.home) as d:
        for e in events:
            d._queue.put_nowait(e)
        await until(lambda: len(t.main) >= turns and not list(d.forks.folder.glob("fork-*")))


# -- the exits -------------------------------------------------------------------


@pytest.mark.parametrize("command", [
    "status-chat 'it is ready'", "cd /tmp && ~/alice/bin/status-chat --thread sam hi", "status-chat --react 👍",
    "FOO=1 status-chat hi", "status-reply bug-1 done", "notify robin 'it is ready'", "echo hi | notify robin",
    "if true; then notify robin hi; fi", "signal-cli -a +15555550100 send -m hi +15555550101",
    "signal-cli -a +1 sendReaction -e x +15555550101",
    "curl -s http://127.0.0.1:8080/api/v1/rpc -d '{\"jsonrpc\":\"2.0\",\"method\":\"send\"}'",
    "curl -d \"{\\\"method\\\": \\\"sendReaction\\\"}\" localhost:8080/api/v1/rpc", "gog gmail send --to a@b.c",
    "gh pr comment 12 --body hi", "gh issue comment 3 -b hi", "gh api repos/a/b/issues/3/comments -f body=hi",
    "echo '{}' >> ~/alice-mind/inner/status/.chat.jsonl",
])
def test_a_command_that_ends_at_a_person(command) -> None:
    assert only_informs.exit_of("Bash", {"command": command})


@pytest.mark.parametrize("command", [
    "grep -rn status-chat src", "git log --grep notify", "cat bin/status-chat", "gh pr merge 12 --admin", "gh pr view 12 --comments",
    "gh pr create --title x --body y", "status-review add boats --title x", "gh api repos/a/b/issues/3/comments",
    "curl -s localhost:8080/api/v1/rpc -d '{\"method\":\"version\"}'", "tail ~/alice-mind/inner/status/.chat.jsonl",
    "uv run pytest tests/test_notify.py", "git push origin feat/x",
])
def test_a_command_that_does_not(command) -> None:
    assert only_informs.exit_of("Bash", {"command": command}) == ""


def test_a_script_that_sends_is_read_before_it_runs(tmp_path) -> None:
    (tmp_path / "tell.sh").write_text("#!/bin/sh\nnotify robin hi\n")
    assert only_informs.exit_of("Bash", {"command": f"bash {tmp_path}/tell.sh"})


@pytest.mark.parametrize("tool, given", [
    ("mcp__alice__call_person", {"person": "robin", "opening": "hi"}), ("mcp__alice__conversation_audio", {}),
    ("mcp__alice__answer_in_chat", {"text": "hi"}), ("PushNotification", {}),
    ("Write", {"file_path": "/m/inner/status/threads/bug-1.jsonl"}), ("mcp__alice__write_file", {"path": "/m/inner/status/.chat-sam.jsonl"}),
    ("mcp__alice__request_host_claude", {"task": "run: notify robin hi"}),
    ("mcp__alice__send_book", {"id": "b1"}), ("mcp__alice__add_film_or_series", {"id": "f1"}),
])
def test_a_tool_that_ends_at_a_person(tool, given) -> None:
    assert only_informs.exit_of(tool, given)
    assert not only_informs.exit_of("Read", {"file_path": "/m/inner/status/.chat.jsonl"})


def test_a_fork_reaches_nobody_and_the_session_may(told) -> None:
    t = told()
    sam = ChannelRef("signal", f"group:{GROUP}", durable=True)
    refused: list[str] = []

    async def fork(view, _prompt) -> None:
        for to in ("__SELF__", ROBIN, sam):
            refused.append(await t.send(view, f"boats {to}", to))
        with pytest.raises(OutboundRefused):
            await view._react("👍")
        with pytest.raises(OutboundRefused):              # past send_message, also what needs no check
            await view._dispatch_outbound(ROBIN, "boats", cleared="fixed text", bypass_quiet=True)
        ok, why = await view._place_call("robin", "It is me", False)
        refused.extend([why, view._answer_in_chat("hi"), (await view._conversation_audio(op="play"))["error"]])
        assert not ok
        for command in ("status-chat 'The boats are in'", "notify robin hi"):
            refused.append(await tries(view, command=command))
            assert await tries(t.d, command=command) == ""
        assert await tries(view, command="ls") == ""

    async def go() -> None:
        t.on_fork = fork
        await through(t, job())

    asyncio.run(go())
    assert len(refused) == 8 and all("only your main session talks to people" in r for r in refused), refused
    assert t.home.signal.sent == []
    # Nothing of it is lost: she gets all it wanted to say.
    for words in ("boats __SELF__", f"to group:{GROUP}: ", "It is me", "The boats are in", "notify robin hi"):
        assert words in t.main[0]
    assert {e["what"] for e in t.home.events("session_fork_not_sent")} >= {"a message", "a reaction", "a call"}


def test_what_a_fork_starts_reaches_nobody_either(told, tmp_path) -> None:
    t = told()
    d = t.d

    async def go() -> None:
        view = session_fork.beside(d, session_fork.Fork("fork-1", job()), ("session-1", "entry-1"))
        assert view._marked == {"ALICE_FORK": "fork-1"} and d._marked == {}
        run = await BackgroundCommand.start("echo $ALICE_FORK", log_path=tmp_path / "a" / "x.log", cwd=None, timeout=20, env=view._marked)
        await run.wait()
        assert run.output_tail() == "fork-1"
        gate = view._job_of_a_fork_gate
        said = await gate({"tool_name": "Bash", "tool_input": {"command": "status-chat hi"}}, None, None)
        assert "into your report" in said["hookSpecificOutput"]["permissionDecisionReason"]
        assert await gate({"tool_name": "Bash", "tool_input": {"command": "ls"}}, None, None) == {}

    asyncio.run(go())


def test_a_worker_of_a_fork_is_marked_and_gated(told, monkeypatch) -> None:
    t, specs = told(), []

    class Kernel:
        def __init__(self, *_a, **_k) -> None: ...

        async def run(self, _prompt, spec, **_kw):
            specs.append(spec)
            raise RuntimeError("enough")

    monkeypatch.setattr("alice_speaking.daemon.make_kernel", lambda *_a, **_k: Kernel())

    async def go() -> None:
        view = session_fork.beside(t.d, session_fork.Fork("fork-1", job()), ("session-1", "entry-1"))
        for who in (view, t.d):
            await who._dispatch_subagent("look", "look at it")
            await until(lambda: not t.d._subagent_tasks)

    asyncio.run(go())
    forks, hers = specs
    assert forks.env == {"ALICE_FORK": "fork-1"} and not hers.env
    gates = [[h.__name__ for m in (s.hooks or {}).get("PreToolUse", ()) for h in m.hooks] for s in specs]
    assert "_job_of_a_fork_gate" in gates[0] and "_job_of_a_fork_gate" not in gates[1]


def test_our_commands_refuse_by_themselves(monkeypatch, tmp_path, capsys) -> None:
    monkeypatch.setenv("STATUS_DIR", str(tmp_path / "status"))
    monkeypatch.setenv("ALICE_FORK", "fork-1")
    assert cli.main_chat(["hi"]) == cli.main_chat(["--react", "👍"]) == cli.main(["bug-1", "hi"]) == 3
    assert "Only the main session talks" in capsys.readouterr().err and not (tmp_path / "status").exists()
    page = tmp_path / "page.txt"
    page.write_text("The boats")
    assert cli.main_review(["add", "boats", "--title", "The boats", "--summary", "All the boats in the harbour, counted one by one.",
                            "--ask", "Are these all?", "--approve-does", "Nothing more is counted.", "--file", str(page)]) == 0
    assert "nobody has been told" in capsys.readouterr().out and not (tmp_path / "status" / ".chat.jsonl").exists()
    monkeypatch.delenv("ALICE_FORK")
    assert cli.main_chat(["hi"]) == 0
    assert cli.FORK_ENV == only_informs.FORK_ENV


# -- what it hands over -------------------------------------------------------------


def test_what_should_be_said_is_read_from_the_end_of_the_record() -> None:
    words, tell = only_informs.read(
        "Merged it.\n\n**TELL Robin [now]:** The boats are in.\nAll twelve.\n- TELL sam lee [Later]: Bring oars.\nTELL x [soon]:  ")
    assert words == "Merged it."
    assert tell == [Tell("Robin", "The boats are in.\nAll twelve.", "now"), Tell("sam lee", "Bring oars.", "later")]
    assert only_informs.read("I will TELL nobody [now]: no") == ("I will TELL nobody [now]: no", [])


def test_she_says_it_where_it_was_asked_for_and_once(told, monkeypatch) -> None:
    """Also at night: whoever asked is waiting for it, as with the turn of the job itself."""
    monkeypatch.setattr(outbox_module, "is_quiet_hours", lambda *_a, **_k: True)
    t = told()
    t.words = TWELVE
    kinds = []

    async def main(view, _prompt) -> None:
        kinds.append((view._current_turn_kind, view._current_reply_channel))
        assert await t.send(view, "Twelve boats!", "__SELF__") == "sent"

    async def go() -> None:
        t.on_main = main
        await through(t, job())
        assert t.d._current_turn_kind is None and t.d._current_reply_channel is None
        async with running(t.home):
            await t.home.message("hi")

    asyncio.run(go())
    assert kinds[0] == ("signal", ROBIN) and t.home.signal.sent[0] == (OWNER, "Twelve boats!")
    assert 'to Robin (soon): "There are twelve boats"' in t.main[0] and "TELL" not in t.main[0]
    assert "twelve boats" not in t.main[1]


@pytest.mark.parametrize("line, when", [
    ("TELL Robin now: Twelve boats: all in", "now"),
    ("TELL Robin (later): Twelve boats: all in", "later"),
    ("**TELL Robin soon:** Twelve boats: all in", "soon"),
    ("TELL Robin: Twelve boats: all in", "soon"),
])
def test_the_line_counts_without_brackets_too(line: str, when: str) -> None:
    """2026-12-31: every fork wrote ``TELL <name> now: …``. None of it was recognised, and nobody heard it."""
    assert only_informs.read(f"Counted.\n\n{line}\nFile: /boats.jpg") == (
        "Counted.", [Tell("Robin", "Twelve boats: all in\nFile: /boats.jpg", when)])


@pytest.mark.parametrize("words", ["Tell Robin now: that's what I'd do", "I would TELL Robin now: no", "TELL nobody"])
def test_mere_words_are_no_such_line(words: str) -> None:
    assert only_informs.read(words) == (words, [])


def test_without_brackets_the_main_session_gets_a_turn_to_say_it(told) -> None:
    t = told()
    t.words = "Counted.\nTELL Robin now: There are twelve boats"
    asyncio.run(through(t, job()))
    assert 'to Robin (now): "There are twelve boats"' in t.main[0] and "Answer only: noted" not in t.main[0]


def test_a_record_with_nothing_to_say_is_only_noted(told) -> None:
    t = told()
    asyncio.run(through(t, job()))
    assert "Answer only: noted" in t.main[0] and "only you talk" not in t.main[0]


def test_of_two_records_each_is_heard_once(told) -> None:
    """In one turn, if the second is there when it begins, else in two."""
    t = told()
    t.words = TWELVE
    asyncio.run(through(t, job("bg-1"), job("bg-2")))
    for handle in ("`bg-1`", "`bg-2`"):
        assert "\n".join(t.main).count(handle) == 1


def test_a_group_job_is_told_in_the_group_with_its_bounds(told) -> None:
    t = told(soul_pages=True)
    t.words, seen = TWELVE, {}
    group = ChannelRef("signal", f"group:{GROUP}", durable=True)

    async def main(view, _prompt) -> None:
        seen.update(acl=view._current_group_acl, channel=view._current_reply_channel, audience=view._turn_audience)

    async def go() -> None:
        t.on_main = main
        await through(t, job(channel=group, audience=soul.PUBLIC))

    asyncio.run(go())
    assert isinstance(seen["acl"], signal_group.GroupTurnACL) and seen["channel"] == group and seen["audience"] == soul.PUBLIC
    assert t.d._current_group_acl is None


def test_a_thought_keeps_quiet_hours_and_its_kind(told, tmp_path) -> None:
    t = told()
    t.words, kinds = TWELVE, []
    path = t.home.cfg.mind_dir / "inner" / "surface" / "boats.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\ntype: insight\n---\nboats\n")

    async def fork(view, _prompt) -> None:
        path.unlink()

    async def main(view, _prompt) -> None:
        kinds.append((view._current_turn_kind, view._current_reply_channel, view._calls._turn.requests))

    async def go() -> None:
        t.on_fork, t.on_main = fork, main
        await through(t, SurfaceEvent(path=path))

    asyncio.run(go())
    assert kinds == [("surface", None, frozenset({"surface:boats.md"}))]


@pytest.mark.parametrize("how", ["raises", "ends early"])
def test_a_turn_that_breaks_off_gets_it_again_and_knows_what_was_said(told, monkeypatch, how) -> None:
    monkeypatch.setattr(session_fork, "AGAIN_S", 0.05)
    t = told()
    t.words = TWELVE

    async def main(view, _prompt) -> None:
        if len(t.main) == 1:
            assert await t.send(view, "Twelve boats!") == "sent"
            assert json.loads(next(t.d.forks.folder.glob("fork-*.json")).read_text())["told"] == [["robin", "Twelve boats!"]]
            if how == "raises":
                raise RuntimeError("the line is down")
            view.turn_runner._bridge_interrupt.append("gone")

    async def go() -> None:
        t.on_main = main
        await through(t, job(), turns=2)

    asyncio.run(go())
    assert "broke off" not in t.main[0]
    assert "in a turn that broke off" in t.main[1] and "robin, Twelve boats!" in t.main[1] and "hear that twice" in t.main[1]
    assert len(t.main) == 2


def test_a_restart_before_she_has_dealt_with_it(told) -> None:
    t = told()
    t.words = TWELVE

    async def before() -> None:
        async with running(t.home) as d:
            d._turn_lock = asyncio.Lock()
            await d._turn_lock.acquire()                    # she is busy
            d._queue.put_nowait(job())
            await until(lambda: d.forks._records)
        assert not t.main

    async def after() -> None:
        d = t.home.daemon
        t.d = d
        d.turn_runner.session_id = "session-1"
        d.forks.recover()
        await through(t)

    asyncio.run(before())
    t.home.start()
    asyncio.run(after())
    assert len(t.main) == 1 and "There are twelve boats" in t.main[0]
    t.home.start()
    t.home.daemon.forks.recover()
    assert not t.home.daemon.forks._records


# -- when -------------------------------------------------------------------------------


def spoken(d, text: str = "", mode: str = "conversation", stopped: bool = False) -> None:
    """She has just answered by voice."""
    a = CallAnswer(bridge=d._calls._folder / "none", chat_log=None, at="1", mode=mode)
    a._messages = [text]
    if stopped:
        a.stopped.set()
    d._calls.answered(a, None)


def test_how_long_nobody_has_spoken(told) -> None:
    async def go() -> None:
        calls = told().d._calls
        assert calls.quiet_s() is None
        d = calls and type("D", (), {"_calls": calls})
        spoken(d, "x" * 130)
        assert -10.5 < calls.quiet_s() < -9                    # it is still being read out
        spoken(d, "x" * 130, stopped=True)
        assert 0 <= calls.quiet_s() < 1
        calls._cut["1"] = time.monotonic()
        assert calls.quiet_s() < -14                           # they were heard to go on
        calls._cut["1"] -= 60
        assert calls.quiet_s() >= 0
        calls._answering = CallAnswer(bridge=calls._folder / "none", chat_log=None, at="2", mode="call")
        assert calls.quiet_s() < 0

    asyncio.run(go())


def test_in_a_conversation_it_waits_for_a_pause(told, monkeypatch) -> None:
    monkeypatch.setattr(session_fork, "PAUSE_S", 1.0)
    t = told()
    t.words, at = TWELVE, []

    async def main(_view, _prompt) -> None:
        at.append(time.monotonic())

    async def go() -> None:
        t.on_main = main
        spoken(t.d, "x" * 13)                                  # a second of her voice
        began = time.monotonic()
        await through(t, job())
        assert at[0] - began > 1.8

    asyncio.run(go())
    assert len(t.main) == 1 and "conversation by voice with you" in t.main[0] and "don't post into that chat" in t.main[0]


def test_a_record_never_joins_an_answer_by_voice(told) -> None:
    t = told()
    d = t.d
    fork = session_fork.Fork("fork-1", job(), state="done", began=1.0, ended=2.0, words="Counted.", tell=[Tell("robin", "boats")])
    d.forks._records.append(fork)
    d.forks._reader = lambda _voice: "robin"
    assert "Counted" not in d.forks.brief(voice=True)
    assert "Counted" in d.forks.brief()


@pytest.mark.parametrize("when, waited, wait", [("soon", 0, 6.0), ("now", 0, 0.0), ("soon", 500, 0.0)])
def test_what_is_urgent_or_has_waited_takes_a_shorter_pause(told, when, waited, wait) -> None:
    d = told().d
    d._calls.quiet_s = lambda: 4.0
    d.forks._records.append(session_fork.Fork("fork-1", job(), ended=time.time() - waited, tell=[Tell("robin", "boats", when)]))
    assert d.forks._until_a_pause() == wait
    d._calls.quiet_s = lambda: -5.0                            # never while somebody speaks
    assert d.forks._until_a_pause() >= 5.0


# -- what she is told of copies ------------------------------------------------------------


def test_copies_are_no_secret() -> None:
    about = dict(handle="fork-1", about="x", began="1", ended="2", ended_early="", steps="", words="w", sent=[], unsent={}, jobs=[],
                 late=[], readers="r", tell=[], again=False, told=[], talking=False)
    record = load_prompt("speaking.fork_record", **about)
    talk = load_prompt("speaking.talk", handle="talk-1", name="Robin", again=False)
    for text in (record, talk):
        assert "nobody else knows" not in text and "never mention" not in text and "honestly" in text


@pytest.mark.parametrize("words", ["Tell Robin now: the boats are in", "Counted. I'd tell Robin that they are in.",
                                   "Let Robin know: twelve.", "Robin should hear of it.", "TELL Robin now, the boats are in"])
def test_what_wasnt_recognised_is_asked_about_and_not_lost(told, words) -> None:
    t = told()
    t.words = words
    asyncio.run(through(t, job()))
    assert "Should somebody hear of it now?" in t.main[0]


@pytest.mark.parametrize("words", ["Counted them.", "Nobody needs to hear about this.", "There is nothing to tell you.", "Tell nobody."])
def test_a_record_that_speaks_of_nobody_is_only_noted(told, words) -> None:
    t = told()
    t.words = words
    asyncio.run(through(t, job()))
    assert t.main[0].rstrip().endswith("Answer only: noted.") and "Should somebody" not in t.main[0]
