"""A text conversation for local apps, the console's part (apps/alice-console/backend/text_talk).

Real sockets; a pretended daemon on ``talk.sock``, and the quick one's words are given. Also
runs on Python 3.10, like the console. Everything said here is invented. ``CANARIES`` are in
what was written, and must not turn up in a log, an error or a file.
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import logging
import os
import pathlib
import shutil
import socket
import sys
import tempfile
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "apps" / "alice-console"))
try:
    door = importlib.import_module("backend.text_talk.door")
    talk = importlib.import_module("backend.text_talk.talk")
    link = importlib.import_module("backend.text_talk.link")
    numbers = importlib.import_module("backend.text_talk.numbers")
    pair = importlib.import_module("backend.calls.pair")
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)

CANARIES = ("marzipan", "lighthouse", "zebra")
OPEN = {"op": "open", "person": "sam", "conversation": "c-1"}


async def until(what, secs=5.0):
    end = time.monotonic() + secs
    while not (got := what()):
        assert time.monotonic() < end, "it didn't happen"
        await asyncio.sleep(0.01)
    return got


class App:
    """A program on this machine."""

    def __init__(self, path):
        self.path, self.got, self.ids = path, [], 0

    async def __aenter__(self):
        self.r, self.w = await asyncio.open_unix_connection(str(self.path), limit=1 << 20)
        self._task = asyncio.create_task(self._read())
        return self

    async def __aexit__(self, *_exc):
        self.w.close()
        self._task.cancel()

    async def _read(self):
        with contextlib.suppress(ConnectionError):
            while line := await self.r.readline():
                self.got.append({**json.loads(line), "_at": time.monotonic()})
        self.got.append({"op": "closed"})

    def send(self, m):
        self.w.write((m if isinstance(m, bytes) else json.dumps(m).encode()) + b"\n")

    def say(self, text):
        self.ids += 1
        self.send({"op": "said", "id": self.ids, "text": text})
        return self.ids

    def ops(self, *ops):
        return [m for m in self.got if m["op"] in ops]

    def says(self, **like):
        return [m["text"] for m in self.ops("says") if all(m.get(k) == v for k, v in like.items())]

    @property
    def errors(self):
        return [m["code"] for m in self.ops("error")]

    async def opened(self, **more):
        self.send({**OPEN, **more})
        await until(lambda: self.ops("opened", "error"))
        return self

    async def done(self, n=1):
        await until(lambda: len(self.ops("done")) >= n)


class Daemon:
    """Her daemon, as far as the console sees it."""

    def __init__(self, folder):
        self.path = folder / "talk.sock"
        self.hellos, self.got, self.answer, self.w = [], [], {"ok": True, "lines": [], "so_far": []}, None
        self.server = None

    async def start(self):
        self.server = await asyncio.start_unix_server(self._serve, str(self.path), limit=1 << 22)

    async def stop(self):
        self.server.close()
        if self.w is not None:
            self.w.close()
        self.w = None
        self.path.unlink(missing_ok=True)

    async def _serve(self, r, w):
        self.hellos.append(json.loads(await r.readline()))
        w.write(json.dumps(self.answer).encode() + b"\n")
        self.w = w
        while line := await r.readline():
            self.got.append(json.loads(line))
        w.close()

    def tell(self, **m):
        self.w.write(json.dumps(m).encode() + b"\n")

    def turns(self, *kinds):
        return [m for m in self.got if m["op"] == "turn" and (not kinds or m["kind"] in kinds)]

    async def turn(self, kind="said", n=1):
        """The ``n``-th of this kind."""
        return (await until(lambda: len(self.turns(kind)) >= n and self.turns(kind)))[n - 1]


class House:
    """The console, with an app's way in and her daemon."""

    def __init__(self, folder, *says):
        self.folder, self.says, self.asked = folder / "text", list(says), []
        self.folder.mkdir(mode=0o700)
        self.sock = folder / "app" / "text.sock"
        self.policy = {"socket": str(self.sock), "quick": "some-model", "people": [{"id": "sam", "name": "Sam"}],
                       "numbers": {"tempo": 5, "distance": 100}}
        self.daemon = Daemon(self.folder)
        self.daemon_up = True

    async def model(self, name, system, messages):
        self.asked.append((name, system, messages))
        what = self.says.pop(0) if self.says else "All right."
        for part in what if isinstance(what, (list, tuple)) else [what]:
            if isinstance(part, Exception):
                raise part
            if isinstance(part, float):
                await asyncio.sleep(part)
            else:
                for word in part.split(" "):
                    yield word + " "

    def write_policy(self):
        (self.folder / "policy.json").write_text(json.dumps(self.policy))

    def console(self):
        return door.Door(self.folder, talk.Deps(about_us=lambda who: f"PAGE FOR {who}", core=lambda: "CORE PAGE", quick=self.model))

    async def start(self):
        self.door = self.console()
        self._run = asyncio.create_task(self.door.run())
        await until(self.sock.exists)

    async def stop(self):
        self._run.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._run

    async def __aenter__(self):
        self.write_policy()
        if self.daemon_up:
            await self.daemon.start()
        await self.start()
        return self

    async def __aexit__(self, *_exc):
        await self.stop()
        if self.daemon.server is not None:
            await self.daemon.stop()
        await asyncio.sleep(0)

    def app(self):
        return App(self.sock)


@pytest.fixture
def folder(monkeypatch):
    d = pathlib.Path(tempfile.mkdtemp(prefix="text-", dir="/tmp"))
    monkeypatch.setattr(door, "POLICY_EVERY_S", 0.05)
    monkeypatch.setattr(talk, "WATCH_S", 0.02)
    monkeypatch.setattr(link, "AGAIN_S", 0.05)

    async def no_network():
        pass

    monkeypatch.setattr(talk.quick, "warm", no_network)
    yield d
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture(autouse=True)
def no_words_in_the_log(caplog):
    caplog.set_level(logging.DEBUG)
    yield
    assert not [c for c in CANARIES if c in caplog.text.lower()]


def run(coro):
    asyncio.run(asyncio.wait_for(coro, 30))


# -- the answer, at once ---------------------------------------------------------------


def test_she_answers_sentence_by_sentence_and_the_big_one_hears_of_it(folder):
    async def go():
        async with House(folder, "Hey you. Long day, but a good one.") as h, h.app() as a:
            await a.opened(place="on the terrace")
            assert (await h.daemon.turn("open"))["page"] is False
            a.say("Hi! The marzipan is here")
            await a.done()
            assert a.says(to=1) == ["Hey you.", "Long day, but a good one."]
            assert [m["op"] for m in a.got] == ["opened", "says", "says", "done"]
            t = await h.daemon.turn()
            assert [(row["by"], row["text"]) for row in t["lines"]] == [
                ("them", "Hi! The marzipan is here"), ("quick", "Hey you. Long day, but a good one.")]
            assert t["owed"] == [] and h.daemon.hellos[0]["place"] == "on the terrace"
            name, system, messages = h.asked[0]
            assert name == "some-model" and "CORE PAGE" in system and "PAGE FOR sam" in system and "on the terrace" in system
            assert messages == [{"role": "user", "content": "Hi! The marzipan is here"}]
            for not_here in ("phone", "transcribed", "spoken", "misheard", "earbuds"):
                assert not_here not in system.lower(), not_here

    run(go())


def test_the_first_answer_knows_the_day_and_her_own_lines(folder):
    async def go():
        async with House(folder) as h, h.app() as a:
            h.daemon.answer["lines"] = [{"when": "today, 14:05", "them": "did it fit?", "you": "Like a glove. Told you so."}]
            await a.opened()
            t = await h.daemon.turn("open")
            h.daemon.tell(n=t["n"], page="We hung the zebra picture this morning. I said: crooked is a style.")
            await until(lambda: h.door.talk.page)
            a.say("hey")
            await a.done()
            system = h.asked[0][1]
            assert "Like a glove. Told you so." in system and "did it fit?" in system and "crooked is a style" in system
            assert system.index("Like a glove") < system.index("CORE PAGE")

    run(go())


def test_an_emoji_is_an_answer(folder):
    async def go():
        async with House(folder, "❤️") as h, h.app() as a:
            await a.opened()
            a.say("night")
            await a.done()
            assert a.says() == ["❤️"] and not a.ops("looking")

    run(go())


# -- several messages ---------------------------------------------------------------------


def test_two_quick_messages_are_one(folder):
    async def go():
        async with House(folder, [0.3, "Never seen."], "Yes to both.") as h, h.app() as a:
            await a.opened()
            a.say("Tea?")
            await until(lambda: h.asked)
            a.say("And cake?")
            await a.done()
            await asyncio.sleep(0.4)
            assert a.says() == ["Yes to both."] and [m["to"] for m in a.ops("done")] == [2]
            assert h.asked[-1][2] == [{"role": "user", "content": "Tea?\nAnd cake?"}]
            assert [row["text"] for row in (await h.daemon.turn())["lines"]] == ["Tea?\nAnd cake?", "Yes to both."]

    run(go())


def test_what_he_saw_was_said_and_the_rest_is_dropped(folder):
    async def go():
        async with House(folder, ["First one. ", 0.5, "Second one."], "Sure.") as h, h.app() as a:
            await a.opened()
            a.say("Tell me")
            await until(a.says)
            a.say("Wait, what?")
            await a.done(2)
            await asyncio.sleep(0.5)
            assert a.says() == ["First one.", "Sure."]
            assert [m.get("cut") for m in a.ops("done")] == [True, None]
            assert [m["content"] for m in h.asked[-1][2]] == ["Tell me", "First one.—", "Wait, what?"]
            quick = [row for row in (await h.daemon.turn())["lines"] if row["by"] == "quick"]
            assert [(row["text"], row.get("cut")) for row in quick] == [("First one.", True), ("Sure.", None)]

    run(go())


def test_many_lines_in_one_go(folder):
    async def go():
        async with House(folder) as h, h.app() as a:
            await a.opened()
            for i in range(5):
                a.say(f"line {i}")
            await a.done()
            assert a.ops("done")[0]["to"] == 5 and len(a.says()) == 1

    run(go())


def test_a_program_that_goes_wild_doesnt_pile_up_requests(folder):
    async def go():
        async with House(folder, *([[0.3, "Never seen."]] * 30), "Here.") as h, h.app() as a:
            await a.opened()
            most = 0
            for i in range(30):
                a.say(f"line {i}")
                await until(lambda: len(h.asked) == i + 1)
                most = max(most, len(h.door.talk._writings))
            a.say("done")
            await a.done()
            assert most <= talk.MAX_UNREAD + 1 and a.says() == ["Here."]

    run(go())


# -- the big one ----------------------------------------------------------------------------


def test_a_promise_is_kept(folder):
    async def go():
        async with House(folder, "ASK: Let me look.") as h, h.app() as a:
            await a.opened()
            a.say("When is the dentist?")
            await a.done()
            assert a.ops("looking")[-1]["on"] is True
            t = await h.daemon.turn()
            assert [w for _, w in t["owed"]] == ["When is the dentist?"]
            h.daemon.tell(n=t["n"], say="Dentist is Thursday at nine. Bring the card.")
            h.daemon.tell(done=t["n"], ok=True)
            await until(lambda: a.ops("looking")[-1]["on"] is False)
            assert a.says(later=True) == ["Dentist is Thursday at nine.", "Bring the card."]
            a.say("ok")
            await a.done(2)
            assert (await h.daemon.turn(n=2))["owed"] == []
            assert h.asked[-1][2][1]["content"].endswith("Bring the card.")

    run(go())


@pytest.mark.parametrize("ok, says", [(True, pair.NOTHING), (False, pair.BROKEN)])
def test_a_promise_that_came_to_nothing(folder, ok, says):
    async def go():
        async with House(folder, "ASK: Let me look.") as h, h.app() as a:
            await a.opened()
            a.say("When?")
            h.daemon.tell(done=(await h.daemon.turn())["n"], ok=ok)
            await until(lambda: a.says(later=True) == [says])
            assert a.ops("looking")[-1]["on"] is False

    run(go())


def test_an_answer_isnt_followed_by_an_apology_because_he_asked_on(folder):
    """She has answered the first question and still writes her page when the next one comes."""
    async def go():
        async with House(folder, "ASK: Let me look.", "ASK: That too.") as h, h.app() as a:
            await a.opened()
            a.say("When is the dentist?")
            t = await h.daemon.turn()
            h.daemon.tell(n=t["n"], say="Thursday at nine.")
            await until(lambda: a.says(later=True))
            a.say("And who drives?")
            await a.done(2)
            h.daemon.tell(done=t["n"], ok=True)
            t = await h.daemon.turn(n=2)
            await asyncio.sleep(0.05)
            assert a.says(later=True) == ["Thursday at nine."] and a.ops("looking")[-1]["on"] is True
            h.daemon.tell(done=t["n"], ok=True)          # nothing about the second one
            await until(lambda: a.says(later=True) == ["Thursday at nine.", pair.NOTHING])
            a.say("oh well")
            row = next(r for r in (await h.daemon.turn(n=3))["lines"] if r["by"] == "big")
            assert row["text"] == pair.NOTHING and "shown" not in row

    run(go())


def test_never_mind(folder):
    async def go():
        async with House(folder, "ASK: On it.", "DROP: Okay.") as h, h.app() as a:
            await a.opened()
            a.say("Order the lamp")
            t = await h.daemon.turn()
            a.say("no, forget it")
            await a.done(2)
            assert a.ops("looking")[-1]["on"] is False
            await until(lambda: [m for m in h.daemon.got if m["op"] == "stop"])
            h.daemon.tell(n=t["n"], say="It's ordered.")
            await asyncio.sleep(0.1)
            assert not a.says(later=True)

    run(go())


def test_she_waits_for_the_quick_one_and_says_nothing_twice(folder):
    async def go():
        async with House(folder, "Fine.", ["Hm. ", 0.3, "The train leaves at seven tonight."]) as h, h.app() as a:
            await a.opened()
            a.say("one")
            t = await h.daemon.turn()
            a.say("two")
            await until(lambda: "Hm." in a.says())
            h.daemon.tell(n=t["n"], say="The train leaves at seven tonight. Platform four.")
            await a.done(2)
            await until(lambda: a.says(later=True))
            assert a.says() == ["Fine.", "Hm.", "The train leaves at seven tonight.", "Platform four."]

    run(go())


@pytest.mark.parametrize("trouble", [RuntimeError("marzipan"), 5.0, ""])
def test_a_quick_one_that_fails_or_is_slow(folder, trouble, monkeypatch):
    monkeypatch.setattr(talk, "FIRST_S", 0.2)

    async def go():
        async with House(folder, [trouble], [trouble]) as h, h.app() as a:
            await a.opened()
            for i in (1, 2, 3):
                a.say(f"question {i}")
                await a.done(i)
                t = await h.daemon.turn(n=i)
                assert t["lines"][-1]["unanswered"] and t["owed"][-1][1] == f"question {i}"
                h.daemon.tell(n=t["n"], say=f"Answer {i}.")
                h.daemon.tell(done=t["n"], ok=True)
                await until(lambda: f"Answer {i}." in a.says(later=True))
                await until(lambda: a.ops("looking")[-1]["on"] is False)
            assert len(h.asked) == 2                     # then she is left out for a while

    run(go())


def test_without_a_quick_one_the_big_one_answers(folder):
    async def go():
        h = House(folder)
        h.policy["quick"] = ""
        async with h, h.app() as a:
            await a.opened()
            a.say("hello")
            t = await h.daemon.turn()
            assert not h.asked and t["lines"][0]["unanswered"] and not h.daemon.turns("open")

    run(go())


# -- numbers and asides -----------------------------------------------------------------------


def num(**kw):
    return {"op": "numbers", "numbers": [{"name": n, "value": v, "trend": t} for n, (v, t) in kw.items()]}


def test_when_numbers_wake_her(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(numbers.time, "monotonic", lambda: now[0])
    n = numbers.Numbers({"tempo": 5})

    def at(t, value, trend="steady"):
        now[0] = 1000.0 + t
        assert n.take([{"name": "tempo", "value": value, "trend": trend}])
        due = n.due()
        if due:
            n.told()
        return due

    assert [at(t, v) for t, v in ((1, 70), (14, 90), (15, 90), (20, 99), (29, 99), (30, 99), (60, 103), (149, 100), (150, 101), (269, 101))] == [
        False, False, True, False, False, True, False, False, True, False]
    now[0] += 500                                    # nothing has come since the last time she was told
    n.told()
    now[0] += 500
    assert not n.due()


def test_numbers_reach_the_quick_one_and_never_delay_her(folder, monkeypatch):
    monkeypatch.setattr(numbers, "SOONEST_S", 0.2)

    async def go():
        async with House(folder) as h, h.app() as a:
            await a.opened()
            h.daemon.tell(done=(await h.daemon.turn("open"))["n"], ok=True)
            for v in range(60, 100):
                a.send(num(tempo=(v, "up")))
            t = await h.daemon.turn("numbers")
            assert t["numbers"] == [["tempo", 99, "up"]] and len(h.daemon.turns("numbers")) == 1
            a.say("hey")                                 # she is still busy with that turn
            await a.done()
            assert "tempo 99 (up)" in h.asked[0][1] and "tempo 60" not in h.asked[0][1]
            await h.daemon.turn("said")

    run(go())


def test_an_aside_is_for_the_big_one_only(folder, monkeypatch):
    monkeypatch.setattr(numbers, "SOONEST_S", 0.1)

    async def go():
        async with House(folder) as h, h.app() as a:
            await a.opened()
            h.daemon.tell(done=(await h.daemon.turn("open"))["n"], ok=True)
            a.send({"op": "aside", "text": "the zebra\nround has begun"})
            t = await h.daemon.turn("aside")
            assert t["lines"] == [{"i": 1, "by": "aside", "text": "the zebra round has begun"}] and not a.says()
            a.say("hey")
            await a.done()
            assert "zebra" not in json.dumps(h.asked[0])

    run(go())


# -- who may, and what isn't taken ---------------------------------------------------------------


@pytest.mark.parametrize("line, code", [
    (b"zebra", "bad_line"), (b"[1]", "bad_line"), (b'{"op": 3}', "bad_line"), (b"\xff\xfe", "bad_line"),
    ({"op": "zebra"}, "unknown_op"), ({"op": "said", "id": 1}, "bad_message"), ({"op": "said", "id": 1, "text": "  "}, "bad_message"),
    ({"op": "said", "id": "zebra", "text": "x"}, "bad_id"), ({"op": "said", "id": True, "text": "x"}, "bad_id"),
    ({"op": "said", "id": 0, "text": "x"}, "bad_id"), ({"op": "said", "id": 1, "text": "x", "zebra": 1}, "bad_message"),
    ({"op": "said", "id": 1, "text": "zebra " * 700}, "too_long"), ({"op": "said", "id": 1, "text": "\ud83d"}, "bad_message"),
    ({"op": "aside", "text": "zebra " * 60}, "too_long"), (OPEN, "already_open"),
    ({"op": "numbers", "numbers": []}, "bad_numbers"), ({"op": "numbers", "numbers": "zebra"}, "bad_numbers"),
    (num(zebra=(1, "up")), "bad_numbers"), (num(tempo=(1.5, "up")), "bad_numbers"), (num(tempo=(True, "up")), "bad_numbers"),
    (num(tempo=(1, "zebra")), "bad_numbers"), (num(tempo=(10**12, "up")), "bad_numbers"), (num(tempo=([], "up")), "bad_numbers"),
    ({"op": "numbers", "numbers": [{"name": "tempo", "value": 1, "trend": "up", "note": "zebra"}]}, "bad_numbers")])
def test_what_isnt_taken_gets_a_code_and_no_echo(folder, line, code):
    async def go():
        async with House(folder) as h, h.app() as a:
            await a.opened()
            a.send(line)
            await until(lambda: a.errors)
            assert a.errors == [code] and "zebra" not in json.dumps(a.got)
            a.say("still there?")                       # the conversation goes on
            await a.done()

    run(go())


def test_a_line_without_end(folder):
    async def go():
        async with House(folder) as h, h.app() as a:
            await a.opened()
            a.w.write(b"zebra" * 20_000)
            await until(lambda: a.ops("closed"))
            assert a.errors == ["too_long"]

    run(go())


@pytest.mark.parametrize("hello, code", [
    ({**OPEN, "person": "kate"}, "not_allowed"), ({**OPEN, "person": "Sam"}, "not_allowed"), ({**OPEN, "conversation": "a b"}, "bad_message"),
    ({**OPEN, "conversation": 3}, "bad_message"), ({"op": "open"}, "bad_message"), ({**OPEN, "place": "x" * 200}, "too_long"),
    ({"op": "said", "id": 1, "text": "marzipan"}, "not_open"), ({"op": "end"}, "not_open")])
def test_who_isnt_let_in(folder, hello, code):
    async def go():
        async with House(folder) as h, h.app() as a:
            a.send(hello)
            await until(lambda: a.errors)
            assert a.errors == [code] and not h.daemon.hellos and not a.ops("opened")

    run(go())


def test_her_daemon_has_the_last_word(folder):
    async def go():
        async with House(folder) as h, h.app() as a:
            h.daemon.answer = {"ok": False}
            a.send(OPEN)
            await until(lambda: a.ops("closed"))
            assert a.errors == ["not_allowed"] and not a.ops("over") and h.door.talk is None

    run(go())


def test_without_her_daemon(folder, monkeypatch):
    monkeypatch.setattr(talk, "OPEN_S", 0.2)

    async def go():
        h = House(folder)
        h.daemon_up = False
        async with h, h.app() as a:
            a.send(OPEN)
            await until(lambda: a.ops("closed"))
            assert a.errors == ["unavailable"]

    run(go())


def test_one_at_a_time(folder):
    async def go():
        async with House(folder) as h, h.app() as a, h.app() as b:
            await a.opened()
            b.send({**OPEN, "conversation": "c-2"})
            await until(lambda: b.ops("closed"))
            assert b.errors == ["busy"]
            a.say("hey")
            await a.done()
            a.send({"op": "end"})
            await until(lambda: a.ops("closed"))
            async with h.app() as c:
                await c.opened(conversation="c-3")
                assert c.ops("opened")

    run(go())


def test_one_that_couldnt_begin_doesnt_keep_the_next_out(folder, monkeypatch):
    async def breaks(_self):
        raise RuntimeError("marzipan")

    async def go():
        async with House(folder) as h:
            with monkeypatch.context() as m:
                m.setattr(talk.Talk, "open", breaks)
                async with h.app() as a:
                    a.send(OPEN)
                    await until(lambda: a.ops("closed"))
            async with h.app() as b:
                await b.opened()
                assert not b.errors

    run(go())


def test_another_user_is_turned_away(folder, monkeypatch):
    monkeypatch.setattr(door, "same_user", lambda _w: False)

    async def go():
        async with House(folder) as h, h.app() as a:
            a.send(OPEN)
            await until(lambda: a.ops("closed"))
            assert not h.daemon.hellos

    run(go())


def test_whose_program_it_is_is_asked_of_the_system(folder):
    async def go():
        got = []

        async def serve(_r, w):
            got.append(door.same_user(w))
            real = os.getuid
            os.getuid = lambda: real() + 1
            try:
                got.append(door.same_user(w))
            finally:
                os.getuid = real
            w.close()

        s = await asyncio.start_unix_server(serve, str(folder / "s"))
        _, w = await asyncio.open_unix_connection(str(folder / "s"))
        await until(lambda: len(got) == 2)
        assert got == [True, False]
        w.close()
        s.close()

    run(go())


# -- the socket ------------------------------------------------------------------------------------


def test_only_this_user_can_open_it(folder):
    async def go():
        async with House(folder) as h:
            assert h.sock.parent.stat().st_mode & 0o777 == 0o700 and h.sock.stat().st_mode & 0o777 == 0o600
            h.sock.unlink()                             # somebody tidied up
            await until(h.sock.exists)
        assert not h.sock.exists()

    run(go())


@pytest.mark.parametrize("trouble", ["open to others", "a link", "a file"])
def test_a_place_that_isnt_right_is_left_alone(folder, trouble, caplog):
    async def go():
        h = House(folder)
        there = h.sock.parent
        if trouble == "a link":
            (folder / "real").mkdir(mode=0o700)
            there.symlink_to(folder / "real")
        else:
            there.mkdir(mode=0o700)
            if trouble == "a file":
                h.sock.write_text("mine")
            else:
                there.chmod(0o755)
        h.write_policy()
        t = asyncio.create_task(h.console().run())
        await asyncio.sleep(0.2)
        t.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await t
        assert (h.sock.read_text() == "mine") if trouble == "a file" else not h.sock.exists()
        assert caplog.text.count("there are no text conversations") == 1

    run(go())


@pytest.mark.parametrize("policy", [None, "", "[]", "{}", '{"socket": ""}', '{"socket": "x/y"}', '{"socket": "/tmp/x"}', "zebra"])
def test_off_without_a_whole_policy(folder, policy):
    path = folder / "policy.json"
    if policy is not None:
        path.write_text(policy)
    assert door.read_policy(path) is None


def test_a_second_console_stays_out(folder):
    async def go():
        async with House(folder) as h:
            before = h.sock.stat().st_ino
            other = asyncio.create_task(h.console().run())
            await asyncio.sleep(0.2)
            async with h.app() as a:
                await a.opened()
                assert a.ops("opened") and h.sock.stat().st_ino == before
            other.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await other
            assert h.sock.exists()

    run(go())


# -- restarts, and the end ----------------------------------------------------------------------------


def test_her_daemon_restarts_in_the_middle(folder):
    async def go():
        async with House(folder, "ASK: Let me look.", "Mhm.") as h, h.app() as a:
            await a.opened()
            a.say("When is the dentist?")
            await h.daemon.turn()
            await h.daemon.stop()
            a.say("hello?")                              # the quick one goes on
            await a.done(2)
            assert a.says() == ["Let me look.", "Mhm."]
            h.daemon.got.clear()
            await h.daemon.start()
            t = await h.daemon.turn()                    # all she wasn't done with, once more
            assert [row["text"] for row in t["lines"]] == ["When is the dentist?", "Let me look.", "hello?", "Mhm."]
            assert [w for _, w in t["owed"]] == ["When is the dentist?"] and h.daemon.hellos[-1]["messages"] == 2
            h.daemon.tell(n=t["n"], say="Thursday.")
            await until(lambda: a.says(later=True) == ["Thursday."])

    run(go())


def test_her_daemon_stays_away(folder, monkeypatch):
    monkeypatch.setattr(talk, "GONE_S", 0.2)

    async def go():
        async with House(folder, "ASK: Let me look.") as h, h.app() as a:
            await a.opened()
            a.say("When?")
            await h.daemon.turn()
            await h.daemon.stop()
            await until(lambda: a.says(later=True) == [pair.BROKEN])
            assert a.ops("looking")[-1]["on"] is False

    run(go())


def test_the_console_restarts(folder):
    async def go():
        async with House(folder) as h:
            async with h.app() as a:
                await a.opened()
                a.say("hey")
                await a.done()
                await h.daemon.turn()
                h.daemon.got.clear()
                await h.stop()
                await until(lambda: a.ops("closed"))
                assert a.ops("over")[0]["why"] == "restarting" and not [m for m in h.daemon.got if m["op"] in ("over", "end")]
            h.daemon.answer["so_far"] = [["them", "hey"], ["quick", "All right."]]
            await h.start()
            async with h.app() as a:
                await a.opened()
                a.say("again")
                await a.done()
                assert [m["content"] for m in h.asked[-1][2]] == ["hey", "All right.", "again"]
                assert [row["text"] for row in (await h.daemon.turn())["lines"]] == ["again", "All right."]

    run(go())


@pytest.mark.parametrize("how", ["end", "gone", "off", "not him any more", "the daemon says so"])
def test_when_it_is_over_nothing_more_comes(folder, how):
    why = {"end": "ended", "gone": None, "off": "switched_off"}.get(how, "not_allowed")

    async def go():
        async with House(folder, "ASK: Let me look.", ["One. ", 0.4, "Two."]) as h, h.app() as a:
            await a.opened()
            h.daemon.tell(n=1, page="The marzipan is hidden.")
            a.say("When?")
            t = await h.daemon.turn()
            await until(lambda: h.door.talk.page)
            a.say("and?")
            await until(lambda: "One." in a.says())
            one = h.door.talk
            if how == "end":
                a.send({"op": "end"})
            elif how == "gone":
                a.w.close()
            elif how == "the daemon says so":
                h.daemon.tell(over=True)
            else:
                h.policy = {} if how == "off" else {**h.policy, "people": []}
                h.write_policy()
            await until(lambda: one.ended)
            assert not one.page and not one._examples and not one._about
            await until(lambda: [m for m in h.daemon.got if m["op"] == "over"])
            h.daemon.tell(n=t["n"], say="Thursday.")
            h.daemon.tell(n=t["n"], page="marzipan")
            last = await h.daemon.turn("over")           # she still gets the last words
            assert [row["text"] for row in last["lines"]][-2:] == ["and?", "One."] and last["owed"] == []
            h.daemon.tell(done=last["n"], ok=True)
            await until(lambda: h.daemon.got[-1]["op"] == "end")
            assert "Two." not in a.says() and "Thursday." not in a.says() and not one.page and not one.lines
            if why:
                assert a.ops("over") == [a.got[-2]] and a.got[-2]["why"] == why

    run(go())


def test_nothing_is_written_down(folder, caplog):
    async def go():
        async with House(folder, "The marzipan. ASK: Let me look.", RuntimeError("zebra")) as h:
            async with h.app() as a:
                await a.opened(place="by the lighthouse", conversation="lighthouse-7")
                h.daemon.tell(n=1, page="marzipan", hint="zebra")
                a.say("Where is the marzipan?")
                a.send({"op": "aside", "text": "zebra"})
                await a.done()
                h.daemon.w.write(b"zebra\n")             # not even when something breaks
                await until(lambda: len(h.daemon.hellos) == 2)
                a.say("zebra")
                await a.done(2)
            await asyncio.sleep(0.1)
            files = [p for p in folder.rglob("*") if p.is_file()]
            assert {p.name for p in files} == {"policy.json", "console.lock"}
            assert not [c for c in CANARIES for p in files if c in p.read_text()]
        assert "2 messages" in caplog.text

    run(go())


def test_an_app_that_doesnt_read(folder, monkeypatch):
    monkeypatch.setattr(door, "MAX_WAITING", 1000)

    async def go():
        async with House(folder, "x" * 400_000 + ".") as h:
            s = socket.socket(socket.AF_UNIX)
            s.connect(str(h.sock))
            s.sendall(json.dumps(OPEN).encode() + b"\n" + b'{"op": "said", "id": 1, "text": "hi"}\n')
            await until(lambda: h.door.talk is not None)
            one = h.door.talk
            await until(lambda: one.ended)
            s.close()

    run(go())
