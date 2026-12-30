"""A finished job runs in a copy of her session, and nobody waits for it.

The real daemon with the real Claude CLI, and with the real pi, each with a
scripted model behind it. Signal and the household are made up.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import types

import pytest

from alice_speaking import one_at_a_time, said, session_fork, signal_group, soul
from alice_speaking.internal import BackgroundTaskCompleteEvent, SurfaceEvent
from alice_speaking.domain.principals import AddressBook, PrincipalChannel, PrincipalRecord
from alice_speaking.outbound_privacy import OutboundRefused
from alice_speaking.tools import messaging
from alice_speaking.transports import ChannelRef
from tests import claude_fake_anthropic as claude
from tests import pi_fake_openai as pi
from tests.house import GROUP, GUEST, OWNER, House

SEND = "mcp__alice__send_message"
DONE = {"text": "done"}
ROBIN = ChannelRef("signal", OWNER, durable=True)

HARNESSES = [
    pytest.param("claude", marks=pytest.mark.skipif(claude.real_claude() is None, reason="needs the Claude CLI")),
    pytest.param("pi", marks=pytest.mark.skipif(pi.real_pi() is None, reason="needs pi 1.x")),
]
SPEAKING = {
    "claude": {"harness": "claude-code", "backend": "api", "model": "claude-fake"},
    "pi": {"harness": "pi-mono", "backend": "pi", "model": "fake/m"},
}


def reply(text: str, to: str = "self") -> dict:
    return {"tools": [(SEND, {"recipient": to, "message": text})]}


def job(handle: str = "bg-1", result: str = "JOB-RESULT", **kw) -> BackgroundTaskCompleteEvent:
    return BackgroundTaskCompleteEvent(**{
        "handle": handle, "description": "count the boats", "result_text": result, "is_error": False,
        "channel": ROBIN, "principal_name": "Robin", "kind": "command", "asked_by": "robin",
        "audience": soul.Audience("person", "robin", True), **kw,
    })


class Model:
    """Answers by what stands in the request. What the fork is asked waits for ``go``."""

    def __init__(self) -> None:
        self.go, self.reached = threading.Event(), threading.Event()
        self.main: list[str] = []
        self.fork: list[str] = []
        boats = reply("The boats are counted")
        # The first time it is held back, because she has said something meanwhile.
        self.work = [boats, boats, {"text": "Counted 12 boats and told Robin."}]

    def __call__(self, body: dict) -> dict:
        seen = json.dumps(body["messages"])
        last = json.dumps(body["messages"][-1])
        if "You are a copy of yourself" in seen:
            self.fork.append(seen)
            self.reached.set()
            assert self.go.wait(30)
            return self.work.pop(0)
        self.main.append(seen)
        if "tool_result" in last or '"role": "tool"' in last:
            return DONE
        if "Answer only: noted" in last:
            return {"text": "noted"}
        return reply(f"answer {len(self.main)}")


@pytest.fixture
def house(cfg, monkeypatch, tmp_path):
    messaging._recent_sends.clear()          # the same words in an earlier test

    @contextlib.contextmanager
    def build(harness: str, model, **speaking):
        kind = {"claude": claude, "pi": pi}[harness]
        fake = {"claude": getattr(claude, "FakeAnthropic", None), "pi": getattr(pi, "FakeOpenAI", None)}[harness]
        cfg.speaking.update({"session_fork": True, **speaking})
        with fake([model] * 60) as api:
            kind.install(monkeypatch, tmp_path, api.url)
            home = House(cfg, monkeypatch, tmp_path, SPEAKING[harness])
            know(home)
            yield home

    return build


def know(home: House) -> None:
    """The household moved in after the daemon was built: calls and tools learn who they are."""
    d = home.daemon
    d._calls._book, d._calls._owner_id = d.address_book, "robin"
    d.mcp_servers, d.custom_tool_names, d.mcp_tool_defs = d._build_tools()
    d.turn_runner._mcp_servers = d.mcp_servers


async def write(home: House, text: str, **kw) -> None:
    async with home.daemon._turn_lock:
        await home.message(text, **kw)


@contextlib.asynccontextmanager
async def running(home: House):
    consumer = asyncio.create_task(home.daemon._consumer())
    try:
        yield home.daemon
    finally:
        for task in (consumer, home.daemon.forks.task):
            if task is not None:
                task.cancel()
                await asyncio.wait({task})


async def until(true, limit: float = 30) -> None:
    async with asyncio.timeout(limit):
        while not true():
            await asyncio.sleep(0.02)


@pytest.mark.parametrize("harness", HARNESSES)
def test_nobody_waits_and_the_session_gets_a_record(house, harness) -> None:
    model = Model()

    async def go(home: House) -> None:
        await write(home, "the code word is plum")
        async with running(home) as d:
            session = d.session_id
            d._queue.put_nowait(job())
            await until(model.reached.is_set)
            # She is at work on the job, and answers all the same.
            await asyncio.wait_for(write(home, "are you there?"), 20)
            assert [t for _, t in home.signal.sent] == ["answer 1", "answer 3"]
            assert d.forks.running is not None and d._list_workers()[0]["handle"] == d.forks.running.handle
            model.go.set()
            await until(lambda: home.events("session_fork_record"))
            assert d.session_id == session
            await write(home, "and now?")
        assert not list(d.forks.folder.glob("fork-*"))

    with house(harness, model) as home:
        asyncio.run(go(home))
    assert [t for _, t in home.signal.sent] == ["answer 1", "answer 3", "The boats are counted", "answer 6"]
    first = model.fork[0]
    assert "the code word is plum" in first and "JOB-RESULT" in first
    assert "Not sent yet" in model.fork[1] and "answer 3" in model.fork[1]
    # The other way round the session knows the record, and nothing of the work.
    assert "at work beside you" in model.main[2]
    after = model.main[-1]
    assert "Counted 12 boats and told Robin" in after and "to robin, " in after
    assert "JOB-RESULT" not in after


@pytest.mark.parametrize("harness", HARNESSES)
def test_a_fork_does_not_see_the_turn_that_is_running(house, harness) -> None:
    model, slow = Model(), threading.Event()
    model.go.set()

    def with_a_slow_answer(body: dict) -> dict:
        seen = json.dumps(body["messages"][-1])
        if "water the plants" in seen and "copy of yourself" not in seen:
            assert slow.wait(30)
        return model(body)

    async def go(home: House) -> None:
        await write(home, "the code word is plum")
        async with running(home) as d:
            chat = asyncio.create_task(write(home, "water the plants"))
            await until(lambda: d._mark_set)
            d._queue.put_nowait(job())
            await until(model.reached.is_set)
            await until(lambda: d.forks.running is None)
            slow.set()
            await chat

    with house(harness, with_a_slow_answer) as home:
        type(home.daemon)._mark_set = property(lambda d: d.forks._mark is not None and d._live_turns > 0)
        try:
            asyncio.run(go(home))
        finally:
            del type(home.daemon)._mark_set
    assert "plum" in model.fork[0] and "water the plants" not in model.fork[0]


def _plain(messages: list) -> list:
    """Without what is no difference: marks for the cache, and one text as a list."""
    out = []
    for m in messages:
        content = m.get("content")
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        out.append((m["role"], [{k: v for k, v in b.items() if k != "cache_control"} for b in content or []],
                    json.dumps(m.get("tool_calls"))))
    return out


@pytest.mark.parametrize("harness", HARNESSES)
def test_a_fork_begins_like_the_session_so_the_cache_is_used(house, harness) -> None:
    """Tools, system prompt and everything said so far have to be the same to the letter, or
    a session of hundreds of thousands of tokens is paid for again."""
    model, seen = Model(), []
    model.go.set()

    def keep(body: dict) -> dict:
        seen.append(body)
        return model(body)

    async def go(home: House) -> None:
        await write(home, "the code word is plum")
        await write(home, "and the boat is blue")
        async with running(home) as d:
            d._queue.put_nowait(job())
            await until(lambda: home.events("session_fork_record"))

    with house(harness, keep) as home:
        asyncio.run(go(home))
    first = next(i for i, b in enumerate(seen) if "copy of yourself" in json.dumps(b["messages"]))
    session, fork = seen[first - 1], seen[first]
    assert fork["tools"] == session["tools"] and fork.get("system") == session.get("system")
    said_so_far = _plain(session["messages"])
    assert _plain(fork["messages"])[: len(said_so_far)] == said_so_far


@pytest.mark.parametrize("harness", HARNESSES)
def test_a_restart_in_the_middle_and_it_goes_on(house, harness) -> None:
    model = Model()
    model.work = [
        {"tools": [("mcp__alice__append_note", {"content": "boats: 12", "tag": "x"})]},
        reply("The boats are counted"), {"text": "Counted."},
    ]
    second = threading.Event()

    def held_at_the_second_step(body: dict) -> dict:
        if "copy of yourself" in str(body["messages"]) and len(model.fork) == 1:
            model.fork.append("held")
            second.set()
            stop.wait(30)
            return DONE                          # nobody is there any more to get it
        return model(body)

    stop = threading.Event()
    model.go.set()

    async def before(home: House) -> None:
        await write(home, "the code word is plum")
        d = home.daemon
        consumer = asyncio.create_task(d._consumer())
        d._queue.put_nowait(job())
        await until(second.is_set)
        d._drain.set()
        await d.forks.drain(0.1)
        consumer.cancel()

    async def after(home: House) -> None:
        d = home.daemon
        d.forks.recover()
        async with running(home):
            await until(lambda: home.events("session_fork_record"))

    with house(harness, held_at_the_second_step) as home:
        asyncio.run(before(home))
        saved = json.loads(next(home.daemon.forks.folder.glob("fork-*.json")).read_text())
        assert saved["state"] == "running" and saved["session_id"] and saved["session_id"] != home.daemon.session_id
        assert "append_note" in saved["steps"][0]
        assert (next(home.daemon.forks.folder.glob("fork-*.json")).stat().st_mode & 0o777) == 0o600
        stop.set()
        home.start()
        know(home)
        asyncio.run(after(home))
    again = model.fork[-2]
    assert "a restart cut you off" in again and "append_note" in again
    assert "the code word is plum" in again               # it is still the fork's own session
    assert [t for _, t in home.signal.sent][-1] == "The boats are counted"
    assert len(list((home.cfg.mind_dir / "inner" / "notes").glob("*.md"))) == 1


@pytest.mark.parametrize("harness", HARNESSES)
def test_steering_reaches_a_fork(house, harness) -> None:
    model = Model()
    model.work = [{"tools": [("mcp__alice__append_note", {"content": "boats", "tag": "x"})]}, {"text": "Left it."}]

    async def go(home: House) -> None:
        await write(home, "hello")
        async with running(home) as d:
            d._queue.put_nowait(job())
            await until(model.reached.is_set)
            assert (await d._steer_worker(d.forks.running.handle, "LEAVE THE BOATS"))["ok"]
            await asyncio.sleep(1)               # pi looks for it four times a second
            model.go.set()
            await until(lambda: home.events("session_fork_record"))

    with house(harness, model) as home:
        asyncio.run(go(home))
    assert "LEAVE THE BOATS" in model.fork[1]


# -- with a kernel that does as it is told -------------------------------------


class Told:
    """A daemon whose turns are functions: ``turns`` gets each prompt and may use the daemon."""

    def __init__(self, cfg, monkeypatch, tmp_path, **speaking) -> None:
        cfg.speaking.update({"session_fork": True, **speaking})
        self.home = House(cfg, monkeypatch, tmp_path, SPEAKING["claude"])
        know(self.home)
        self.d = self.home.daemon
        self.main: list[str] = []
        self.forks: list[str] = []
        self.on_main = self.on_fork = None
        monkeypatch.setattr(session_fork.Forks, "_end_of_session", lambda _s: ("session-1", "entry-1"))

        async def written(_forks, point):
            return point

        monkeypatch.setattr(session_fork.Forks, "_written", written)
        self.d.turn_runner.session_id = "session-1"
        told = self

        async def run_kernel(runner, _kernel, prompt, spec, _handlers):
            fork = getattr(runner, "_fork", None)
            view = runner._current_reply_channel_getter.__closure__[0].cell_contents
            (told.main if fork is None else told.forks).append(prompt)
            do = told.on_main if fork is None else told.on_fork
            if fork is not None:
                assert spec.fork and spec.fork_at == "entry-1" and spec.resume == "session-1"
                assert "ALICE_SPEAKING_TURN" not in spec.env
                fork.words = "All done."
            if do is not None:
                await do(view, prompt)
            return types.SimpleNamespace(text="", is_error=False, error=None, session_id="session-1")

        monkeypatch.setattr("alice_speaking.turn_runner.TurnRunner._run_kernel", run_kernel)

    async def send(self, view, text: str, to=ROBIN) -> str:
        try:
            await view._send_message(to, text)
            return "sent"
        except OutboundRefused as exc:
            return exc.for_alice


@pytest.fixture
def told(cfg, monkeypatch, tmp_path):
    return lambda **kw: Told(cfg, monkeypatch, tmp_path, **kw)


def test_off_by_default_everything_is_as_before(told) -> None:
    t = told(session_fork=False)

    async def go() -> None:
        async with running(t.home) as d:
            d._queue.put_nowait(job())
            await d._queue.join()

    asyncio.run(go())
    assert len(t.main) == 1 and not t.forks and "Background command" in t.main[0]
    assert "copy of you" not in t.main[0]


def test_a_fork_that_fails_is_taken_over_by_the_session(told) -> None:
    t = told()

    async def fail(view, _prompt) -> None:
        assert await t.send(view, "I have begun with the boats") == "sent"
        view.forks.step(view._fork, "Bash gh pr create")
        raise RuntimeError("the model is overloaded")

    async def go() -> None:
        t.on_fork = fail
        async with running(t.home) as d:
            d._queue.put_nowait(job())
            await until(lambda: t.main)
            await d._queue.join()
            assert not list(d.forks.folder.glob("fork-*"))

    asyncio.run(go())
    assert len(t.forks) == 1 and len(t.main) == 1
    assert "[Begun already]" in t.main[0] and "overloaded" in t.main[0] and "gh pr create" in t.main[0]
    assert "I have begun with the boats" in t.main[0] and "JOB-RESULT" in t.main[0]


def test_neither_says_what_the_other_has_said(told) -> None:
    t = told()
    answers: list[str] = []
    meanwhile, through = asyncio.Event(), asyncio.Event()

    async def fork(view, _prompt) -> None:
        await meanwhile.wait()
        answers.append(await t.send(view, "The boats are counted, there are twelve"))
        answers.append(await t.send(view, "There were two canoes as well"))
        await through.wait()

    async def go() -> None:
        t.on_fork = fork
        async with running(t.home) as d:
            d._queue.put_nowait(job())
            await until(lambda: t.forks)
            d._current_reply_channel = ROBIN
            assert await t.send(d, "Your twelve boats are counted already") == "sent"
            meanwhile.set()
            await until(lambda: len(answers) == 2)
            # The session is only stopped when it is about to say the same.
            assert await t.send(d, "Good night, sleep well tomorrow") == "sent"
            assert "canoes" in await t.send(d, "By the way, there were also two canoes")
            through.set()
            await until(lambda: t.main and d.forks.running is None)

    asyncio.run(go())
    assert "Not sent yet" in answers[0] and "twelve boats are counted already" in answers[0]
    assert answers[1] == "sent"


def test_only_one_merges_at_a_time(told) -> None:
    t = told()
    merge = {"tool_name": "Bash", "tool_input": {"command": "gh pr merge 12 --admin"}}
    seen: dict[str, dict] = {}

    async def fork(view, _prompt) -> None:
        seen["fork"] = await view._pretooluse_hook(merge, None, None)
        seen["main"] = await t.d._pretooluse_hook(merge, None, None)

    async def go() -> None:
        t.on_fork = fork
        async with running(t.home) as d:
            d._queue.put_nowait(job())
            await until(lambda: not list(d.forks.folder.glob("fork-*")) and t.forks)
            seen["later"] = await d._pretooluse_hook(merge, None, None)

    asyncio.run(go())
    assert seen["fork"] == {} and seen["later"] == {}
    why = seen["main"]["hookSpecificOutput"]["permissionDecisionReason"]
    assert "in the middle of a merge" in why and "fork-" in why


def test_a_job_from_a_group_keeps_its_bounds(told) -> None:
    """The gate is on the fork's turn and not on the session's, and the record joins
    nobody else's turn."""
    t = told(soul_pages=True)
    seen = {}
    group = ChannelRef("signal", f"group:{GROUP}", durable=True)

    async def fork(view, _prompt) -> None:
        seen["fork"], seen["main"] = view._current_group_acl, t.d._current_group_acl
        seen["audience"], seen["channel"] = view._turn_audience, view._current_reply_channel
        seen["notes"] = view._may_see_notes()
        await until(lambda: release.is_set())

    async def go() -> None:
        t.on_fork = fork
        async with running(t.home) as d:
            d._queue.put_nowait(job(channel=group, audience=soul.PUBLIC, may_look_up=True, may_search=True))
            await until(lambda: "notes" in seen)
            async with d._turn_lock:
                release.set()
                await until(lambda: d.forks._records)
                await t.home.message("just us now")
            await until(lambda: len(t.main) == 2)

    release = threading.Event()
    asyncio.run(go())
    assert isinstance(seen["fork"], signal_group.GroupTurnACL) and seen["main"] is None
    assert seen["audience"] == soul.PUBLIC and seen["channel"] == group and seen["notes"] is False
    assert "All done." not in t.main[0]
    assert "All done." in t.main[1] and "stays out of there" in t.main[1]


def test_a_record_joins_only_the_turn_of_whom_it_was_for(told) -> None:
    t = told(soul_pages=True)
    robin = t.d.address_book.lookup_by_id("robin")
    sam = PrincipalRecord(id="sam", display_name="Sam", channels=[PrincipalChannel("signal", GUEST, preferred=True)])
    t.d.address_book = AddressBook([robin, sam])
    know(t.home)

    async def go() -> None:
        d = t.d
        fork = session_fork.Fork("fork-1", job(), state="done", began=1.0, ended=2.0, words="Counted 12 boats.")
        d.forks._records.append(fork)
        await t.home.message("hi", sender=GUEST, name="Sam")
        await t.home.message("hi all", group=True)
        assert not any("12 boats" in p for p in t.main)
        await t.home.message("hi")
        assert "12 boats" in t.main[-1] and "between you and robin" in t.main[-1]
        await t.home.message("hi again")
        assert "12 boats" not in t.main[-1]

    asyncio.run(go())


def test_thoughts_fork_and_messages_do_not(told, tmp_path) -> None:
    t = told()

    def surface(front: str) -> SurfaceEvent:
        path = tmp_path / "s.md"
        path.write_text(f"---\n{front}\n---\n\ntype: status-chat\n")
        return SurfaceEvent(path=path)

    assert t.d.forks.takes(surface("type: insight"))
    assert t.d.forks.takes(surface("priority: action"))
    for kind in ("status-chat", "cut-off-requests", "mid-turn-recovered", "call-not-answered"):
        assert not t.d.forks.takes(surface(f"priority: action\ntype: {kind}"))
    assert not t.d.forks.takes(object())


def test_every_field_of_a_turn_is_a_forks_own(told) -> None:
    """A new ``_turn_…`` field of the daemon has to be in ``idle_turn_state``, or a fork
    would share it with the turn of the session."""
    d, idle = told().d, session_fork.idle_turn_state()
    of_a_turn = {k for k in vars(d) if k.startswith(("_turn_", "_current_"))} - {"_turn_lock"}
    assert of_a_turn <= set(idle)
    assert {k: vars(d)[k] for k in idle if k in vars(d)} == {k: v for k, v in idle.items() if k in vars(d)}


# -- the small parts -------------------------------------------------------------


@pytest.mark.parametrize("command, what", [
    ("gh pr merge 12 --squash", "a merge"),
    ("cd x && git push origin master", "a push to master"),
    ("git push origin HEAD:main; echo ok", "a push to master"),
    ("ssh host 'cd repo && bin/alice-deploy'", "a deploy"),
    ("echo '{}' > /state/worker/reload-requested", "a reload"),
    ("docker restart box", "a restart"),
    ("git push -u origin fix/main-menu", ""),
    ("git fetch origin master && git push origin feat/x", ""),
    ("gh pr view 12", ""),
])
def test_what_only_one_may_do(command, what) -> None:
    assert one_at_a_time.what_is_it("Bash", {"command": command}) == what


def test_a_reload_tool_counts_too() -> None:
    assert one_at_a_time.what_is_it("mcp__alice__request_worker_reload", {"reason": "x"}) == "a reload"
    assert not one_at_a_time.what_is_it("Read", {"file_path": "/state/worker/reload-requested"})


@pytest.mark.parametrize("command, post", [
    ('status-chat "It is live"', (None, "It is live")),
    ("cd x && /a/bin/status-chat --thread sam 'Hi Sam' && echo ok", ("sam", "Hi Sam")),
    ('status-chat --attach /tmp/a.png "Look"', (None, "Look")),
    ('status-chat "$(cat /tmp/x)"', (None, said.UNREADABLE)),
    ("status-chat 'unclosed", (None, said.UNREADABLE)),
    ("status-chat --react 👍", None),
    ("grep status-chat-x file", None),
    ("ls", None),
])
def test_a_post_in_the_console_is_read(command, post) -> None:
    assert said.in_command(command) == post


def test_said_only_tells_what_the_same_person_was_told() -> None:
    log = said.Said()
    log.add("main", "robin", "before the fork")
    log.begin("fork-1", log.now())
    log.add("main", "sam", "a secret of Sam")
    log.add("main", "robin", "tea is ready")
    assert [x.text for x in log.hold("fork-1", "robin", "anything")] == ["tea is ready"]
    assert log.hold("fork-1", "robin", "anything") == []
    line = log.add("fork-1", "robin", "the big ship arrives tomorrow morning")
    log.drop(line)
    assert log.hold("main", "robin", "the big ship arrives tomorrow morning") == []
