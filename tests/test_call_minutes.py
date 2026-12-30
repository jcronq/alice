"""The minutes after a phone call (alice_speaking/call_minutes.py) and what the console
notes for them (calls/journal.py). Everybody and everything said here is invented; nothing
is sent anywhere."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import time
import types

import httpx
import pytest

from alice_speaking import call_minutes, turn_runner as turn_runner_module
from alice_speaking.call_minutes import CallMinutesEvent, transcript
from alice_speaking.tools import messaging
from alice_speaking.tools.messaging import send_message_from_args
from alice_speaking.transports.base import DaemonContext
from core.kernel import KernelResult
from tests.test_signal_calls import FRAN, NIGHT, OLIVE, PAT, alice, book, folder, make, say, settings  # noqa: F401


def at(t):
    return dt.datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds")


class Desk:
    """Her daemon after calls with Pat. ``act`` is what she does in her turn."""

    def __init__(self, alice, folder, monkeypatch, tmp_path):
        self.alice, self.folder, self.monkeypatch = alice, folder, monkeypatch
        self.chat = tmp_path / "chat"
        self.chat.mkdir()
        folder.mkdir(parents=True, exist_ok=True)
        self.sent, self.prompts, self.events, self.n = [], [], [], 0
        self.fails = None
        alice.address_book = book()
        alice.cfg.speaking["quiet_hours"] = NIGHT           # it is night all day
        alice._dispatch_outbound = self._out
        monkeypatch.setattr(alice.events, "emit", lambda kind, **kw: self.events.append((kind, kw)))
        self.restart()

    def restart(self, **kw):
        self.alice._calls = c = make(self.folder, settings(**kw))
        c._chat_dir = lambda: self.chat
        return c.minutes

    @property
    def minutes(self):
        return self.alice._calls.minutes

    async def _out(self, channel, text, attachments=None, **kw):
        if self.fails:
            raise self.fails
        self.sent.append((channel.transport, channel.address, text, kw["bypass_quiet"]))

    def row(self, t, text, who="partner", **more):
        self.write(who, **{"from": who}, at=at(t), text=text, voice_mode="call", **more)
        return at(t)

    def write(self, thread, **row):
        with (self.chat / f".chat-{thread}.jsonl").open("a") as fh:
            fh.write(json.dumps(row) + "\n")

    def talk(self, began=-400, ended=-100, *, said="the boiler man comes on Friday", person="partner", **more):
        """A call, in seconds from now; ``ended=None``: they are still talking."""
        self.n += 1
        now = time.time()
        doc = {"id": f"talk-{self.n}", "person": person, "began": now + began, "opening": "", **more}
        if ended is not None:
            doc |= {"ended": now + ended, "closed": now + ended + 1, "why": "signal:remote_hangup", **more}
        path = self.folder / f"talk-{self.n}.json"
        path.write_text(json.dumps(doc))
        if said:
            self.row(now + began + 1, said, person)
        return path

    async def send(self, text="Our call: the boiler man comes on Friday.", to="partner", **more):
        """The real tool, as far as the daemon's door."""
        messaging._recent_sends.clear()
        got = await send_message_from_args({"recipient": to, "message": text, **more},
                                           address_book=self.alice.address_book, sender=self.alice._send_message)
        return got["content"][0]["text"]

    async def turns(self, act):
        """What the producer would hand out now, run by the real daemon and turn runner."""
        desk = self

        class Kernel:
            def __init__(self):
                self.stop = asyncio.Event()

            def interrupt(self):
                self.stop.set()

            async def run(self, prompt, spec, handlers=None):
                desk.prompts.append(prompt)
                run = asyncio.ensure_future(act())
                stop = asyncio.ensure_future(self.stop.wait())
                await asyncio.wait({run, stop}, return_when=asyncio.FIRST_COMPLETED)
                stop.cancel()
                if not run.done():
                    run.cancel()
                    await asyncio.wait({run})
                cut = run.cancelled()
                return KernelResult(text="" if cut else run.result(), session_id="s", usage=None, duration_ms=1,
                                    cost_usd=None, is_error=cut, num_turns=1, error="interrupted" if cut else None)

        self.monkeypatch.setattr(turn_runner_module, "make_kernel", lambda *_a, **_kw: Kernel())
        self.minutes.look()
        due = self.minutes.due(self.alice._surface_watcher.surface_dir)
        for entry in due:
            await self.minutes.handle(DaemonContext(self.alice), CallMinutesEvent(entry))
        return len(due)

    def outcomes(self):
        return [kw["outcome"] for kind, kw in self.events if kind == "call_minutes"]

    def later(self, secs):
        real = time.time
        self.monkeypatch.setattr(call_minutes.time, "time", lambda: real() + secs)


@pytest.fixture
def desk(alice, folder, monkeypatch, tmp_path):  # noqa: F811
    return Desk(alice, folder, monkeypatch, tmp_path)


def test_after_a_call_she_writes_them_the_minutes(desk):
    async def act():
        assert "sent" in await desk.send()
        assert "error" in await desk.send("And another thing.")          # one message
        return "-"

    async def go():
        path = desk.talk()
        assert await desk.turns(act) == 1
        assert desk.sent == [("signal", PAT, "Our call: the boiler man comes on Friday.", True)]      # at night too
        assert not path.exists() and "boiler man" in desk.prompts[0] and "Pat hung up" in desk.prompts[0]
        assert await desk.turns(act) == 0
        desk.restart()
        assert await desk.turns(act) == 0
        assert (desk.folder / "minutes.json").stat().st_mode & 0o777 == 0o600
        assert "boiler" not in (desk.folder / "minutes.json").read_text()
        assert desk.alice._current_turn_kind is None and desk.minutes.writing is None

    asyncio.run(go())
    assert desk.outcomes() == ["sent"]


def test_nothing_worth_noting_is_not_a_missed_reply(desk):
    async def act():
        return "-"

    async def go():
        desk.talk(said="hello, just a test")
        assert await desk.turns(act) == 1 and await desk.turns(act) == 0

    asyncio.run(go())
    assert desk.sent == [] and desk.outcomes() == ["nothing worth noting"]
    assert not {"missed_reply", "silent_turn"} & {kind for kind, _ in desk.events}


def test_no_turn_at_all(desk):
    """Nobody said a word, it is switched off, it is no person to write to, or far too late."""
    async def act():
        raise AssertionError("no turn")

    async def go():
        desk.talk(said="")
        assert await desk.turns(act) == 1
        desk.talk(person="banned")
        assert await desk.turns(act) == 1
        desk.restart(minutes=False)
        desk.talk()
        assert await desk.turns(act) == 1
        desk.restart()
        desk.talk(-90000, -80000)
        assert await desk.turns(act) == 0

    asyncio.run(go())
    assert desk.outcomes() == ["nothing was said", "nobody to write to", "switched off"]
    assert not list(desk.folder.glob("talk-*"))


@pytest.mark.parametrize("to", ["owner", "friend", FRAN, OLIVE, "group:abc="])
def test_to_nobody_else(desk, to):
    async def act():
        assert "error" in await desk.send(to=to)
        assert "error" in await desk.send(attachments=["/etc/hostname"])
        assert "error" in await desk.send("word " * 500)
        assert "sent" in await desk.send(to="self")
        return "-"

    async def go():
        desk.talk()
        await desk.turns(act)

    asyncio.run(go())
    assert [s[1] for s in desk.sent] == [PAT]


def test_a_minute_after_the_end_and_after_its_last_turn(desk):
    async def act():
        await desk.send()
        return "-"

    async def go():
        desk.talk(-300, -20)
        assert await desk.turns(act) == 0
        desk.later(50)
        surfaces = desk.alice._surface_watcher.surface_dir
        surfaces.mkdir(parents=True, exist_ok=True)
        (surfaces / "x.md").write_text("---\ntype: status-chat\nvoice_mode: call\n---\nwhat about the car?\n")
        assert await desk.turns(act) == 0
        (surfaces / "x.md").unlink()
        (surfaces / "y.md").write_text("---\ntype: status-chat\n---\nvoice_mode: call\n")          # only typed
        assert await desk.turns(act) == 1

    asyncio.run(go())


def test_calls_soon_after_one_another_are_one(desk):
    async def act():
        await desk.send(to="self")
        return "-"

    async def go():
        desk.talk(-500, -300, said="the first thing")
        open_ = desk.talk(-280, None, said="the second thing")
        desk.minutes.look()
        assert await desk.turns(act) == 0                         # they are talking
        open_.write_text(json.dumps({**json.loads(open_.read_text()), "ended": time.time() - 61,
                                     "closed": time.time() - 61, "why": "alice_hung_up"}))
        desk.talk(-400, -90, said="something of Olive's", person="owner")
        desk.chat.joinpath(".chat-owner.jsonl").rename(desk.chat / ".chat.jsonl")
        assert await desk.turns(act) == 2

    asyncio.run(go())
    [pat] = [p for p in desk.prompts if "the first thing" in p]
    assert "the second thing" in pat and "2 calls" in pat and "Olive" not in pat
    assert sorted(s[1] for s in desk.sent) == sorted([PAT, OLIVE])


@pytest.mark.parametrize("sending", [False, True])
def test_a_new_call_goes_first(desk, sending):
    """The turn ends at once, unless the message is just leaving."""
    first = True

    async def act():
        nonlocal first
        if not first:
            assert "sent" in await desk.send()
            return "-"
        first = False
        desk.talk(-1, None, said="and the garden gate")
        if sending:
            async def slow(channel, text, attachments=None, **kw):
                say(desk.folder, op="talk")
                await asyncio.sleep(0.3)
                desk.sent.append((channel.transport, channel.address, text, True))
            desk.alice._dispatch_outbound = slow
            await desk.send()
            desk.alice._dispatch_outbound = desk._out
        else:
            say(desk.folder, op="talk")
            desk.minutes.look()
            assert "error" in await desk.send()                   # too late for that now
        await asyncio.sleep(30)

    async def go():
        desk.alice._calls.listen()
        desk.talk()
        t = time.monotonic()
        assert await desk.turns(act) == 1
        assert time.monotonic() - t < 3 and len(desk.sent) == sending
        assert await desk.turns(act) == 0
        desk.later(100)
        path = desk.folder / "talk-2.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "ended": time.time() - 100,
                                    "closed": time.time() - 99, "why": ""}))
        assert await desk.turns(act) == 1
        desk.alice._calls.close()

    asyncio.run(go())
    assert "garden gate" in desk.prompts[1] and ("boiler" in desk.prompts[1]) is not sending
    assert len(desk.sent) == 1 + sending
    assert desk.outcomes() == ["sent" if sending else "after the next call", "sent"]


@pytest.mark.parametrize("when", ["before", "writing", "sending"])
def test_a_restart_neither_loses_them_nor_sends_them_twice(desk, when):
    async def cut_off():
        if when == "sending":
            async def stuck(*_a, **_kw):
                await asyncio.sleep(30)
            desk.alice._dispatch_outbound = stuck
            await desk.send()
        await asyncio.sleep(30)
        return ""

    async def act():
        await desk.send()
        return "-"

    async def go():
        desk.talk()
        desk.minutes.look()
        if when != "before":
            turn = asyncio.ensure_future(desk.turns(cut_off))
            await asyncio.sleep(0.2)
            turn.cancel()
            await asyncio.wait({turn})
        desk.alice._dispatch_outbound = desk._out
        desk.restart()
        assert await desk.turns(act) == (when != "sending")       # she can't know whether that one left

    asyncio.run(go())
    assert len(desk.sent) == (when != "sending")


def test_what_did_not_leave_is_tried_again(desk):
    async def act():
        await desk.send()
        return "here are the minutes"

    async def go():
        desk.talk()
        desk.fails = httpx.ConnectError("signal-cli is being restarted")
        assert await desk.turns(act) == 1 and await desk.turns(act) == 0
        desk.later(70)
        assert await desk.turns(act) == 1
        assert "nothing was sent" in desk.prompts[1] and "nothing was sent" not in desk.prompts[0]
        desk.later(140)
        assert await desk.turns(act) == 1                         # the third time is the last
        desk.later(300)
        assert await desk.turns(act) == 0
        desk.talk(400 - 700)
        desk.fails = httpx.ReadTimeout("no answer")               # it may have left
        assert await desk.turns(act) == 1
        desk.later(600)
        assert await desk.turns(act) == 0

    asyncio.run(go())
    assert desk.outcomes() == ["again", "again", "given up", "unsure"]


def test_long_after_the_call_the_night_counts_again(desk):
    async def act():
        await desk.send()
        return "-"

    async def go():
        desk.talk(-8000, -7000)
        await desk.turns(act)

    asyncio.run(go())
    assert desk.sent[0][3] is False


def test_the_producer_hands_it_out_once(desk, monkeypatch):
    monkeypatch.setattr(call_minutes, "POLL_S", 0.02)

    async def go():
        desk.talk()
        ctx = types.SimpleNamespace(_stop=asyncio.Event(), _queue=asyncio.Queue(),
                                    _surface_watcher=desk.alice._surface_watcher)
        task = desk.minutes.producer(ctx)
        await asyncio.sleep(0.3)
        assert ctx._queue.qsize() == 1
        task.cancel()

    asyncio.run(go())
    assert desk.alice._registry.lookup(CallMinutesEvent) is not None


def test_a_console_that_never_came_back(desk):
    async def go():
        desk.talk(-3700, None)
        desk.minutes.look()
        assert desk.minutes.on_the_phone
        desk.talk(-5000, None)
        (desk.folder / "talk-1.json").unlink()
        desk.minutes.look()
        assert not desk.minutes.on_the_phone and desk.minutes._load()

    asyncio.run(go())


def test_what_she_is_told_was_said():
    t = 1_800_000_000.0
    call = {"began": t, "ended": t + 300, "closed": t + 303, "why": "signal:RemoteHangup",
            "opening": "Hi Pat, the parcel came."}
    one, two, typed, last = (at(t + s) for s in (10, 20, 30, 290))
    hers = {"from": "alice", "kind": "reply", "turn_id": "x"}
    rows = [
        {"from": "partner", "at": at(t - 500), "text": "an earlier call", "voice_mode": "call"},
        {"from": "partner", "at": one, "text": "when is the dentist?", "voice_mode": "call", "speaker": "pat"},
        {**hers, "by": "quick", "at": one, "in_reply_to": one, "text": "I'll look.", "owed": True},
        {"from": "partner", "at": typed, "text": "something typed"},
        {**hers, "at": typed, "in_reply_to": typed, "text": "an answer to that"},
        {**hers, "at": typed, "in_reply_to": one, "also_in_reply_to": [typed], "text": "an answer to both"},
        {**hers, "at": two, "in_reply_to": one, "text": "Tuesday at …", "cut": True},
        {"from": "partner", "at": two, "text": "and buy\nmilk", "voice_mode": "call", "speaker": "unknown"},
        {"from": "alice", "kind": "reply", "at": two, "in_reply_to": two, "text": "https://example.com/milk"},
        {"from": "partner", "at": last, "text": "bye", "voice_mode": "call", "speaker": "probably:pat"},
        {"from": "partner", "at": last, "text": "tschüs", "voice_mode": "call"},
        {**hers, "at": at(t + 310), "in_reply_to": last, "text": "Milk is ordered."},
    ]
    head, *lines = transcript(rows, [call], "Pat").splitlines()
    assert "5 minutes; Pat hung up" in head
    assert lines == [
        "you, when they picked up: Hi Pat, the parcel came.",
        "Pat: when is the dentist?",
        "you: I'll look. [promised to look into it]",
        "you: Tuesday at … (cut off there)",
        "somebody: and buy / milk",
        "you, in writing in the console's chat: https://example.com/milk",
        "probably Pat: bye",
        "somebody: tschüs",
        "you, but the call was over by then, so they may not have heard it: Milk is ordered.",
    ]
    assert transcript(rows[:1], [call], "Pat") == ""


# -- the console's part ---------------------------------------------------------


def test_the_console_notes_when_somebody_was_on_the_phone(monkeypatch, tmp_path):
    pytest.importorskip("numpy")
    from tests import test_alice_console_calls as console

    journal = console.importlib.import_module("backend.calls.journal")
    fixture = getattr(console.house, "__wrapped__", None) or console.house.__pytest_wrapped__.obj
    houses = fixture(monkeypatch, tmp_path)
    h = next(houses)

    def talks():
        return [json.loads(p.read_text()) for p in h.folder.glob(journal.FILES)]

    async def go():
        (h.folder / "talk-old.json").write_text(json.dumps({"id": "talk-old", "person": "sam", "began": 1.0}))
        async with h:
            [old] = talks()                                       # the console crashed during that one
            assert old["why"] == "crash" and old["closed"] >= old["ended"] > 1
            (h.folder / "talk-old.json").unlink()
            line = await h.signal.ring(7, number=console.STRANGER)
            await asyncio.sleep(0.2)
            assert talks() == []
            line = await h.signal.ring(8, number=console.SAM)
            await h.answered(line)
            [doc] = talks()
            assert doc["person"] == "sam" and "ended" not in doc
            h.signal.end(8, "remote_hangup")
            await h.over()
            [doc] = talks()
            assert doc["began"] < doc["ended"] <= doc["closed"] and doc["why"] == "signal:remote_hangup"

    console.run(go())
    houses.close()


# -- a private call ---------------------------------------------------------------------


@pytest.mark.parametrize("words, waits", [({"q": "the boiler is haunted", "h": "So it is"}, 0), ({}, 0), (None, call_minutes.WAITS)])
def test_the_minutes_of_a_private_call(desk, monkeypatch, words, waits):
    """The words come from the console, and no log has any. If it doesn't answer, she waits for it
    a few minutes, and then writes them from memory."""
    from alice_speaking.call_private import SAID

    asked, private = [], []

    async def ask(**req):
        asked.append(req)
        return {} if req["op"] == "words" and words is None else {"ok": True, "words": words or {}}

    async def act():
        private.append(desk.alice.turn_runner._private)
        await desk.send()
        return "-"

    monkeypatch.setattr(desk.alice._calls, "_ask", ask)
    monkeypatch.setattr("alice_speaking.call_private.TRY_S", (0.0,))
    desk.talk(said="")
    t = desk.row(time.time() - 390, SAID, client_id="q")
    desk.write("partner", **{"from": "alice"}, at=at(time.time() - 385), id="h", text=SAID, kind="reply", in_reply_to=t, by="quick")

    async def go():
        for n in range(waits):
            await desk.turns(act)
            assert desk.sent == [] and desk.prompts == []
            desk.later(60 * (n + 2))
        await desk.turns(act)

    asyncio.run(go())
    [prompt] = desk.prompts
    assert ("haunted" in prompt and "you: So it is" in prompt) is bool(words) and "The call was private" in prompt
    assert (SAID in prompt) is not bool(words) and private == [True] and len(desk.sent) == 1
    assert "haunted" not in json.dumps(desk.events, default=str) and "haunted" not in (desk.folder / "minutes.json").read_text()
    assert asked[-1]["op"] == "told" and asked[-1]["calls"] == ["talk-1"]
