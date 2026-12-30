"""Nothing said on a private call is noted, unless they ask (alice_speaking/private_notes.py).

The real daemon and its gate, with a pretended console and kernel. Each test is one way in. All of it is invented."""
from __future__ import annotations

import asyncio
import datetime
import json
import types

import pytest

from alice_forge import job_tasks
from alice_forge.task_store import TaskStore
from alice_speaking import _dispatch, call_private, daemon as daemon_module, note_owner, private_notes, text_talk
from alice_speaking.call_answer import SAID
from alice_speaking.internal.background_task import BackgroundTaskCompleteEvent
from alice_speaking.internal.idle import IdleEvent
from alice_speaking.internal.surfaces import SurfaceEvent
from alice_speaking.transports.base import DaemonContext
from core.kernel import KernelResult
from indexer.yaml_lite import split_frontmatter
from tests import test_talk_session
from tests.test_call_minutes import desk  # noqa: F401
from tests.test_cue_query import OWNER, _chat_surface, _signal, turn  # noqa: F401
from tests.test_session_fork import tries, until
from tests.test_signal_calls import AT, OLIVE, alice, folder, phone, site  # noqa: F401
from tests.test_signal_calls_private import CALL, Alone, owner  # noqa: F401
from tests.test_talk_session import Console, awake, hang_up, quickly, says, short, told  # noqa: F401

ASK = "Please write down that the canoe has to be at the lake by nine."
NOTE = "mcp__alice__append_note"


def notes(d):
    box = d.cfg.mind_dir / "inner/notes"
    return sorted(box.glob("*.md")) if box.is_dir() else []


async def by_tool(d, **given):
    """The tool itself, as on a harness that has no gate before it."""
    [tool] = [t for t in daemon_module.tools_module.inner.build(d.cfg, note_fields=d.noted.now, private_note=d._private_note)
              if t.name == "append_note"]
    out = await tool.handler({"content": "The canoe.", "tag": "todo", **given})
    return out["content"][0]["text"]


async def is_shut(d):
    """In this turn neither the gate nor the tool lets a note through."""
    before = notes(d)
    assert await tries(d, NOTE, content="They like the canoe.", tag="x") == private_notes.REFUSED
    assert "Not noted" in await by_tool(d) and notes(d) == before
    return True


# -- what is a note -------------------------------------------------------------------


@pytest.mark.parametrize("tool, given, what", [
    (NOTE, {"content": "x"}, "note"),
    ("mcp__alice__write_directive", {"content": "x"}, "directive"),
    ("Skill", {"skill": "log-meal"}, "meal"),
    ("Skill", {"skill": "alice-mind:log-workout", "args": "x"}, "workout"),
    ("Skill", {"skill": "update-weight"}, "weight"),
    ("Skill", {"skill": "log-journal"}, "note"),
    ("Skill", {"skill": "send-ebook"}, ""),
    ("Write", {"file_path": "MIND/inner/notes/x.md"}, "note"),
    ("Write", {"file_path": "inner/notes/x.md"}, "note"),
    ("Edit", {"file_path": "MIND/cortex-memory/dailies/2026-01-01.md"}, "note"),
    ("MultiEdit", {"file_path": "MIND/memory/2026-01-01.md"}, "note"),
    ("mcp__alice__write_file", {"path": "MIND/inner/surface/x.md"}, "note"),
    ("mcp__alice__edit_file", {"path": "MIND/memory/events.jsonl"}, "event"),
    ("Write", {"file_path": "MIND/MEMORY.md"}, "note"),
    ("Write", {"file_path": "/home/x/.claude/projects/-mind/memory/feedback_x.md"}, "note"),
    ("Write", {"file_path": "/src/game/notes.py"}, ""),
    ("Write", {"file_path": "MIND/config/alice.config.json"}, ""),
    ("Read", {"file_path": "MIND/inner/notes/x.md"}, ""),
    ("Bash", {"command": "event-log meal pat meal=lunch items=soup"}, "meal"),
    ("Bash", {"command": "cd /x && ~/alice/bin/event-log reminder pat what=boat"}, "reminder"),
    ("Bash", {"command": "event-log lift pat reps=8"}, "workout"),
    ("Bash", {"command": "echo '{}' >> ~/alice-mind/memory/events.jsonl"}, "event"),
    ("Bash", {"command": "cat > inner/notes/x.md <<'X'\nboat\nX"}, "note"),
    ("Bash", {"command": "cd ~/alice-mind/inner && echo boat >notes/x.md"}, "note"),
    ("Bash", {"command": "sed -i 's/a/b/' ~/alice-mind/cortex-memory/people/pat.md"}, "note"),
    ("Bash", {"command": "echo boat | tee -a cortex-memory/dailies/2026-01-01.md"}, "note"),
    ("Bash", {"command": "python3 -c \"open('/m/alice-mind/inner/notes/x.md', 'w').write('boat')\""}, "note"),
    ("Bash", {"command": "/host-home/.local/bin/gog sheets append ID 'Nutrition!A1' boat"}, "event"),
    ("Bash", {"command": "task create --title 'mend the boat'"}, "task"),
    ("Bash", {"command": "task --json create --title 'mend the boat'"}, "task"),
    ("Bash", {"command": "task list"}, ""),
    ("Bash", {"command": "grep -rn boat ~/alice-mind/cortex-memory 2>/dev/null | head"}, ""),
    ("Bash", {"command": "grep -rn boat cortex-memory > /tmp/found.txt 2>&1"}, ""),
    ("Bash", {"command": "tail -5 memory/events.jsonl"}, ""),
    ("Bash", {"command": "echo x > /src/game/map.txt"}, ""),
    ("Bash", {"command": "cat /proc/meminfo; free -h"}, ""),
    ("mcp__alice__send_message", {"recipient": "pat", "message": "event-log meal"}, ""),
    ("Agent", {"description": "mend", "prompt": "inner/notes"}, ""),
])
def test_what_is_a_note(tmp_path, tool, given, what):
    given = {k: v.replace("MIND", str(tmp_path)) for k, v in given.items()}
    assert private_notes.kind(tool, given, cwd=str(tmp_path), mind=tmp_path) == what


# -- each way in -----------------------------------------------------------------------


def test_on_a_private_call_nothing_is_noted_however_it_is_worded(phone, owner, folder):  # noqa: F811
    mind, got, log = str(owner.cfg.mind_dir), {}, []

    async def act(_on, _k):
        owner.events.emit = lambda event, **kw: log.append((event, kw))
        assert await is_shut(owner)
        for name, tool, given in (
                ("meal", "Skill", {"skill": "log-meal"}), ("event", "Bash", {"command": "event-log workout owner split=upper"}),
                ("file", "Write", {"file_path": f"{mind}/inner/notes/a.md", "content": "The canoe."}),
                ("vault", "mcp__alice__edit_file", {"path": f"{mind}/cortex-memory/a.md", "old_string": "a", "new_string": "canoe"}),
                ("look", "Bash", {"command": "ls"}), ("code", "Write", {"file_path": "/src/a.py", "content": "1"}),
                ("send", "mcp__alice__send_message", {"recipient": "owner", "message": "The canoe."})):
            got[name] = await tries(owner, tool, **given)

    async def go():
        async with Alone(folder, {"private": True, "real": {"text": "We take the canoe."}}):
            await phone(act, more=CALL)

    asyncio.run(go())
    refused = private_notes.REFUSED
    assert got == {"meal": refused, "event": refused, "file": refused, "vault": refused, "look": "", "code": "", "send": ""}
    assert refused.count("\n") == 0 and "ask them" in refused
    # The logs name the kind, and nothing else.
    rows = [kw for event, kw in log if event == "private_note_refused"]
    assert [kw["what"] for kw in rows] == ["note", "note", "meal", "workout", "note", "note"] and all(set(kw) == {"what"} for kw in rows)
    assert "canoe" not in json.dumps(log, default=str)


def test_a_call_that_is_careful_by_now_was_private(phone, owner, folder):  # noqa: F811
    """Somebody has come in. What was said before is still in her session."""
    (folder).mkdir(exist_ok=True)
    (folder / "talk-1.json").write_text(json.dumps({"id": "talk-1", "person": "owner", "began": call_private.time.time() - 60}))
    seen = []

    async def nothing(_on, _k):
        pass

    async def act(on, _k):
        seen.append((on.private, on.wordless, await is_shut(owner)))

    async def free(_on, _k):
        seen.append(await tries(owner, NOTE, content="The canoe."))

    async def go():
        async with Alone(folder):
            await phone(nothing, more=CALL)
        async with Alone(folder, {}):
            await phone(act, name="b.md", more=CALL)
        (folder / "talk-1.json").write_text(json.dumps({"id": "talk-2", "person": "owner", "began": call_private.time.time() + 1}))
        async with Alone(folder, {}):                     # the next call, and it was never private
            await phone(free, name="c.md", more=CALL)

    asyncio.run(go())
    assert seen == [(False, False, True), ""]


def test_after_they_have_hung_up(phone, owner, folder):  # noqa: F811
    seen = []

    async def act(on, _k):
        seen.append(await is_shut(owner))

    asyncio.run(phone(act, more=f"{CALL}call: over\nx: {SAID}\n"))
    assert seen == [True]


def test_the_minutes(desk, monkeypatch):  # noqa: F811
    async def ask(**req):
        return {"ok": True, "words": {"q": ASK}}

    async def act():
        got.append(await is_shut(desk.alice))
        got.append(await tries(desk.alice, NOTE, content="Canoe at nine.", asked_to_note=True, reason=ASK))
        return "-"

    got = []
    monkeypatch.setattr(desk.alice._calls, "_ask", ask)
    desk.talk(said="")
    desk.row(call_private.time.time() - 390, SAID, client_id="q")
    asyncio.run(desk.turns(act))
    assert got == [True, ""]


@pytest.mark.parametrize("mode, shut", [("fireside", True), ("conversation", False), (None, False)])
def test_fireside_in_the_console(turn, tmp_path, monkeypatch, mode, shut):  # noqa: F811
    from alice_speaking import turn_runner

    seen = []

    class Kernel:
        async def run(self, *_a, **_kw):
            seen.append(await tries(turn.daemon, NOTE, content="They like the canoe."))
            return types.SimpleNamespace(text="ok", session_id="s", error=None, usage=None, is_error=False, interrupted=False, stalled=False)

    monkeypatch.setattr(turn_runner, "make_kernel", lambda *_a, **_kw: Kernel())
    more = {"voice": True, "voice_mode": mode} if mode else {}
    asyncio.run(_dispatch.handle_surface(turn.ctx, _chat_surface(tmp_path, turn, **more)))
    assert seen == [private_notes.REFUSED if shut else ""]


def test_a_copy_of_the_session_made_for_one(told, short, monkeypatch):  # noqa: F811
    """All its turns: the first page, one after somebody has come in, and its record. Then the record
    comes into her own session."""
    monkeypatch.setattr(test_talk_session, "RECORD", "(no such prompt)")
    t, seen = told(private=["robin"]), []

    async def act(view, _prompt, on_call):
        seen.append((getattr(on_call, "private", None), await tries(view, NOTE, content="They like the canoe.")))

    async def go():
        t.on_talk = act
        async with Console(short, private=True, real={}) as console, awake(t.home) as d:
            d._calls.on_talk()
            await until(lambda: len(seen) == 1)
            console.answer = {"ok": True}
            says(t.home, 1, "They are here now.", quick="answered")
            await until(lambda: len(seen) == 2)
            real, main = d.turn_runner._run_kernel, []

            async def records(*a, **kw):
                main.append(await tries(d, NOTE, content="They like the canoe."))
                return await real(*a, **kw)

            monkeypatch.setattr(d.turn_runner, "_run_kernel", records)
            hang_up(t.home, short)
            await until(lambda: main)
            assert main == [private_notes.REFUSED]

    asyncio.run(go())
    assert [was for was, _ in seen] == [True, False, None] and {why for _, why in seen} == {private_notes.REFUSED}


# -- what comes later in her own session ------------------------------------------------


def runs(monkeypatch, d, act):
    """Whatever turn comes next: the kernel does ``act``."""
    from alice_speaking import turn_runner

    class Kernel:
        async def run(self, *_a, **_kw):
            await act()
            return KernelResult(text="", session_id="s", usage=None, duration_ms=1, cost_usd=None, is_error=False, num_turns=1, error=None)

    monkeypatch.setattr(turn_runner, "make_kernel", lambda *_a, **_kw: Kernel())


@pytest.mark.parametrize("name, shut", [(call_private.JOB, True), (text_talk.JOB, True), ("count the boats", False)])
def test_the_end_of_a_job_begun_there(turn, monkeypatch, name, shut):  # noqa: F811
    seen = []

    async def act():
        seen.append(await tries(turn.daemon, NOTE, content="They like the canoe."))

    runs(monkeypatch, turn.daemon, act)
    asyncio.run(_dispatch.handle_background_task_complete(turn.ctx, BackgroundTaskCompleteEvent(
        handle="bg-1", description=name, result_text="x", is_error=False, channel=None, principal_name="Olive")))
    assert seen == [private_notes.REFUSED if shut else ""]


def test_when_their_conversation_goes_quiet_afterwards(turn, monkeypatch):  # noqa: F811
    """She is asked for what is left to note then. Only the first time, and only theirs."""
    seen, d = [], turn.daemon
    d._calls._book, d._calls._owner_id = d.address_book, "owner"

    async def act():
        seen.append(await tries(d, NOTE, content="They like the canoe.") == private_notes.REFUSED)

    runs(monkeypatch, d, act)

    async def quiet(number):
        await _dispatch.handle_idle(turn.ctx, IdleEvent("x", "signal", datetime.datetime.now().astimezone(), number))

    async def go():
        await quiet(OWNER)
        await _dispatch.handle_background_task_complete(turn.ctx, BackgroundTaskCompleteEvent(
            handle="bg-1", description=call_private.JOB, result_text="x", is_error=False, channel=None, principal_name="Olive",
            asked_by="owner"))
        from tests.test_cue_query import PARTNER

        for number in (PARTNER, OWNER, OWNER):
            await quiet(number)

    asyncio.run(go())
    assert seen == [False, True, False, True, False]


def test_a_message_that_brings_the_record_along(turn, monkeypatch):  # noqa: F811
    """It is about something else, so notes are free, but no copy of what was said."""
    from alice_speaking.session_fork import Fork

    d, seen = turn.daemon, []
    d._calls.private.keep(ASK, theirs=True)

    async def act():
        seen.extend([await tries(d, NOTE, content=ASK), await tries(d, NOTE, content="Had pancakes.")])

    runs(monkeypatch, d, act)

    async def go():
        for private in (True, False):
            fork = Fork("talk-1", None)
            fork.private = private
            d.forks._taken = [fork]
            monkeypatch.setattr(d.forks, "brief", lambda **_kw: "[a record]")
            await _dispatch.handle_signal(turn.ctx, [_signal(OWNER, "I had pancakes")])

    asyncio.run(go())
    assert ["Blocked" in x for x in seen] == [True, False, False, False]


# -- unless they ask -----------------------------------------------------------------


@pytest.mark.parametrize("reason, ok", [
    (ASK, True), ("please write down that the canoe has to be at the lake by nine", True), ("write down that the canoe", True),
    ("Note everything I say.", False), ("", False), (None, False)])
def test_what_they_ask_for_is_noted_and_nobody_else_sees_it(phone, owner, folder, reason, ok):  # noqa: F811
    got, log, given = [], [], {"content": "The canoe: at the lake by nine.", "asked_to_note": True, "reason": reason, "ring": "public"}

    async def act(_on, _k):
        owner.events.emit = lambda event, **kw: log.append((event, kw))
        got.append(await tries(owner, NOTE, **given))
        await by_tool(owner, **given)
        # Not for anything else, and not with anything but `true`.
        got.append(await tries(owner, "Write", file_path=f"{owner.cfg.mind_dir}/inner/notes/a.md", **given))
        got.append(await tries(owner, NOTE, **{**given, "asked_to_note": "true"}))

    async def go():
        async with Alone(folder, {"private": True, "real": {"text": ASK}}):
            await phone(act, more=CALL + "input: voice\nspeaker: owner\n")

    asyncio.run(go())
    assert got == ["" if ok else private_notes.NOT_SAID, private_notes.REFUSED, private_notes.REFUSED] and len(notes(owner)) == ok
    if ok:
        text = notes(owner)[0].read_text()
        front, body = split_frontmatter(text)
        assert front["ring"] == "personal" and front["of"] == "owner" and body.strip() == given["content"] and "write down" not in text
        assert ("private_note_asked_for", {"what": "note"}) in log
    assert "canoe" not in json.dumps(log, default=str)


def test_a_yes_to_her_question_is_enough_and_her_own_words_are_not(phone, owner, folder):  # noqa: F811
    got = []

    async def act(on, _k):
        await on.on_tool_result("t", "Shall I write that down", False)
        for reason in ("Yes, do.", "Shall I write that down"):
            got.append(await tries(owner, NOTE, content="Canoe at nine.", asked_to_note=True, reason=reason))

    async def go():
        async with Alone(folder, {"private": True, "real": {"text": "Yes, do.", "said": "Shall I write that down?"}}):
            await phone(act, more=CALL)

    asyncio.run(go())
    assert got == ["", private_notes.NOT_SAID]


def test_any_other_turn_is_as_it_was(turn, monkeypatch):  # noqa: F811
    d, seen = turn.daemon, []

    async def act():
        seen.extend([await tries(d, NOTE, content="Had pancakes."), await tries(d, "Skill", skill="log-meal")])
        await by_tool(d, ring="home")

    runs(monkeypatch, d, act)
    asyncio.run(_dispatch.handle_signal(turn.ctx, [_signal(OWNER, "I had pancakes")]))
    assert seen == ["", ""] and split_frontmatter(notes(d)[0].read_text())[0]["ring"] == "home"


# -- jobs ------------------------------------------------------------------------------


@pytest.mark.parametrize("private", [True, False])
def test_a_job_still_runs_and_nothing_of_the_call_is_in_its_marks(phone, owner, folder, monkeypatch, tmp_path, private):  # noqa: F811
    """The pretended hook of Claude Code writes its task under the real name, a moment late."""
    log, mind = tmp_path / "dispatch.jsonl", owner.cfg.mind_dir
    monkeypatch.setattr(private_notes.dispatch_row, "DISPATCH_LOG", log)
    monkeypatch.setattr(private_notes, "HOOK_WAIT_S", 0.02)
    monkeypatch.setattr(owner, "_worker_model", lambda: "m")
    ran, verdicts = [], []

    class Worker:
        async def run(self, prompt, spec, handlers=()):
            ran.append(prompt)
            for tool, given in (("Write", {"file_path": f"{mind}/cortex-memory/a.md", "content": "x"}),
                                ("Bash", {"command": "event-log meal owner items=x"}), ("Bash", {"command": "make"})):
                hooks = [h for m in spec.hooks["PreToolUse"] for h in m.hooks]
                outs = [await h({"tool_name": tool, "tool_input": given, "cwd": "/"}, None, None) for h in hooks]
                verdicts.append(any(outs))
            return types.SimpleNamespace(text="Done with the canoe.", is_error=False, error=None)

    monkeypatch.setattr(daemon_module, "make_kernel", lambda *_a, **_kw: Worker())

    async def act(_on, _k):
        out = await owner._pretooluse_hook(
            {"tool_name": "Agent", "tool_input": {"description": "mend the canoe", "prompt": "Mend the canoe."}}, "toolu_1", None)
        assert "dispatched as bg-" in str(out)
        await asyncio.sleep(0.05)
        record = TaskStore(mind / "inner/tasks").create(title="mend the canoe", tags=["auto-registered", "canoe"])
        with log.open("a") as fh:
            row = {"ts": 1.0, "task_id": record.id, "tool_call_id": "toolu_1", "subagent_type": "", "description": "mend the canoe",
                   "title": "mend the canoe", "tags": ["auto-registered", "canoe"]}
            fh.write(json.dumps(row) + "\n" + json.dumps({"tool_call_id": "other"}) + "\n")

    async def go():
        async with Alone(folder, {"private": private, "real": {}}):
            await phone(act, more=CALL)
        await until(lambda: verdicts and len(verdicts) == 3)
        if private:
            await until(lambda: not private_notes._hiding)

    asyncio.run(go())
    assert "Mend the canoe." in ran[0] and verdicts == [private, private, False]
    marks = [p for p in (mind / "inner").rglob("*") if p.is_file()]
    assert any(p.name.startswith("worker-bg-") for p in marks)
    with_words = [p for p in [*marks, log] if "canoe" in p.read_text(errors="replace")]
    assert (with_words == []) is private, with_words
    rows = [json.loads(x) for x in log.read_text().splitlines()]
    [task] = TaskStore(mind / "inner/tasks").list(tag=job_tasks.JOB_TAG)
    if private:
        assert task["title"] == call_private.JOB and task["tags"] == ["auto-registered"]
    assert next(r for r in rows if r.get("task_id"))["task_id"] == task["id"] and rows[-1] == {"tool_call_id": "other"}


def test_a_name_shorter_than_ours_goes_too(tmp_path):
    log, store = tmp_path / "log.jsonl", TaskStore(tmp_path / "tasks")
    record = store.create(title="sue", tags=["auto-registered"])
    log.write_text(json.dumps({"task_id": record.id, "tool_call_id": "t", "description": "sue", "title": "sue", "tags": []}) + "\nx\n")
    assert not job_tasks.make_neutral(store.root, "nobody", call_private.JOB, start_log=log)
    assert job_tasks.make_neutral(store.root, "t", call_private.JOB, start_log=log)
    first, last = log.read_text().splitlines()
    assert json.loads(first)["title"] == "" and last == "x" and store.load(record.id).title == call_private.JOB
    assert "sue" not in "".join(p.read_text() for p in tmp_path.rglob("*") if p.is_file())


def test_a_turn_knows_only_while_it_runs(turn, monkeypatch):  # noqa: F811
    d = turn.daemon
    note_owner.expect(turn.ctx, "t1", note_owner.of_person("owner", "alone"), private=True)
    d.noted.begin("another")
    assert not private_notes.knows(d)
    note_owner.expect(turn.ctx, "t1", note_owner.of_person("owner", "alone"), private=True)
    d.noted.begin("t1")
    assert private_notes.knows(d)
    d.noted.end()
    assert not private_notes.knows(d)
