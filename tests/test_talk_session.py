"""A conversation by voice has a session of its own (alice_speaking/talk_session.py).

The real daemon with the real Claude CLI and a scripted model behind it; the console's end
is pretended. The household is made up.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import json
import pathlib
import shutil
import tempfile
import threading
import time

import pytest

from alice_speaking import note_owner, other_people, session_fork, soul, talk_session
from alice_speaking.call_answer import SAID
from alice_speaking.internal import SurfaceEvent
from alice_speaking.tools import messaging
from alice_speaking.transports.base import DaemonContext
from tests import claude_fake_anthropic as claude
from tests.house import House
from tests.test_session_fork import SPEAKING, Told, job, know, locked, notes_of, on_disk, running, tries, until, write
from tests.test_other_people import use

needs_claude = pytest.mark.skipif(claude.real_claude() is None, reason="needs the Claude CLI")
NOTE = "mcp__alice__append_note"
OPENING, RECORD = "has just opened. Nobody has said anything yet", "Write the record for the other you"


class Console:
    """The console's end of ``bridge.sock``: one connection for each turn of hers."""

    def __init__(self, folder: pathlib.Path, **answer) -> None:
        self.path, self.answer = folder / "bridge.sock", {"ok": True, **answer}
        #: For one message only, by the last digit of its second.
        self.by: dict[str, dict] = {}
        self.asked: list[dict] = []
        self.got: list[list[dict]] = []

    async def __aenter__(self) -> "Console":
        self.server = await asyncio.start_unix_server(self._serve, str(self.path))
        return self

    async def __aexit__(self, *_exc) -> None:
        self.server.close()
        self.path.unlink(missing_ok=True)

    async def _serve(self, r, w) -> None:
        self.asked.append(asked := json.loads(await r.readline()))
        got: list[dict] = []
        self.got.append(got)
        w.write(json.dumps(self.answer | self.by.get(str(asked.get("at"))[-7:-6], {})).encode() + b"\n")
        while line := await r.readline():
            got.append(json.loads(line))
            if "say" in got[-1]:
                w.write(json.dumps({"id": got[-1]["id"], "why": "said", "heard": ""}).encode() + b"\n")
        w.close()

    def pages(self) -> list[str]:
        return [m["page"] for got in self.got for m in got if "page" in m]

    def said(self) -> list[str]:
        return [m["say"] for got in self.got for m in got if "say" in m]


@pytest.fixture
def short():
    """Socket paths may not be long."""
    d = pathlib.Path(tempfile.mkdtemp(prefix="talk-", dir="/tmp"))
    yield d
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture(autouse=True)
def quickly(monkeypatch):
    messaging._recent_sends.clear()
    monkeypatch.setattr(talk_session, "LOOK_S", 0.05)
    monkeypatch.setattr(talk_session, "GRACE_S", 0.3)


def settings(**kw) -> dict:
    return {"calls": {"enabled": True, "allow": ["robin"], "quick": True, "minutes": False, "own_session": True, **kw}}


def on_the_line(home: House, folder: pathlib.Path) -> None:
    """…which the console says with this file, and a word on wake.sock."""
    d = home.daemon
    chat = home.cfg.mind_dir / "inner" / "status"
    chat.mkdir(parents=True, exist_ok=True)
    d.turn_runner._chat_status_dir = chat
    d._calls._folder = folder
    line(folder, began=time.time())


def line(folder: pathlib.Path, **doc) -> None:
    (folder / "talk-1.json").write_text(json.dumps({"id": "talk-1", "person": "robin", "opening": "", **doc}))


def hang_up(home: House, folder: pathlib.Path) -> None:
    line(folder, began=time.time() - 60, ended=time.time(), closed=time.time(), why="x")
    home.daemon._calls._loop = None
    home.daemon._calls.minutes.look()


def says(home: House, n: int, text: str, quick: str = "owed", more: str = "", speaker: str = "robin") -> pathlib.Path:
    """Something said on the line, as the status page hands it to her."""
    at = f"2026-01-01T00:00:0{n}+00:00"
    with (home.daemon.turn_runner.chat_status_dir / ".chat.jsonl").open("a") as fh:
        fh.write(json.dumps({"from": "jason", "at": at, "text": text, "voice_mode": "call", "speaker": speaker}) + "\n")
    path = home.daemon._surface_watcher.surface_dir / f"2026-01-01-00000{n}-status-chat-{n}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\ntype: status-chat\nreply_expected: true\nmessage_at: {at}\nvoice_mode: call\nquick: {quick}\n{more}---\n\n{text}\n")
    home.daemon._surface_watcher.wake()
    return path


@contextlib.asynccontextmanager
async def awake(home: House):
    """The daemon with its queue and its watcher."""
    async with running(home) as d:
        watcher = asyncio.create_task(d._surface_watcher._run(DaemonContext(d)))
        try:
            yield d
        finally:
            tasks = [watcher, *(t.task for t in d.talks.live)]
            for t in tasks:
                t.cancel()
            await asyncio.wait(tasks)


# -- with the real CLI ---------------------------------------------------------------


@pytest.fixture
def house(cfg, monkeypatch, tmp_path):
    @contextlib.contextmanager
    def build(model, **calls):
        cfg.speaking.update(settings(**calls))
        with claude.FakeAnthropic([model] * 60) as api:
            claude.install(monkeypatch, tmp_path, api.url)
            home = House(cfg, monkeypatch, tmp_path, SPEAKING["claude"])
            know(home)
            yield home

    return build


class Model:
    """The main session is busy until ``free``. In the conversation: the page, a note, and
    after ``go`` what is due."""

    def __init__(self) -> None:
        self.free, self.go = threading.Event(), threading.Event()
        self.main: list[str] = []
        self.talk: list[str] = []
        self.busy = threading.Event()

    def __call__(self, body: dict) -> dict:
        seen, last = json.dumps(body["messages"]), json.dumps(body["messages"][-1])
        if "in a conversation by voice]" not in seen:
            self.main.append(seen)
            if "water the plants" in last:
                self.busy.set()
                assert self.free.wait(60)
            return {"text": "noted"}
        self.talk.append(seen)
        if RECORD in last:
            return {"text": "Robin asked for the boats: twelve."}
        if OPENING in last:
            return {"text": "<page>The code word is plum.</page>"}
        if "how many boats" in last:
            assert self.go.wait(60)
            return {"tools": [(NOTE, {"content": "boats: 12", "tag": "x"})]}
        return {"text": "<say>Twelve boats, and two canoes.</say>"}


@needs_claude
def test_it_is_there_before_the_first_word_and_waits_for_nobody(house, short) -> None:
    model = Model()

    async def go(home: House) -> None:
        on_the_line(home, short)
        await write(home, "the code word is plum")
        async with Console(short) as console, awake(home) as d:
            chat = asyncio.create_task(write(home, "water the plants"))
            await until(model.busy.is_set)
            # Her session is at work. The line opens, and the quick one has its page.
            d._calls.on_talk()
            await until(console.pages)
            assert console.asked[0] == {**console.asked[0], "op": "direct", "opening": True, "person": "robin", "at": ""}
            assert console.pages() == ["The code word is plum."]
            assert "code word is plum" in model.talk[0] and "water the plants" not in model.talk[0]
            # He asks something, and goes on talking while she looks into it.
            first = says(home, 1, "how many boats are there")
            await until(lambda: len(model.talk) == 2)
            second = says(home, 2, "and canoes")
            await until(lambda: d.talks.live[0].waiting)
            model.go.set()
            await until(console.said)
            await until(lambda: not first.exists() and not second.exists())
            assert console.said() == ["Twelve boats, and two canoes."]
            # One turn for both: the second joined it, with an answer of its own that is closed.
            assert len(model.talk) == 3 and "They have gone on talking" in model.talk[2] and "and canoes" in model.talk[2]
            assert [a["at"][-7] for a in console.asked[1:]] == ["1", "2"]
            # The end of an answer comes after its words, so it may still be on its way.
            await until(lambda: all(got and got[-1].get("end") for got in console.got))
            assert not chat.done()
            assert len(on_disk(d)) == 2
            # Nothing that was said stands in its file.
            [file] = d.forks.folder.glob("talk-*.json")
            assert "boats" not in file.read_text() and "robin" in file.read_text()
            assert file.stat().st_mode & 0o777 == 0o600
            hang_up(home, short)
            await until(lambda: d.forks._records)
            model.free.set()
            await chat
            await until(lambda: home.events("session_fork_record"))
            assert len(on_disk(d)) == 1 and d.session_id in on_disk(d)[0]
            assert not list(d.forks.folder.glob("talk-*"))

    with house(model) as home:
        asyncio.run(go(home))
    assert "Robin asked for the boats: twelve." in model.main[-1]
    assert "how many boats are there" not in model.main[-1]
    assert "boats: 12" in home.notes


@needs_claude
def test_a_restart_in_the_middle_of_a_conversation(house, short) -> None:
    model = Model()
    model.free.set()

    async def before(home: House) -> None:
        on_the_line(home, short)
        await write(home, "the code word is plum")
        async with Console(short) as console, awake(home) as d:
            d._calls.on_talk()
            await until(lambda: console.got and console.got[0] and console.got[0][-1].get("end"))
            says(home, 1, "how many boats are there")
            await until(lambda: len(model.talk) == 2)
            d._drain.set()
            await d.talks.drain(0.1)
            model.go.set()

    async def after(home: House) -> None:
        d = home.daemon
        on_the_line(home, short)
        d.forks.recover()
        async with Console(short) as console, awake(home):
            await until(console.said)
            hang_up(home, short)
            await until(lambda: home.events("session_fork_record"))
            assert not list(d.forks.folder.glob("talk-*")) and len(on_disk(d)) == 1

    with house(model) as home:
        asyncio.run(before(home))
        home.start()
        know(home)
        asyncio.run(after(home))
    again = next(t for t in model.talk if "A restart cut you off" in t)
    assert "code word is plum" in again and OPENING in again           # still its own session
    assert sum("Robin asked for the boats" in m for m in model.main) == 1


# -- with a kernel that does as it is told ----------------------------------------------


@pytest.fixture
def told(cfg, monkeypatch, tmp_path, short):
    def build(**calls) -> Told:
        t = Told(cfg, monkeypatch, tmp_path, session_fork=False, **settings(**calls))
        on_the_line(t.home, short)
        t.talk, t.on_talk = [], None

        async def run_kernel(runner, _kernel, prompt, spec, handlers):
            view = runner._current_reply_channel_getter.__closure__[0].cell_contents
            if isinstance(runner, talk_session.TalkRunner):
                t.talk.append(prompt)
                for h in handlers:
                    if RECORD in prompt:
                        await h.on_text("They spoke of boats.")
                if t.on_talk is not None and RECORD not in prompt:
                    await t.on_talk(view, prompt, runner._on_call)
                runner.learned_session("00000000-0000-0000-0000-000000000009")
            else:
                t.main.append(prompt)
            return session_fork.KernelResult(text="", session_id="s", usage=None, duration_ms=1, cost_usd=None,
                                             is_error=False, num_turns=1, error=None)

        monkeypatch.setattr("alice_speaking.turn_runner.TurnRunner._run_kernel", run_kernel)
        return t

    return build


def test_off_everything_is_as_before(told, short) -> None:
    t = told(own_session=False)

    async def go() -> None:
        async with Console(short), awake(t.home) as d:
            d._calls.on_talk()
            says(t.home, 1, "hello")
            await until(lambda: t.main and d._queue.empty() and not d._turn_lock.locked())
            assert not d.talks.live and not list(d.forks.folder.glob("*"))

    asyncio.run(go())
    assert "hello" in t.main[0] and not t.talk


def test_what_isnt_said_on_the_line_stays_with_the_main_session(told, short) -> None:
    t = told()

    async def go() -> None:
        async with Console(short), awake(t.home) as d:
            d._calls.on_talk()
            d._surface_watcher.surface_dir.mkdir(parents=True, exist_ok=True)
            path = d._surface_watcher.surface_dir / "typed.md"
            path.write_text("---\ntype: status-chat\nmessage_at: x\n---\n\ntyped in the console\n")
            thought = d._surface_watcher.surface_dir / "thought.md"
            thought.write_text("---\ntype: insight\n---\n\na thought\n")
            assert d.talks.takes(SurfaceEvent(path)) is None and d.talks.takes(SurfaceEvent(thought)) is None
            assert d.talks.takes(job()) is None
            await t.home.message("written meanwhile")

    asyncio.run(go())
    assert "Robin is talking with you by voice right now" in t.main[-1]


def test_a_job_begun_in_the_conversation_comes_back_to_it(told, short) -> None:
    t = told()

    async def go() -> None:
        async with Console(short), awake(t.home) as d:
            d._calls.on_talk()
            await until(lambda: t.talk)
            d.talks.live[0].jobs.append("bg-1")
            d._queue.put_nowait(job())
            await until(lambda: any("JOB-RESULT" in p for p in t.talk))
            await until(lambda: not list(d.forks.folder.glob("fork-of-*")))

    asyncio.run(go())
    assert not t.main


def test_a_second_voice_doesnt_join_a_turn_that_may_know_more(told, short) -> None:
    """In a private turn she may look things up. A voice that isn't his gets a turn of its own."""
    t = told(private=["robin"])
    t.d.cfg.speaking["cue_runner"] = {"private_principals": ["robin"]}
    joined: list[str] = []
    seen: list[tuple] = []

    async def act(view, prompt, on_call) -> None:
        if "question one" not in prompt:
            return
        seen.append((on_call.private, view._turn_may_search))
        talk = t.d.talks.live[0]
        for n, speaker in ((2, "unknown"), (3, "robin")):
            says(t.home, n, f"question {n}", quick="answered", speaker=speaker)
            await until(lambda: any(f"question {n}" in e.path.read_text() for e in talk.waiting))
            event = next(e for e in talk.waiting if f"question {n}" in e.path.read_text())
            talk.waiting.remove(event)
            talk.waiting.appendleft(event)
            joined.append(await t.d.talks.take_in(talk, event))

    async def go() -> None:
        t.on_talk = act
        async with Console(short, private=True, real={}) as console, awake(t.home) as d:
            d._calls.on_talk()
            await until(lambda: t.talk)
            says(t.home, 1, "question one")
            await until(lambda: any("question 2" in p for p in t.talk))
            await until(lambda: not list(d._surface_watcher.surface_dir.glob("*.md")))
            assert not any(m.get("failed") for got in console.got for m in got)

    asyncio.run(go())
    assert seen == [(True, True)] and joined[0] == "" and "question 3" in joined[1]
    assert not any("question 3" in p for p in t.talk)
    assert not t.main


@pytest.mark.parametrize("answers", [True, False])
def test_he_speaks_while_she_writes_the_first_page(told, short, answers) -> None:
    """It joins that turn. If she says nothing about what was promised, it gets its own."""
    t = told()

    async def act(_view, prompt, on_call) -> None:
        if OPENING in prompt:
            says(t.home, 1, "question one")
            talk = t.d.talks.live[0]
            await until(lambda: talk.waiting)
            assert "question one" in await t.d.talks.take_in(talk, talk.waiting[0])
            if answers:
                await on_call.on_text("<say>Answer one.</say>")
        else:
            await on_call.on_text("<say>Answer one, later.</say>")

    async def go(console_: list) -> None:
        t.on_talk = act
        async with Console(short) as console, awake(t.home) as d:
            d._calls.on_talk()
            await until(console.said)
            await until(lambda: not list(d._surface_watcher.surface_dir.glob("*.md")))
            console_ += console.said()
            # It was said as the answer to that message, and stands in the chat as such.
            chat = d.turn_runner.chat_status_dir / ".chat.jsonl"
            await until(lambda: "Answer one" in chat.read_text())
            row = json.loads(chat.read_text().splitlines()[-1])
            assert row["in_reply_to"].endswith("01+00:00")

    heard: list[str] = []
    asyncio.run(go(heard))
    assert heard == ["Answer one." if answers else "Answer one, later."]
    assert len(t.talk) == (1 if answers else 2)


def test_private_words_are_in_no_file_of_ours(told, short) -> None:
    t = told(private=["robin"])

    async def act(_view, prompt, on_call) -> None:
        if "hello" in prompt:
            await on_call.on_text("<say>The key hangs behind the blue barrel in the shed.</say>")
            await asyncio.sleep(0.1)

    async def go() -> None:
        t.on_talk = act
        async with Console(short, private=True, real={}) as console, awake(t.home) as d:
            d._calls.on_talk()
            says(t.home, 1, "hello")
            await until(console.said)
            await until(lambda: SAID in (d.turn_runner.chat_status_dir / ".chat.jsonl").read_text())
            for path in [*d.forks.folder.glob("*"), t.home.cfg.event_log_path]:
                assert "blue barrel" not in path.read_text(), path
            assert d.talks.live[0].private

    asyncio.run(go())


async def _join(t, n: int, text: str = SAID, **kw) -> str:
    talk = t.d.talks.live[0]
    path = says(t.home, n, text, **kw)
    await until(lambda: any(e.path == path for e in talk.waiting))
    event = next(e for e in talk.waiting if e.path == path)
    talk.waiting.remove(event)
    talk.waiting.appendleft(event)
    return await t.d.talks.take_in(talk, event)


def test_what_he_says_in_private_joins_with_its_words(told, short) -> None:
    """In the chat stands only the marker. She gets the words, looks up what they are about, has her
    own hidden for the chat, and tells the console when she is done with them."""
    t = told(private=["robin"])
    t.d.cfg.speaking["cue_runner"] = {"private_principals": ["robin"]}
    joined, consoles = [], []

    async def act(view, prompt, on_call) -> None:
        if SAID in prompt and not joined:
            assert "blue barrel" in prompt and view._turn_may_search
            consoles[0].by["2"] = {"real": {"text": "Is the red lantern there too?"}}
            joined.append(await _join(t, 2, quick="answered"))
            await on_call.on_text("<say>The lantern hangs beside it.</say>")
            await asyncio.sleep(0.1)

    async def go() -> None:
        t.on_talk = act
        async with Console(short, private=True, real={"text": "What is behind the blue barrel?"}) as console, awake(t.home) as d:
            consoles.append(console)
            d._calls.on_talk()
            await until(lambda: t.talk)
            says(t.home, 1, SAID)
            await until(lambda: sum(a["op"] == "told" for a in console.asked) == 2)
            await until(lambda: any(a["op"] == "keep" for a in console.asked))
            assert [a["at"][-7] for a in console.asked if a["op"] == "told"] == ["1", "2"]
            [kept] = [a for a in console.asked if a["op"] == "keep"]
            assert kept["text"] == "The lantern hangs beside it." and kept["person"] == "robin"
            chat = (d.turn_runner.chat_status_dir / ".chat.jsonl").read_text()
            for text in (chat, t.home.cfg.event_log_path.read_text(), *(p.read_text() for p in d.forks.folder.glob("*"))):
                assert "lantern" not in text and "barrel" not in text

    asyncio.run(go())
    assert "red lantern" in joined[0]


def test_what_is_played_is_for_what_they_said_last(told, short) -> None:
    """The console refuses to play something for a sentence that isn't the last. One that has joined is."""
    t = told(audio={"for": ["robin"], "sounds": ["/s"]})

    async def act(view, prompt, on_call) -> None:
        if "question one" in prompt:
            says(t.home, 2, "question two")
            talk = t.d.talks.live[0]
            await until(lambda: talk.waiting)
            assert await t.d.talks.take_in(talk, talk.waiting[0])
            await view._conversation_audio(do="play", sounds=["bell"])

    async def go() -> None:
        t.on_talk = act
        async with Console(short) as console, awake(t.home) as d:
            d._calls.on_talk()
            await until(lambda: t.talk)
            says(t.home, 1, "question one")
            await until(lambda: any(a["op"] == "audio" for a in console.asked))
            [played] = [a for a in console.asked if a["op"] == "audio"]
            assert played["at"][-7] == "2" and played["person"] == "robin"

    asyncio.run(go())


def test_what_cannot_wait_is_said_at_once_also_before_the_first_word() -> None:
    a = talk_session.Opening(person="robin", bridge=pathlib.Path("x"), chat_log=None, at="", owed=False, thread=None, private=lambda: [])
    b = talk_session.Direction(bridge=pathlib.Path("x"), chat_log=None, at="2", owed=True, thread=None, private=lambda: [])
    spoken = []
    b._speak = lambda text, *, now=False: spoken.append((text, now))
    a.takes_in(b)
    a._say("<say now>The kettle is boiling over.</say>")
    assert spoken == [("The kettle is boiling over.", True)]


def test_a_careful_turn_takes_in_nothing_that_was_private(told, short) -> None:
    """Somebody has come in: she is told what he had said in private, but in a turn without words in
    the chat, so it can't join one that has them."""
    t = told(private=["robin"])
    joined, consoles, seen = [], [], []

    async def act(view, prompt, on_call) -> None:
        if "question one" in prompt:
            consoles[0].by["2"] = {"theirs": {"text": "Is the red lantern there?"}}
            joined.append(await _join(t, 2, quick="answered"))
        elif SAID in prompt:
            seen.append((on_call.private, on_call.wordless, "red lantern" in prompt))

    async def go() -> None:
        t.on_talk = act
        async with Console(short) as console, awake(t.home) as d:
            consoles.append(console)
            d._calls.on_talk()
            await until(lambda: t.talk)
            says(t.home, 1, "question one")
            await until(lambda: seen)
            assert d.talks.live[0].private               # so its record is a private one

    asyncio.run(go())
    assert joined == [""] and seen == [(False, True, True)]


def test_if_it_fails_twice_the_main_session_takes_over(told, short) -> None:
    t = told()

    async def act(*_a) -> None:
        raise RuntimeError("the model is overloaded")

    async def go() -> None:
        t.on_talk = act
        async with Console(short), awake(t.home) as d:
            d._calls.on_talk()
            says(t.home, 1, "hello")
            await until(lambda: any("hello" in p for p in t.main))
            assert not d.talks.live

    asyncio.run(go())


def test_the_minutes_are_its_last_work(told, short, monkeypatch) -> None:
    from alice_speaking import call_minutes

    monkeypatch.setattr(call_minutes, "WAIT_S", 0.0)
    monkeypatch.setattr(call_minutes, "POLL_S", 0.05)
    t = told(minutes=True)

    async def act(view, prompt, _on_call) -> None:
        if "Now the minutes" in prompt:
            assert view._calls.minutes.writing is not None and t.d._calls.minutes.writing is None
            view._calls.minutes._note(view._calls.minutes.writing.entry, state="done")
            view._calls.minutes.writing.state = "sent"

    async def go() -> None:
        t.on_talk = act
        async with Console(short), awake(t.home) as d:
            minutes = asyncio.create_task(d._calls.minutes._run(DaemonContext(d)))
            d._calls.on_talk()
            says(t.home, 1, "hello")
            await until(lambda: any("hello" in p for p in t.talk))
            row = {"from": "jason", "at": datetime.datetime.now().astimezone().isoformat(), "text": "hello",
                   "voice_mode": "call", "speaker": "robin"}
            with (d.turn_runner.chat_status_dir / ".chat.jsonl").open("a") as fh:
                fh.write(json.dumps(row) + "\n")
            hang_up(t.home, short)
            await until(lambda: any(RECORD in p for p in t.talk))
            minutes.cancel()
            await asyncio.wait({minutes})

    asyncio.run(go())
    kinds = ["minutes" if "Now the minutes" in p else "record" if RECORD in p else "" for p in t.talk]
    assert kinds[-2:] == ["minutes", "record"]


def test_a_restart_begins_no_new_turn(told, short) -> None:
    t = told()

    async def go() -> None:
        async with Console(short), awake(t.home) as d:
            d._calls.on_talk()
            await until(lambda: t.talk)
            d._drain.set()
            talk = d.talks.live[0]
            talk.waiting.append(SurfaceEvent(says(t.home, 1, "hello")))
            talk.new.set()
            await d.talks.drain(10)
            assert talk.task.done() and list(d.forks.folder.glob("talk-*"))

    asyncio.run(go())
    assert not any("hello" in p for p in t.talk)
    assert list(t.d._surface_watcher.surface_dir.glob("*.md"))


def test_nobody_spoke_nothing_is_left(told, short) -> None:
    t = told()

    async def go() -> None:
        async with Console(short), awake(t.home) as d:
            d._calls.on_talk()
            await until(lambda: t.talk)
            hang_up(t.home, short)
            await until(lambda: not d.talks.live)
            assert not list(d.forks.folder.glob("*")) and not d.forks._records and not d._calls.others

    asyncio.run(go())
    assert not t.main and not any(RECORD in p for p in t.talk)


def test_never_mind_reaches_the_turn_it_is_meant_for(told, short) -> None:
    t = told()
    stopped = []

    async def act(_view, prompt, on_call) -> None:
        if "hello" in prompt:
            t.d._calls._cut[on_call.at] = 0.0
            for a in t.d._calls._running():
                if a.at == on_call.at:
                    a.stopped.set()
            stopped.append(on_call.stopped.is_set())

    async def go() -> None:
        t.on_talk = act
        async with Console(short), awake(t.home) as d:
            d._calls.on_talk()
            says(t.home, 1, "hello")
            await until(lambda: stopped)

    asyncio.run(go())
    assert stopped == [True]


@pytest.mark.parametrize("private", [False, True])
def test_the_opening_is_for_whoever_is_on_the_line(told, short, private) -> None:
    """Careful unless the console says that it is private."""
    t = told(private=["robin"])
    t.d.cfg.speaking["soul_pages"] = True
    seen = []

    async def act(view, _prompt, on_call) -> None:
        seen.append((view._turn_audience, on_call.private, view._turn_may_search))

    async def go() -> None:
        t.on_talk = act
        async with Console(short, private=private, real={}), awake(t.home) as d:
            d._calls.on_talk()
            await until(lambda: seen)

    asyncio.run(go())
    audience, was, search = seen[0]
    assert was is private and search is False
    assert (audience.person == "robin") if private else audience == soul.PUBLIC
    assert ("THIS CONVERSATION IS PRIVATE" in t.talk[0]) is private


def test_a_guests_conversation_is_theirs_from_the_first_page_to_the_record(told, short) -> None:
    """With the lock for other people on: the page nobody asked for, their sentences, the record, and its turn."""
    t = told(allow=["robin", "sam"])
    locked(t, "sam")
    line(short, person="sam", began=time.time())
    seen = []

    async def act(view, _prompt, _on_call) -> None:
        seen.append((await tries(view), getattr(view._turn_other, "person", None)))
        await use(view.mcp_servers, "append_note", {"content": f"note {len(seen)}", "tag": "x"})
        if len(seen) == 1:
            joined = await _join(t, 1, text="hello from Sam", more="chat_thread: sam\n", speaker="sam")
            assert "hello from Sam" in joined and view._turn_other.person == "sam"
            assert view.noted.now() == note_owner.of_person("sam", "call")

    async def go() -> None:
        t.on_talk = act
        async with Console(short), awake(t.home) as d:
            d._calls.on_talk()
            await until(lambda: seen)
            hang_up(t.home, short)
            await until(lambda: t.main)

    asyncio.run(go())
    assert all("commands can't be run for them" in refused and who == "sam" for refused, who in seen)
    # The page, the record at its end, and the turn it comes back in: all begin with the notice.
    assert RECORD in t.talk[-1] and len(t.talk) >= 2 and "hello from Sam" not in t.main[0]
    assert all(other_people.NOTICE.strip() in p for p in [*t.talk, *t.main])
    assert set(notes_of(t.home, every=True)) == {("sam", "call")}


def test_a_private_conversation_may_be_noted_and_not_posted(told, short) -> None:
    """Whoever it is with, and also in the copy's own turns. (Files of the mind are closed to her as to anybody else but the owner's.)"""
    t = told(allow=["robin", "sam"], private=["sam"])
    locked(t, "sam")
    line(short, person="sam", began=time.time())
    words, verdicts = "the ring is in the blue teapot behind the barrel", []

    async def act(view, _prompt, on_call) -> None:
        await on_call.on_text(f"<say>{words}</say>")
        for tool, given in (("mcp__alice__append_note", {"content": words}),
                            ("Write", {"file_path": "/x.md", "content": words}),
                            ("Write", {"file_path": str(t.home.cfg.mind_dir / "inner/notes/x.md"), "content": words})):
            verdicts.append(await tries(view, tool, **given))

    async def go() -> None:
        t.on_talk = act
        async with Console(short, private=True, real={}), awake(t.home) as d:
            d._calls.on_talk()
            await until(lambda: len(verdicts) >= 3)

    asyncio.run(go())
    assert [bool(v) for v in verdicts] == [False, True, True] and not notes_of(t.home)
