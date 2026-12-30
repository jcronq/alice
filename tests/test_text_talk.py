"""A text conversation for local apps, both ends: the real console part, the real daemon with
its consumer and turn runner, and a given kernel and quick model. Everything said here is
invented; ``CANARIES`` must not be found in anything that is written down.
"""
from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import logging
import pathlib
import types

import pytest

pytest.importorskip("alice_speaking")

from alice_speaking import call_private, soul, text_talk  # noqa: E402
from alice_speaking import turn_runner as turn_runner_module  # noqa: E402
from alice_speaking.call_answer import CallAnswer  # noqa: E402
from alice_speaking.transports.base import DaemonContext  # noqa: E402
from alice_speaking.turn_runner import thinking_for_voice_mode  # noqa: E402
from core.kernel import KernelResult  # noqa: E402
from tests.test_alice_console_text_talk import App, House, door, folder, link, run, talk, until  # noqa: E402,F401
from tests.test_signal_calls import OLIVE, PAT, alice, book, write  # noqa: E402,F401

CANARIES = ("marzipan", "lighthouse", "zebra")
OPEN = {"op": "open", "person": "owner", "conversation": "c-1"}
SECRET = "The spare key hangs behind the blue marzipan barrel in the shed."


class Whole(House):
    """Console and daemon. ``acts``: what she does in her turns, in order."""

    def __init__(self, folder, alice, monkeypatch, *says, allow=("owner",)):  # noqa: F811
        super().__init__(folder, *says)
        self.alice, self.kernels, self.events, self.acts = alice, [], [], []
        alice.address_book = book()
        alice._personae = types.SimpleNamespace(user=types.SimpleNamespace(name="owner"), agent=types.SimpleNamespace(name="Alice"))
        s = alice.cfg.speaking
        s["soul_pages"], s["cue_runner"] = True, {"private_principals": ["owner"]}
        s["text_talk"] = {"socket": str(self.sock), "allow": list(allow), "quick": "some-model", "numbers": {"tempo": 5}}
        pages = alice.cfg.mind_dir / "soul/people"
        pages.mkdir(parents=True, exist_ok=True)
        (pages / "owner.md").write_text("OWN PAGE")
        (pages.parent / "public.md").write_text("PUBLIC PAGE")
        self.outbound = folder / "outbound.jsonl"
        self.fresh()
        monkeypatch.setattr(alice.events, "emit", lambda kind, **kw: self.events.append((kind, kw)))
        whole = self

        class Kernel:
            def __init__(self, emitter):
                self.stop, self.emitter, self.prompt = asyncio.Event(), emitter, ""

            def interrupt(self):
                self.stop.set()

            async def run(self, prompt, spec, handlers=None):
                self.prompt, self.spec = prompt, spec
                whole.kernels.append(self)
                [self.on] = [h for h in handlers if isinstance(h, CallAnswer)]
                self.handlers = handlers
                act = whole.acts.pop(0) if whole.acts else None
                broke = False
                if act is not None:
                    job = asyncio.ensure_future(act(self.on, self) if callable(act) else write(self.on, "a1", act))
                    stop = asyncio.ensure_future(self.stop.wait())
                    await asyncio.wait({job, stop}, return_when=asyncio.FIRST_COMPLETED)
                    stop.cancel()
                    if not job.done():
                        job.cancel()
                        await asyncio.wait({job})
                    else:
                        broke = job.result() == "broke"
                for h in handlers:
                    await h.on_result(types.SimpleNamespace(is_error=broke, session_id="s", usage=None))
                return KernelResult(text="", session_id="s", usage=None, duration_ms=1, cost_usd=None, is_error=broke, num_turns=1,
                                    error="API error" if broke else None)

        monkeypatch.setattr(turn_runner_module, "make_kernel", lambda _b, emitter, **_kw: Kernel(emitter))

    def fresh(self):
        """The daemon's part, as after a start."""
        a = self.alice
        self.talks = a._text_talks = text_talk.TextTalks(
            folder=self.folder, speaking=a.cfg.speaking, book=a.address_book, calls=a._calls, turn_log=a.cfg.turn_log_path,
            outbound=self.outbound)
        a._registry._by_event_type[text_talk.TextTurn] = self.talks

    def write_policy(self):
        self.talks.write_policy()

    async def daemon_starts(self):
        ctx = DaemonContext(self.alice)
        self._tasks = [self.talks.producer(ctx), asyncio.create_task(self.alice._consumer())]
        await until((self.folder / "talk.sock").exists)

    async def daemon_stops(self):
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def __aenter__(self):
        self.write_policy()
        await self.daemon_starts()
        await self.start()
        return self

    async def __aexit__(self, *_exc):
        await self.stop()
        await self.daemon_stops()

    async def kernel(self, n):
        return (await until(lambda: len(self.kernels) >= n and self.kernels))[n - 1]

    def log(self):
        with contextlib.suppress(FileNotFoundError):
            return [json.loads(row) for row in self.alice.cfg.turn_log_path.read_text().splitlines()]
        return []


@pytest.fixture
def whole(folder, alice, monkeypatch):  # noqa: F811
    return lambda *says, **kw: Whole(folder, alice, monkeypatch, *says, **kw)


async def opened(h, **more):
    a = await h.app().__aenter__()
    a.send({**OPEN, **more})
    await until(lambda: a.ops("opened", "error"))
    return a


# -- both together -------------------------------------------------------------------------


def test_a_conversation(whole):
    async def go():
        async with whole("Hey you.", "ASK: Let me check.") as h:
            h.acts = ["<page>We painted the fence today. I said: green suits you.</page><say>not now</say>", "-",
                      "<say>Thursday at nine.</say>"]
            a = await opened(h, place="on the terrace")
            first = await h.kernel(1)
            await until(lambda: h.door.talk.page)
            assert "hasn't written anything yet" in first.prompt and "OWN PAGE" in first.prompt and "on the terrace" in first.prompt
            assert "no page yet" in first.prompt and "word for word" in first.prompt
            a.say("Hi there")
            await a.done()
            assert "green suits you" in h.asked[0][1] and a.says() == ["Hey you."]      # in the first turn nothing is said
            second = await h.kernel(2)
            assert "Olive: Hi there" in second.prompt and "you (quick part): Hey you." in second.prompt
            a.say("When is the dentist?")
            await until(lambda: a.says(later=True) == ["Thursday at nine."])
            third = await h.kernel(3)
            assert "Hi there" not in third.prompt            # she knows that already
            assert '"When is the dentist?"' in third.prompt and "[promised]" in third.prompt
            await until(lambda: a.ops("looking")[-1]["on"] is False)

    run(go())


def test_she_may_what_she_may_in_the_direct_chat(whole):
    seen = {}

    async def go():
        async with whole() as h:
            async def act(on, _k):
                d = h.alice
                seen.update(notes=d._may_see_notes(), audience=d._turn_audience, private=d._calls.private_turn,
                            asker=d._calls.asker, live=d._calls._turn.live, group=d._current_group_acl, kind=d._current_turn_kind)

            h.acts = [act]
            before = h.alice._current_turn_kind
            await opened(h)
            await until(lambda: h.alice._calls._answering is None and seen)
            assert seen == {"notes": True, "private": True, "audience": soul.Audience("person", "owner", True), "asker": "owner",
                            "live": True, "group": None, "kind": "text"}
            await until(lambda: h.alice._current_turn_kind == before)

    run(go())
    assert thinking_for_voice_mode("text") == "off"


def test_an_answer_when_the_quick_one_is_down(whole):
    async def go():
        async with whole(RuntimeError("x")) as h:
            h.acts = [None, "<say>It's me, slower. All good here.</say>"]
            a = await opened(h)
            a.say("you there?")
            await until(lambda: a.says(later=True) == ["It's me, slower.", "All good here."])
            assert "answer it yourself" in (await h.kernel(2)).prompt

    run(go())


def test_if_she_forgets_how_it_is_done(whole):
    async def go():
        async with whole("ASK: Let me check.") as h:
            h.acts = [None, "It's on Thursday."]
            a = await opened(h)
            a.say("when?")
            await until(lambda: a.says(later=True) == ["It's on Thursday."])

    run(go())


@pytest.mark.parametrize("trouble", ["raises", "broke"])
def test_a_turn_that_broke_runs_again_once(whole, trouble):
    async def fails(_on, _k):
        if trouble == "raises":
            raise RuntimeError(SECRET)
        return "broke"

    async def go():
        async with whole("ASK: Let me check.", "ASK: And again.") as h:
            h.acts = [None, fails, "<say>Found it.</say>", fails, fails]
            a = await opened(h)
            a.say("where?")
            await until(lambda: a.says(later=True) == ["Found it."])
            assert "where?" in (await h.kernel(3)).prompt
            a.say("and now?")
            await until(lambda: len(a.says(later=True)) == 2)
            assert "broken" in a.says(later=True)[-1]

    run(go())


# -- one after the other -------------------------------------------------------------------------


def test_what_he_writes_comes_before_numbers(whole, monkeypatch):
    from backend.text_talk import numbers

    monkeypatch.setattr(numbers, "SOONEST_S", 0.05)

    async def long(on, _k):
        await asyncio.sleep(20)

    async def go():
        async with whole("ASK: Let me check.") as h:
            h.acts = [None, long, "<say>Here.</say>"]
            a = await opened(h)
            await h.kernel(1)
            a.send({"op": "aside", "text": "round two"})
            a.send({"op": "numbers", "numbers": [{"name": "tempo", "value": 70, "trend": "up"}]})
            assert "tempo 70 (up)" in (await h.kernel(2)).prompt
            a.say("where is it?")
            await until(lambda: a.says(later=True) == ["Here."])
            k = await h.kernel(3)
            assert "round two" in k.prompt and "where is it?" in k.prompt      # the turn that was ended knew it, this one must

    run(go())


def test_never_mind_ends_her_turn_and_she_knows_what_she_did(whole):
    async def orders(on, _k):
        await on.on_tool_use("Bash", {"command": "order lamp", "description": "order the lamp"}, "t")
        await on.on_tool_result("t", "ok", False)
        await asyncio.sleep(20)

    async def go():
        async with whole("ASK: On it.", "DROP: Okay.") as h:
            h.acts = [None, orders]
            a = await opened(h)
            a.say("order the lamp")
            await h.kernel(2)
            await until(lambda: h.alice._calls._answering is not None and h.alice._calls._answering.did)
            a.say("no, leave it")
            k = await h.kernel(3)
            assert "Done already before you were interrupted" in k.prompt and "no, leave it" in k.prompt
            assert not a.says(later=True)

    run(go())


# -- restarts ----------------------------------------------------------------------------------------


def test_the_daemon_restarts(whole):
    async def slow(_on, _k):
        await asyncio.sleep(20)

    async def go():
        async with whole("ASK: Let me check.", "Mhm.") as h:
            h.acts = [None, slow]
            a = await opened(h)
            a.say("where is the key?")
            await h.kernel(2)
            await h.daemon_stops()
            a.say("hello?")
            await a.done(2)
            h.fresh()
            h.acts = ["<say>In the shed.</say>"]
            await h.daemon_starts()
            await until(lambda: a.says(later=True) == ["In the shed."])
            k = await h.kernel(3)
            assert "where is the key?" in k.prompt and "hello?" in k.prompt
            a.send({"op": "end"})
            await until(lambda: h.log())
            assert h.log()[0]["inbound"] == "(a text conversation, 1 min, 2 messages)"

    run(go())


def test_the_console_restarts_and_the_conversation_goes_on(whole):
    async def go():
        async with whole("Hey.", "Still here.") as h:
            async def slow(on, _k):
                await asyncio.sleep(0.3)
                await write(on, "a1", "<say>By the way, tea's ready.</say>")

            h.acts = [None, slow]
            a = await opened(h)
            a.say("hi")
            await h.kernel(2)
            await h.stop()
            await until(lambda: a.ops("closed"))
            await h.start()
            b = await opened(h)
            await until(lambda: b.says(later=True) == ["By the way, tea's ready."])     # begun for the old one
            b.say("you there?")
            await b.done()
            assert [m["content"] for m in h.asked[-1][2]] == ["hi", "Hey.\nBy the way, tea's ready.", "you there?"]
            assert not h.log()
            b.send({"op": "end"})
            await until(lambda: h.log())
            assert len(h.log()) == 1 and "2 messages" in h.log()[0]["inbound"]

    run(go())


def test_a_console_that_doesnt_come_back(whole, monkeypatch):
    monkeypatch.setattr(text_talk, "GRACE_S", 0.1)

    async def go():
        async with whole("Hey.") as h:
            a = await opened(h)
            a.say("hi")
            await h.kernel(2)
            await h.stop()
            await until(lambda: h.log())
            assert "1 message)" in h.log()[0]["inbound"] and not h.talks._talks
            await h.start()

    run(go())


def test_the_last_words_of_an_old_one_dont_end_the_one_that_is_on(whole):
    """The app closed and opened again while the daemon was away; the old line comes second."""
    async def line(h, **hello):
        r, w = await asyncio.open_unix_connection(str(h.folder / "talk.sock"))
        w.write(json.dumps({"op": "open", "person": "owner", "conversation": "c-1", "began": 0, **hello}).encode() + b"\n")
        assert json.loads(await r.readline())["ok"] is True
        return r, w

    async def go():
        async with whole() as h:
            _, new = await line(h, run="new")
            [talk_] = h.talks._talks.values()
            _, old = await line(h, run="old", over=True)
            assert h.talks._talks["owner", "c-1"] is talk_ and talk_.run == "new" and not talk_.over
            assert talk_.w is not None and not talk_.w.is_closing()
            old.write(json.dumps({"op": "turn", "n": 1, "kind": "over", "page": False, "owed": [], "numbers": [], "messages": 1,
                                  "lines": [{"i": 1, "by": "them", "text": "good night"}]}).encode() + b'\n{"op": "end"}\n')
            assert "good night" in (await h.kernel(1)).prompt
            await until(lambda: h.log())
            assert list(h.talks._talks.values()) == [talk_] and not talk_.over
            new.close()
            old.close()

    run(go())


# -- the end ----------------------------------------------------------------------------------------------


def test_at_the_end_she_knows_the_last_words_and_nothing_is_sent(whole, monkeypatch):
    sent = []

    async def go():
        async with whole("Hey.", ["Sleep well. ", 0.3, "And drink something."]) as h:
            async def dispatch(*args, **_kw):
                sent.append(args)

            monkeypatch.setattr(h.alice, "_dispatch_outbound", dispatch)
            gate = asyncio.Event()

            async def slow(on, _k):
                await gate.wait()
                await write(on, "a1", "<say>One more thing!</say><page>x</page>")

            h.acts = [None, slow, "<say>Good night!</say> Good night!"]
            a = await opened(h)
            a.say("hi")
            await h.kernel(2)
            a.say("I'm off to bed")
            await until(lambda: "Sleep well." in a.says())
            a.send({"op": "end"})
            await until(lambda: a.ops("closed"))
            gate.set()
            k = await h.kernel(3)
            assert "The conversation is over" in k.prompt and "I'm off to bed" in k.prompt and "Sleep well." in k.prompt
            assert "<page>" not in k.prompt and "nothing is sent because it has ended" in k.prompt
            await until(lambda: h.log())
            await until(lambda: h.alice._calls._answering is None)
            assert a.says() == ["Hey.", "Sleep well."] and not sent
            assert not [e for e, _ in h.events if e in ("missed_reply", "silent_turn")]

    run(go())


@pytest.mark.parametrize("change", [{"allow": []}, {"allow": ["partner"]}, {"socket": ""}, None])
def test_the_setting_is_taken_away(whole, change):
    async def go():
        async with whole("Hey.") as h:
            h.acts = [None, "-"]
            a = await opened(h)
            a.say("hi")
            await a.done()
            await h.kernel(2)
            s = h.alice.cfg.speaking
            s["text_talk"] = {**s["text_talk"], **change} if change is not None else None
            h.talks.write_policy()
            await until(lambda: a.ops("closed"))
            assert a.ops("over")[0]["why"] in ("switched_off", "not_allowed")
            assert not h.talks._talks and len(h.log()) == 1 and len(h.kernels) == 2

    run(go())


# -- who may -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("allow", [[], None, "owner", ["Olive"], ["banned"], ["agent"], ["mailer"], ["nobody"]])
def test_only_listed_people_by_id(alice, allow):  # noqa: F811
    s = {"text_talk": {"socket": "/x/y.sock", "allow": allow}}
    assert text_talk.allowed_people(s, book()) == []


def test_off_by_default_and_leaves_no_trace(cfg, tmp_path):
    t = text_talk.TextTalks(folder=tmp_path / "text", speaking=cfg.speaking, book=book(), calls=None)
    t.write_policy()
    assert not (tmp_path / "text").exists()


def test_the_console_lets_in_whom_the_daemon_doesnt(whole):
    async def go():
        async with whole() as h:
            doc = json.loads((h.folder / "policy.json").read_text())
            doc["people"].append({"id": "partner", "name": "Pat"})
            (h.folder / "policy.json").write_text(json.dumps(doc))
            await asyncio.sleep(0.1)
            a = await opened(h, person="partner")
            assert a.errors == ["not_allowed"] and not h.kernels

    run(go())


def test_numbers_in_the_settings():
    assert text_talk.number_steps({"text_talk": {"numbers": {"tempo": 5, "x": 0, "y": "3", "z": True, "a\nb": 1, "": 1, "far": 100}}}) == {
        "tempo": 5, "far": 100}


# -- nothing of it anywhere ---------------------------------------------------------------------------------------


def test_no_words_of_it_in_anything_written_down(whole, folder, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)

    async def act(on, k):
        for e, kw in (("assistant_text", {"text": SECRET}), ("tool_use", {"name": "Grep", "input": {"pattern": "marzipan"}}),
                      ("tool_result", {"content": SECRET, "is_error": False}), ("result", {"result": SECRET})):
            k.emitter.emit(e, turn_id="t", **kw)
        for h in k.handlers:
            await h.on_tool_use("Grep", {"pattern": "marzipan"}, "u")
            await h.on_tool_result("u", SECRET, False)
        await write(on, "a1", f"<say>{SECRET}</say><page>{SECRET}</page><hint>zebra</hint>")

    async def breaks(_on, _k):
        raise RuntimeError(SECRET)

    async def go():
        async with whole(f"ASK: {SECRET}", RuntimeError("zebra")) as h:
            h.alice.cfg.speaking["status_chat_trace"] = True
            h.acts = [act, act, breaks, breaks]
            a = await opened(h, place="by the lighthouse", conversation="lighthouse-1")
            a.say("Where is the marzipan, by the lighthouse?")
            await until(lambda: a.says(later=True))
            a.send({"op": "aside", "text": "zebra"})
            a.say("zebra zebra")
            await h.kernel(4)
            a.send({"op": "end"})
            await until(lambda: h.log())
            await asyncio.sleep(0.3)
            assert [set(r) and r["inbound"] for r in h.log()] == ["(a text conversation, 1 min, 2 messages)"]
            assert h.log()[0]["outbound"] is None
            assert ("text_talk", {"state": "over", "person": "owner", "minutes": 1, "messages": 2}) in h.events
            for text in (json.dumps(h.events, default=str), caplog.text):
                assert not [c for c in CANARIES if c in text.lower()]
            seen = 0
            for root in (folder, h.alice.cfg.mind_dir, h.alice.cfg.state_dir):
                for p in pathlib.Path(root).rglob("*"):
                    if p.is_file():
                        seen += 1
                        assert not [c for c in CANARIES if c in p.read_text(errors="replace").lower()], p
            assert seen and not list((h.alice.cfg.mind_dir / "inner").rglob("*surface*/*.md"))
            assert SECRET not in repr(text_talk.TextTurn(text_talk.Talk(None, SECRET, SECRET, 0)))

    run(go())


def test_a_broken_line_from_the_console_leaves_no_words(whole, caplog):
    caplog.set_level(logging.DEBUG)

    async def go():
        async with whole() as h:
            for bad in (b'{"op": "turn", "lines": "marzipan"}', b'"marzipan"', b"[" * 200_000 + b"marzipan"):
                r, w = await asyncio.open_unix_connection(str(h.folder / "talk.sock"))
                w.write(json.dumps({"op": "open", "person": "owner", "conversation": "c-1", "run": "r", "began": 0}).encode() + b"\n")
                await r.readline()
                w.write(bad + b"\n")
                assert await r.read() == b""
                w.close()
            await asyncio.sleep(0.05)
        assert "marzipan" not in caplog.text and "exception" not in caplog.text.lower()

    run(go())


def test_a_full_disk_doesnt_stop_the_daemon(whole, monkeypatch):
    """The daemon shuts down when one of its sources ends."""
    async def go():
        async with whole("Hey.") as h:
            a = await opened(h)
            a.say("hi")
            await h.kernel(2)

            def full(_turn):
                raise OSError(28, "No space left on device")

            monkeypatch.setattr(h.alice.turns, "append", full)
            h.alice.cfg.speaking["text_talk"] = None
            h.talks.write_policy()
            await until(lambda: a.ops("closed"))
            await asyncio.sleep(0.05)
            assert not h._tasks[0].done()

    run(go())


def test_what_was_shown_and_what_wasnt():
    row = {"i": 1, "by": "big", "text": "Sorry, nothing."}
    assert "wasn't shown" in text_talk._line({**row, "shown": False}, "Olive")
    assert "wasn't shown" not in text_talk._line(row, "Olive") and "Sorry, nothing." in text_talk._line(row, "Olive")


@pytest.mark.parametrize("tool, given, ok", [
    ("mcp__alice__append_note", {"text": "He said the spare key hangs behind the blue marzipan barrel"}, True),
    ("mcp__alice__append_note", {"text": "please water the seven tall plants on Sunday, he says"}, True),
    ("Write", {"file_path": "/x.md", "content": SECRET}, False),
    ("Bash", {"command": f"status-chat '{SECRET}'"}, False),
    ("Bash", {"command": "status-chat 'Plants: Sunday.'"}, True),
    ("Bash", {"command": "ls"}, True),
    ("mcp__alice__send_message", {"recipient": "owner", "message": SECRET}, True)])
@pytest.mark.parametrize("when", ["during", "after"])
def test_she_may_note_it_and_not_copy_it_where_others_see_it(whole, tool, given, ok, when):
    async def go():
        async with whole("Sure.") as h:
            async def ask():
                got = await h.alice._pretooluse_hook({"tool_name": tool, "tool_input": given}, "t", None)
                return "hookSpecificOutput" not in got

            async def act(on, _k):
                await write(on, "a1", f"<say>{SECRET}</say>")
                verdict.append(await ask())

            verdict = []
            h.acts = [None, act]
            a = await opened(h)
            a.say("please water the seven tall plants on Sunday")
            await until(lambda: verdict)
            await until(lambda: h.alice._calls._answering is None)
            if when == "after":
                verdict = [await ask()]
            assert verdict == [ok]
            # Whose the notes of the turn are is known. It makes none by itself.
            assert not list((h.alice.cfg.mind_dir / "inner").rglob("notes/*")) and h.alice.noted._spoke == {}

    run(go())


def test_it_is_noted_like_a_text_message(whole):
    async def go():
        async with whole() as h:
            async def act(_on, _k):
                for tool, given in (("mcp__alice__append_note", {"content": "Plants: Sunday."}), ("Skill", {"skill": "log-meal"})):
                    out = await h.alice._pretooluse_hook({"tool_name": tool, "tool_input": given}, "t", None)
                    seen.append(out)
                fields.append(h.alice.noted.now().told("home").as_dict())

            seen, fields = [], []
            h.acts = [act]
            await opened(h)
            await until(lambda: fields)
            assert seen == [{}, {}] and fields == [{"of": "owner", "heard": "alone", "ring": "home"}]

    run(go())


def test_a_job_gets_a_neutral_name(whole, monkeypatch):
    async def go():
        async with whole() as h:
            async def act(_on, _k):
                names.append(h.alice._calls.private_job)

            names = []
            h.acts = [act]
            await opened(h)
            await until(lambda: names)
            await until(lambda: h.alice._calls._answering is None)
            assert names == [text_talk.JOB] and h.alice._calls.private_job == call_private.JOB

    run(go())


@pytest.mark.parametrize("is_error", [False, True])
def test_what_comes_of_a_job_is_in_no_note_and_no_log(whole, monkeypatch, is_error, caplog):
    """A worker without a proper report gets a note, and that would end in the vault."""
    from alice_speaking._dispatch import handle_background_task_complete
    from alice_speaking.internal.background_task import BackgroundTaskCompleteEvent

    async def go():
        async with whole() as h:
            for name, there in ((text_talk.JOB, False), (call_private.JOB, False), ("another job", True)):
                h.events.clear()
                await handle_background_task_complete(DaemonContext(h.alice), BackgroundTaskCompleteEvent(
                    handle="bg-1", description=name, result_text=f"Done. {SECRET}", is_error=is_error, channel=None,
                    principal_name="Olive"))
                assert SECRET in h.kernels[-1].prompt           # she gets it
                files = "".join(p.read_text(errors="replace") for p in h.alice.cfg.mind_dir.rglob("*") if p.is_file())
                assert ("marzipan" in json.dumps(h.events, default=str), "marzipan" in files) == (there, there)
                box = h.alice.cfg.mind_dir / "inner/notes"
                assert bool(list(box.glob("*.md"))) == (there and not is_error)
                marks = [json.loads(p.read_text()) for p in box.glob("worker-*-done.json")]
                assert marks and all(("of" in m) == there for m in marks)          # nor whose it was

    run(go())
    assert "marzipan" not in caplog.text


# -- her own lines ---------------------------------------------------------------------------------------------------


def test_real_lines_from_the_direct_chat_and_no_other(tmp_path):
    now = dt.datetime.now(dt.timezone.utc).isoformat()

    def sent(text, **kw):
        return {"ts": now, "source": "speaking", "recipients": [OLIVE], "group_id": None, "message": text, "ok": True, **kw}

    out, log = tmp_path / "out.jsonl", tmp_path / "turns.jsonl"
    out.write_text("\n".join(json.dumps(r) for r in [
        sent("Like a glove."), sent("to Pat", recipients=[PAT]), sent("to the group", recipients=[], group_id="g"),
        sent("the heating is on", source="home-assistant"), sent("not sent", ok=False), sent("x" * 500), sent("a\nb\nc\nd\ne"),
        sent("(privacy notice)"), sent("to them all", group_id="g"),
        sent("Told you so."), sent("Told you so.")]) + "\n{half")
    log.write_text("\n".join(json.dumps(r) for r in [
        {"sender_number": OLIVE, "inbound": "did it\nfit?", "outbound": "Like a glove."},
        {"sender_number": OLIVE, "inbound": "asked in the group", "outbound": "to the group"},
        {"sender_number": PAT, "inbound": "hers", "outbound": "Told you so."}]))
    got = text_talk.her_lines(out, log, [OLIVE], "Olive")
    assert [(x["them"], x["you"]) for x in got] == [("did it fit?", "Like a glove."), ("", "Told you so.")]
    assert got[0]["when"].startswith(("today", "yesterday"))
    assert text_talk.her_lines(None, tmp_path / "none", [OLIVE], "Olive") == []
    out.write_text("\n".join(json.dumps(sent(f"line {i}")) for i in range(40)))
    assert [x["you"] for x in text_talk.her_lines(out, None, [OLIVE], "Olive")] == [f"line {i}" for i in range(26, 40)]


def test_a_phone_call_that_ends_its_private_mode_changes_nothing_here(whole):
    async def go():
        async with whole() as h:
            async def act(on, _k):
                from tests.test_signal_calls import say

                h.alice._calls.listen()
                say(h.alice._calls._folder, op="careful")
                await asyncio.sleep(0.05)
                got.append((on.private_over, h.alice._may_see_notes()))
                h.alice._calls.close()

            got = []
            h.acts = [act]
            await opened(h)
            await until(lambda: got)
            assert got == [(False, True)]

    run(go())


def test_somebody_taken_off_the_list_while_a_turn_waits(whole):
    async def go():
        async with whole("Hey.") as h:
            gate = asyncio.Event()

            async def slow(_on, _k):
                await gate.wait()

            h.acts = [slow]
            a = await opened(h)
            await h.kernel(1)
            a.say("hi")
            await until(lambda: [t for t in h.talks._talks.values() if t.pending])
            h.alice.cfg.speaking["text_talk"]["allow"] = []      # the settings were read again, nobody was told yet
            gate.set()
            await until(lambda: h.alice._queue.empty() and h.alice._calls._answering is None)
            await asyncio.sleep(0.05)
            assert len(h.kernels) == 1

    run(go())


def test_what_he_asks_to_be_sent_goes_out_at_night_too(whole, monkeypatch):
    got = []

    async def go():
        async with whole("ASK: I'll send it.") as h:
            async def dispatch(channel, text, _files=None, **kw):
                got.append((channel.address, text, kw["bypass_quiet"]))
                return ""

            async def act(_on, _k):
                await h.alice._send_message(text_talk_channel(OLIVE), "the link")

            monkeypatch.setattr(h.alice, "_dispatch_outbound", dispatch)
            h.acts = [None, act]
            a = await opened(h)
            a.say("send me the link on Signal")
            await until(lambda: got)
            assert got == [(OLIVE, "the link", True)]

    run(go())


def text_talk_channel(address):
    from alice_speaking.transports.base import ChannelRef

    return ChannelRef("signal", address, durable=True)
