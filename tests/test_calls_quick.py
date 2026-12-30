"""Two Alices on one call: the quick one answers, the big one guides (calls/duo.py).

Real sockets, the real turn machine, status page and daemon parts; the words of both are
given. Everything said here is invented.
"""
from __future__ import annotations

import asyncio
import contextlib
import datetime
import json
import logging
import time
import types

import pytest

pytest.importorskip("numpy")

from alice_speaking import call_director, calls as daemon_calls  # noqa: E402
from alice_speaking.call_director import Direction, without_private  # noqa: E402
from core.kernel import StreamDelta  # noqa: E402
from prompts import load as load_prompt  # noqa: E402
from status_site import call_quick, server  # noqa: E402
from tests.test_alice_console_calls import (  # noqa: E402,F401
    ROBINS, SAM, House, enrolled, house, run, session, speaker, stopping, tone, until)
from backend.calls import bridge, duo, kept, learn, pair, phrases, quick  # noqa: E402


class Duo:
    """A call with Sam, with both of them. ``says``: the quick one's answers, in order;
    a number in one of them is a pause in seconds, an exception is raised."""

    def __init__(self, h: House, *says, opening="") -> None:
        self.opening = opening                 # she has called, with this to say
        self.h, self.says, self.asked, self.docs = h, list(says), [], []
        self.n = 0
        self.ready = True
        self.settings = {}                     # more under speaking.calls
        self.before_the_call = None            # done when everything is up, before the phone rings
        self.lately = None                     # what the two said last
        self.by_words = None                   # words of the last message → her answer, whatever the order

    async def model(self, name, system, messages):
        self.asked.append((name, system, messages))
        what = (next(a for w, a in self.by_words.items() if w in messages[-1]["content"]) if self.by_words
                else self.says.pop(0) if self.says else "All right.")
        for part in what if isinstance(what, (list, tuple)) else [what]:
            if isinstance(part, Exception):
                raise part
            if isinstance(part, float):
                await asyncio.sleep(part)
            else:
                for word in part.split(" "):
                    yield word + " "

    async def __aenter__(self) -> "Duo":
        h, folder = self.h, self.h.folder
        self.status = folder / "status"
        (self.status / "threads").mkdir(parents=True)
        self.site = server.Config(status_dir=self.status, surface_dir=folder / "surface", upload_dir=folder / "up",
                                  key="k", port=0, host="127.0.0.1", upload_dir_alias="/x", max_upload=1024)
        sam = types.SimpleNamespace(
            id="sam", display_name="Sam", allowed=True, acts_on_behalf_of=None,
            channels=[types.SimpleNamespace(transport="signal", address=SAM, preferred=True)])
        self.daemon = daemon_calls.Calls(
            folder=folder, speaking={"calls": {"enabled": True, "allow": ["sam"], "quick": "some-model", **self.settings}},
            book=types.SimpleNamespace(all_principals=lambda: [sam], lookup_by_id=lambda i: sam if i == "sam" else None,
                                       lookup_by_native=lambda _t, a: sam if a == SAM else None), owner_id=None,
            on_no_answer=lambda _n: None, chat_dir=lambda: self.status)
        self.daemon.write_policy()
        self.daemon.listen()
        self.signal = await _signal(folder)

        #: What was said in private, for Sam alone. Not in the folder with everything else.
        self.kept = kept.Kept(folder.parent / "private-calls")
        self.changed = []

        async def yes():
            return True

        async def ready():
            return self.ready

        self.bridge = bridge.Bridge(folder, session.Deps(
            post=self._post, chat_log=lambda _t: self.status / ".chat-sam.jsonl", server_ready=yes,
            quick=self.model, quick_ready=ready, about_her=lambda: "PUBLIC PAGE", about_us=lambda who: f"PAGE FOR {who}",
            lately=self.lately, kept=self.kept, changed=self.changed.append))
        self._run = asyncio.create_task(self.bridge.run())
        await until(lambda: self.signal.did("listCalls") and self.bridge._quick_ok == self.ready)
        if self.before_the_call:
            await self.before_the_call(self)
        if self.opening:
            await h.request(op="call", to="sam", opening=self.opening)
            self.line = self.signal.lines[900]
            await until(lambda: len(self.line.heard) > 30)
            self.call = self.bridge.call
            return self
        self.line = await self.signal.ring(7, number=SAM)
        await until(lambda: self.line.loud)
        await until(lambda: not self.line.loud)
        self.call = self.bridge.call
        return self

    async def __aexit__(self, *_exc) -> None:
        self._run.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._run
        for t in (tasks := list(self.daemon._tasks)):
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.daemon.close()

    async def _post(self, text, thread, client_id, about) -> None:
        about = dict(about)
        who = about.pop("who", {})
        server.handle_chat(self.site, {"key": "k", "text": text, "client_id": client_id, "input": "voice",
                                       "voice_mode": "call", "thread": thread, "spoken_over": about, **who})

    async def says_(self, text, **who) -> None:
        """Sam's phone: these words, all at once."""
        self.n += 1
        self.call._voices.who = lambda *_a: who
        self.call._heard_until = self.call._cut_at = session.now_ms()
        await self.call._do([{"do": "send", "text": text, "turn": self.n, "tokens": []}])

    async def surface(self) -> str:
        """What the big one is told next."""
        def new():
            return [p for p in sorted(self.site.surface_dir.glob("*.md"), key=lambda p: p.stat().st_mtime_ns)
                    if p not in self.docs]
        await until(lambda: self.site.surface_dir.exists() and new())
        self.docs.append(new()[0])
        return self.docs[-1].read_text()

    async def big(self, *texts, end=True) -> tuple[str, Direction]:
        """Her turn on it, in which she writes ``texts``."""
        doc = await self.surface()
        at = server.re.search(r"^message_at: (\S+)$", doc, server.re.M)[1]
        kind = server.re.search(r"^quick: (\S+)$", doc, server.re.M)
        a = await self.daemon.answer(at, "sam", self.status, quick=kind[1] if kind else "")
        for i, t in enumerate(texts):
            await a.on_stream_delta(StreamDelta(kind="text", key=f"m{i}:0", delta=t, name=None))
            await a.on_text(t)
        if end:
            self.daemon.answered(a, "sam")
        return doc, a

    def asked_lines(self) -> list[tuple[str, str]]:
        """The call as the quick one was last shown it."""
        return [(m["role"], part) for m in self.asked[-1][2] for part in m["content"].split("\n")]

    def chat(self) -> list[tuple[str, str]]:
        rows = [json.loads(x) for x in (self.status / ".chat-sam.jsonl").read_text().splitlines()]
        return [("sam" if r["from"] == "sam" else r.get("by", "big") + (" cut" if r.get("cut") else ""), r["text"])
                for r in rows]

    def spoken(self) -> list[str]:
        return [line.heard for line in self.call.duo.lines if line.by != "them" and line.heard and line.turn]

    async def quiet(self) -> None:
        await until(lambda: all(line.posted for line in self.call.duo.lines if line.by == "them") and not self.call._out and not self.call.duo._writing and not self.call._busy and not self.call.duo._later
                    and all(a.settled for a in self.call._answers.values()))
        await asyncio.sleep(0.3)               # her daemon writes it down


async def _signal(folder):
    from tests.test_alice_console_calls import Signal

    s = Signal(folder)
    return await s.open()


def test_the_quick_one_answers_and_the_big_one_hears_of_it(house):
    async def go():
        async with Duo(house, "Not bad. And you?") as d:
            await d.says_("How are you?", speaker="sam")
            doc, _ = await d.big("-")
            await d.quiet()
            assert d.chat() == [("sam", "How are you?"), ("quick", "Not bad. And you?")]
            assert "quick: answered" in doc and 'The quick part has answered this: "Not bad. And you?"' in doc
            assert "hears silence until you answer" not in doc
            [(name, system, messages)] = d.asked
            assert name == "some-model" and "PUBLIC PAGE" in system
            assert messages[-1] == {"role": "user", "content": "[Sam] How are you?"} and messages[0]["role"] == "user"
            assert d.call.metrics[0]["total_ms"] < 2500

    run(go())


def test_a_page_before_the_first_word(house):
    """She has a session of her own for the call (alice_speaking/talk_session.py)."""
    async def go():
        async with Duo(house) as d:
            nobody, _ = await house.request(op="direct", opening=True, person="kim", at="")
            r, w = await asyncio.open_unix_connection(str(house.folder / "bridge.sock"))
            for m in ({"op": "direct", "opening": True, "person": "sam", "at": ""}, {"page": "Sam moves on Friday."}, {"end": True}):
                w.write(json.dumps(m).encode() + b"\n")
            taken = json.loads(await r.readline())
            await until(lambda: d.call.duo.page)
            await d.says_("hello there")
            await until(lambda: d.asked)
            w.close()
            return nobody, taken, d.asked[0][1]

    nobody, taken, system = run(go())
    assert nobody == {"ok": False} and taken == {"ok": True}
    assert "Sam moves on Friday." in system


def test_promised_and_put_in_the_chat(house, monkeypatch):
    """She has only written the address: they hear where it is, not that there is none."""
    said = []
    say = session.Call.say
    monkeypatch.setattr(session.Call, "say", lambda self, text, *a: (said.append(text), say(self, text, *a))[1])

    async def go():
        async with Duo(house, "ASK: Let me look.") as d:
            await d.says_("What was her address?")
            _, a = await d.big("-", end=False)
            await d.quiet()
            with (d.status / ".chat-sam.jsonl").open("a") as fh:
                fh.write(json.dumps({"from": "alice", "id": "w", "at": "x", "text": "anna@example.org", "kind": "status",
                                     "written": True, "in_reply_to": a.at}) + "\n")
            await until(lambda: d.call.duo._wrote)
            d.daemon.answered(a, "sam")
            await until(lambda: session.ELSEWHERE in said)
            assert not any("example" in s or "couldn't find" in s for s in said)

    run(go())


OPENING = "Hello Sam, the shed is still open."


def test_she_has_called_and_a_hello_gets_no_second_answer(house, monkeypatch):
    async def go():
        async with Duo(house, "White.", opening=OPENING) as d:
            monkeypatch.setenv("ALICE_CONSOLE_VOICE_FAKE_TEXT", "hello")
            d.line.say(tone(0.5))
            await until(lambda: d.call._answers and d.call._answers[0].settled)
            await asyncio.sleep(1)
            assert d.asked == [] and d.chat() == [("sam", "hello")]
            assert not list(d.site.surface_dir.glob("*.md"))
            d.n = 1
            await d.says_("Which colour is it?")
            doc = await d.surface()
            assert "hello" in doc
            await d.quiet()
            [(_, system, messages)] = d.asked
            assert [m["role"] for m in messages] == ["user", "assistant", "user"]
            assert "hello" in messages[0]["content"] and messages[1]["content"] == OPENING
            assert duo.OPENED not in system
            assert d.chat() == [("sam", "hello"), ("sam", "Which colour is it?"), ("quick", "White.")]

    run(go())


def test_she_has_called_and_is_asked_something_at_once(house):
    async def go():
        async with Duo(house, "Yes, still.", opening=OPENING) as d:
            await d.says_("Hey Alice, what about the shed?")
            await d.quiet()
            [(_, system, messages)] = d.asked
            assert duo.OPENED in system and messages[-1]["content"].endswith("what about the shed?")
            assert [a.text.strip() for a in d.call._answers.values()] == [OPENING, "Yes, still."]
            assert [line.heard for line in d.call.duo.lines] == [OPENING, "Hey Alice, what about the shed?", "Yes, still."]

    run(go())


def test_interrupted_and_everyone_knows_where(house):
    async def go():
        long = "There is quite a lot to say about that shed, more than you would think, honestly. " * 3
        async with Duo(house, "ASK: " + long, "White.") as d:
            await d.says_("Tell me about the shed.")
            await d.big("-", end=False)
            await until(lambda: d.call._speaking)
            await asyncio.sleep(duo.SAID_S + 0.3)
            await d.says_("Which colour?")
            doc = await d.surface()
            await d.quiet()
            [first] = [t for by, t in d.chat() if by == "quick cut"]
            assert first.endswith("…") and first in " ".join(first.split()) and len(first) < len(long)
            assert [by for by, _ in d.chat()] == ["sam", "quick cut", "sam", "quick"]
            assert "they cut you off there" in doc
            assert "You were interrupted while saying this" in d.asked[1][1]
            assert d.asked[1][2][-2]["content"].endswith("—")

    run(go())


@pytest.mark.parametrize("who", ["quick", "big"])
@pytest.mark.parametrize("how", ["word", "voice"])
def test_the_first_word_stops_either_of_them(house, monkeypatch, who, how):
    """Spoken on the phone, over a quick answer and over a sentence of the big one."""
    monkeypatch.setattr(session.voice, "interrupt", lambda: how)
    long = "There is quite a lot to say about that shed, more than you would think, honestly. " * 6      # she mustn't be done before he speaks

    async def speak(d, words, secs):
        monkeypatch.setenv("ALICE_CONSOLE_VOICE_FAKE_TEXT", words)
        d.line.say(tone(secs))

    async def go():
        async with Duo(house) as d:
            d.by_words = {"colour": "White.", "tell": "Sure. " + (long if who == "quick" else "")}
            turns = lambda: [line.words for line in d.call.duo.lines if line.by == "them"]      # noqa: E731
            await speak(d, "tell me about the shed", 1.6)
            await d.big(*([] if who == "quick" else [f"<say>{long}</say>"]))
            await until(lambda: d.call._now is not None and "shed" in d.call._now.text and d.line.loud)
            await asyncio.sleep(0.3)
            # Agreement stops neither.
            await speak(d, "mhm", 0.4)
            await asyncio.sleep(2.0)
            assert not d.call._over_her and len(turns()) == 1
            await until(lambda: d.line.loud)
            stops = stopping(monkeypatch, d.call, d.line)
            await speak(d, "colour", 1.0)                      # one word
            await until(lambda: stops)
            assert stops[0] < 0.9                              # he is still speaking
            await until(lambda: not d.line.loud)
            await until(lambda: len(turns()) == 2)
            await d.quiet()
            assert "You were interrupted while saying this" in d.asked[-1][1]
            assert ("quick cut" if who == "quick" else "big cut") in [by for by, _ in d.chat()]
            assert d.chat()[-1] == ("quick", "White.") and not d.call.duo._later

    run(go())


def pause(d, text, **who):
    """Sam pauses after these words."""
    d.call.duo.ahead(text, who)


def test_she_begins_in_the_pause_and_is_heard_when_the_turn_is_over(house, caplog):
    caplog.set_level(logging.INFO)

    async def go():
        async with Duo(house, [0.6, "Not bad."]) as d:
            pause(d, "How are you", speaker="sam")
            await asyncio.sleep(0.1)
            pause(d, "How are you", speaker="sam")             # the same again: she goes on with it
            await asyncio.sleep(1.0)
            assert len(d.asked) == 1 and not d.call._speech and len(d.call.duo.lines) == 1 and not d.call._owed
            assert "Not bad." in d.call._ahead                  # its sound is there
            t = time.monotonic()
            await d.says_("How are you.", speaker="sam")        # another full stop is the same
            await until(lambda: d.line.loud)
            assert time.monotonic() - t < 0.4
            await d.quiet()
            assert len(d.asked) == 1 and d.chat() == [("sam", "How are you."), ("quick", "Not bad.")]

    run(go())
    assert '"ahead_ms"' in caplog.text and "thrown" not in caplog.text and "Not bad" not in caplog.text


@pytest.mark.parametrize("words,who,again", [
    ("What about the shed?", {"speaker": "sam"}, False),
    ("what about, uh, the shed?", {"speaker": "sam"}, False),
    ("What about the shed door?", {"speaker": "sam"}, True),
    ("What about the shed.", {"speaker": "sam"}, True),
    ("What about the shed?", {"speaker": "unknown"}, True),     # never what she'd tell somebody she knows
    ("What about the shed?", {}, True),
    ("What about the shed?", {"speaker": "sam", "speaker_new": "sam"}, True),
])
def test_what_she_began_is_used_only_for_the_same_words_and_voice(house, words, who, again):
    async def go():
        async with Duo(house, "ASK: BYE: I've got it.", "Fine.") as d:
            pause(d, "What about the shed?", speaker="sam")
            await until(lambda: d.call._ahead)
            await d.says_(words, **who)
            await d.quiet()
            assert len(d.asked) == 1 + again and [by for by, _ in d.chat()] == ["sam", "quick"]
            if again:                                           # nothing is left of the first one
                assert d.chat()[-1] == ("quick", "Fine.") and not d.call._owed and d.call._end_at is None

    run(go())


@pytest.mark.parametrize("guess,who,ok", [
    ("", "sam", True), ("probably:sam", "sam", True), ("sam", "probably:sam", False), ("sam", "", False),
    ("", "unknown", False), ("unknown", "sam", False), ("sam", "nina", False), ("", "multiple", False), ("", "unconfirmed:nina", False), ("", "probably:sam", True),
])
def test_nobody_gets_what_was_written_for_somebody_she_trusts_more(guess, who, ok):
    assert quick.trusts({"speaker": guess} if guess else {}, {"speaker": who} if who else {}) == ok


def test_what_she_has_learned_meanwhile_counts(house):
    async def go():
        async with Duo(house, "No idea.", "Green.") as d:
            pause(d, "Which colour?")
            await until(lambda: d.call._ahead)
            d.call.duo.page = "The shed is green."
            await d.says_("Which colour?")
            await d.quiet()
            assert d.chat()[-1] == ("quick", "Green.") and "The shed is green." in d.asked[1][1]

    run(go())


@pytest.mark.parametrize("late,by", [(0.5, "quick"), (1.0, "big")])
def test_begun_long_ago_she_still_has_a_moment_once_they_finish(house, late, by):
    """Her first sentence is overdue when they finish, as they paused for so long. Only in
    simulated time is it sure that she says it so long after that and not later."""
    async def go():
        async with Duo(house, [pair.FIRST_S + 0.5 + late, "Fine."]) as d:
            pause(d, "How are you?", speaker="sam")
            await asyncio.sleep(pair.FIRST_S + 0.5)
            await d.says_("How are you?", speaker="sam")
            if by == "big":
                await d.big("Not bad.")
            else:
                await until(lambda: d.line.loud)
            await d.quiet()
            await until(lambda: len(d.chat()) == 2)
            assert len(d.asked) == 1 and d.chat() == [
                ("sam", "How are you?"), ("quick", "Fine.") if by == "quick" else ("big", "Not bad.")]

    run(go())


def test_a_halting_speaker_does_not_cause_twenty_requests(house, caplog):
    caplog.set_level(logging.INFO)

    async def go():
        async with Duo(house, *["Hm, all right."] * 9) as d:
            words = "I would like to know what the shed will be painted in"
            for i in range(1, 12):
                pause(d, " ".join(words.split()[:i]))
                await asyncio.sleep(0.02)
            await d.says_(words + " please")
            await d.quiet()
            assert len(d.asked) == duo.MAX_AHEAD + 1 and len(d.chat()) == 2

    run(go())
    assert f'"thrown": {duo.MAX_AHEAD}' in caplog.text


@pytest.mark.parametrize("trouble", [RuntimeError("HTTP 529"), ""])
def test_a_beginning_that_failed_is_tried_again(house, trouble):
    async def go():
        async with Duo(house, [trouble], "White.") as d:
            pause(d, "Which colour?")
            await asyncio.sleep(0.2)
            await d.says_("Which colour?")
            await d.quiet()
            assert d.chat()[-1] == ("quick", "White.") and not d.call.duo._failed

    run(go())


@pytest.mark.parametrize("heard", [0.0, 0.4, 1.6])
def test_she_took_her_turn_too_soon(house, heard):
    """What he says before and after the pause is one message, and nothing she has only
    begun to say counts. After a second of it, it was an answer."""
    async def go():
        async with Duo(house, "ASK: DROP: BYE: " + "I will look into that for you right now, one moment. " * 3, "Yes, sure.") as d:
            d.call.duo.owed[-7] = "something else"             # DROP would forget it
            await d.says_("Order the paint, bye", speaker="sam")
            if heard:
                await until(lambda: d.call._speaking and d.line.loud)
                await asyncio.sleep(heard)
            else:
                await until(lambda: d.asked)
            assert (d.status / ".chat-sam.jsonl").exists() == (heard > 1) and (heard > 1) == (1 in d.call.duo.owed)
            d.call._hush()
            pause(d, "or rather the brushes")
            await d.says_("or rather the brushes", speaker="sam")
            await d.quiet()
            if heard > 1:
                assert [by for by, _ in d.chat()] == ["sam", "quick cut", "sam", "quick"]
                return
            assert d.chat() == [("sam", "Order the paint, bye or rather the brushes"), ("quick", "Yes, sure.")]
            assert d.call.duo.owed == {-7: "something else"} and d.call._end_at is None and not d.call._owed
            assert d.asked[-1][2][-1]["content"] == "[Sam] Order the paint, bye or rather the brushes"
            assert "interrupted" not in d.asked[-1][1] and "look into" not in str(d.asked[-1][2])
            assert len(list(d.site.surface_dir.glob("*.md"))) == 1
            assert len(d.asked) == 2                           # begun in the pause, with the words before it

    run(go())


def test_somebody_else_who_goes_on_says_something_of_his_own(house):
    async def go():
        async with Duo(house, "I will look into that for you right now, one moment.", "Yes, sure.") as d:
            await d.says_("Order the paint", speaker="sam")
            await until(lambda: d.line.loud)
            d.call._hush()
            await d.says_("and the brushes", speaker="unknown")
            await d.quiet()
            assert [t for by, t in d.chat() if by == "sam"] == ["Order the paint", "and the brushes"]
            assert d.asked[-1][2][-1]["content"].endswith("[a voice you don't know] and the brushes")
            assert not d.call.duo.owed

    run(go())


FIRST, MORE = "please order the paint now", "and also the big brushes"


@pytest.mark.parametrize("gap", [0.3, 0.8, 1.3, None])
def test_he_goes_on_before_she_is_heard(house, monkeypatch, caplog, gap):
    """Spoken on the phone. Her answer needs 1.4 s, her turn begins 0.7 s after his voice. If he
    goes on before her first sound, nothing is left of what she had begun."""
    caplog.set_level(logging.INFO)
    session.voice.SETTINGS_FILE.write_text(json.dumps({"call_wait_ms": 700}))

    async def go():
        async with Duo(house) as d:
            asked = []

            async def model(_name, _system, messages):
                last = messages[-1]["content"]
                asked.append((time.monotonic(), last))
                await asyncio.sleep(1.4)
                yield "White. " if "brushes" in last else "ASK: Green. "

            object.__setattr__(d.call._deps, "quick", model)
            monkeypatch.setenv("ALICE_CONSOLE_VOICE_FAKE_TEXT", FIRST)
            d.line.say(tone(1.5))
            stops = time.monotonic() + 1.5
            await until(lambda: asked and asked[-1][0] > stops)
            assert asked[-1][0] - stops < 0.6                   # long before her turn
            if gap is None:
                await until(lambda: d.line.loud)
                assert time.monotonic() - stops < 2.6           # not 0.7 + 1.4 and the sound on top
                await until(lambda: (d.status / ".chat-sam.jsonl").exists() and len(d.chat()) == 2)
                assert [by for by, _ in d.chat()] == ["sam", "quick"] and len(d.call.duo.owed) == 1
                assert len(list(d.site.surface_dir.glob("*.md"))) == 1
                return
            await asyncio.sleep(max(0.0, stops + gap - time.monotonic()))
            assert not d.line.loud and not (d.status / ".chat-sam.jsonl").exists()
            monkeypatch.setenv("ALICE_CONSOLE_VOICE_FAKE_TEXT", f"{FIRST} {MORE}" if gap < 0.7 else MORE)
            d.line.say(tone(1.5))
            loud = []
            while time.monotonic() < stops + gap + 1.5:         # nothing of it is heard while he speaks
                loud.append(d.line.loud)
                await asyncio.sleep(0.02)
            assert not any(loud)
            await until(lambda: (d.status / ".chat-sam.jsonl").exists() and len(d.chat()) > 1)
            await d.quiet()
            assert [by for by, _ in d.chat()] == ["sam", "quick"] and d.chat()[1][1] == "White."
            assert "paint" in d.chat()[0][1] and "brushes" in d.chat()[0][1]
            assert not d.call.duo.owed and not d.call._owed and "Green" not in str([line.text for line in d.call.duo.lines])
            assert len(list(d.site.surface_dir.glob("*.md"))) == 1 and "Green" not in await d.surface()

    run(go())
    assert '"begun_ms"' in caplog.text and "Green" not in caplog.text


def test_why_a_beginning_was_for_nothing_is_in_the_log(house, caplog):
    caplog.set_level(logging.INFO)

    async def go():
        async with Duo(house) as d:
            pause(d, "What about", speaker="sam")
            pause(d, "What about the shed", speaker="sam")
            pause(d, "What about the shelf", speaker="sam")
            await d.says_("What about the shelf", speaker="unknown")
            await d.quiet()

    run(go())
    assert '"thrown": 3, "thrown_for": {"went_on": 1, "words": 1, "voice": 1}' in caplog.text


def test_the_guess_before_the_voice_is_known_is_never_too_sure():
    """Else the answer begun in the pause is thrown away when this sentence is less clear."""
    v = bridge.Call.__init__.__globals__["Voices"]("sam", "Sam")
    for last, guess in (("sam", "probably:sam"), ("probably:sam", "probably:sam"), ("unknown", "unknown")):
        v._guess = {"speaker": last}
        assert v.guess(brief=False) == {"speaker": guess} and v.guess(brief=True) == {}
    assert all(quick.trusts({"speaker": "probably:sam"}, {"speaker": w}) for w in ("sam", "probably:sam"))
    assert not quick.trusts({"speaker": "probably:sam"}, {"speaker": "unknown"})


def test_the_call_ends_in_a_pause(house):
    async def go():
        async with Duo(house, [0.1, "ASK: On it."]) as d:
            pause(d, "Lock the door")
            await asyncio.sleep(0.3)
            d.signal.end(7, "remote_hangup")
            await until(lambda: d.bridge.call is None)
            assert not (d.status / ".chat-sam.jsonl").exists() and not d.call._ahead

    run(go())


def test_a_voice_is_learned_with_the_quick_one_in_front(house, enrolled, monkeypatch):  # noqa: F811
    """The quick one hands it over. By the time the big one begins it, more has been said."""
    speaker.save_speaker("sam", speaker.FakeEmbedder().embed(tone(2, ROBINS)[::3].astype("float32") / 32768), 5, 1.0)
    speaker.delete_speaker("robin")
    monkeypatch.setattr(learn, "ENOUGH_S", 3.0)
    monkeypatch.setattr(learn, "ENOUGH", 2)

    async def speak(d, words):
        monkeypatch.setenv("ALICE_CONSOLE_VOICE_FAKE_TEXT", words)
        n = len(d.asked)
        d.line.say(tone(2.0, ROBINS))
        await until(lambda: len(d.asked) > n, 20)
        await d.quiet()

    async def go():
        async with Duo(house, "ASK: I'll see to that.", "White.", "I see.", "Right.") as d:
            assert (await d.daemon.learn_voice())["error"] == "not_now"      # she is in no turn on this call
            await speak(d, "Alice please learn my voice")
            _, turn = await d.big(end=False)
            await speak(d, "and what colour is the shed")
            assert await d.daemon.learn_voice() == {"ok": True, "state": "begins"}
            d.daemon.answered(turn, "sam")
            await until(lambda: d.call._voices._lesson._began, 20)
            assert not speaker.phone_prints()
            await speak(d, "well it is quite a long story")
            assert learn.BEGINS in [text for _, text in d.asked_lines()]
            await speak(d, "and that is how it ended")
            await until(lambda: d.call._voices._lesson._said.begun, 20)
            assert [line.text for line in d.call.duo.lines if line.text == learn.LEARNED]

    run(go())
    assert list(speaker.phone_prints()) == ["sam"]


def test_interrupted_twice(house):
    """The second time before the quick one has said a word: one answer, to both."""
    async def go():
        async with Duo(house, "ASK: " + "Let me have a good look at that. " * 6, [1.0, "White."],
                       "The door is white.") as d:
            await d.says_("What's the plan for the shed?")
            _, a = await d.big(end=False)
            await until(lambda: d.call._speaking)
            await asyncio.sleep(duo.SAID_S + 0.3)
            await d.says_("Wait, which colour?")
            await asyncio.sleep(0.3)
            await d.says_("For the door, I mean.")
            assert not a.stopped.is_set()                      # she goes on looking into the first
            doc = await d.surface()
            await d.quiet()
            assert "Wait, which colour? For the door, I mean." in doc       # one message, one answer
            assert [w for w in doc.split("\n") if w.startswith("quick:")] == ["quick: owed"]     # still the first
            assert len(d.asked) == 3
            assert d.asked[2][2][-1]["content"] == "[somebody on Sam's phone] Wait, which colour? For the door, I mean."
            assert [t for by, t in d.chat() if by == "sam"] == [
                "What's the plan for the shed?", "Wait, which colour? For the door, I mean."]
            assert [by for by, _ in d.chat()][:2] == ["sam", "quick cut"] and d.chat()[-1] == ("quick", "The door is white.")
            assert not list(set(d.site.surface_dir.glob("*.md")) - set(d.docs))      # nothing else to answer

    run(go())


@pytest.mark.parametrize("trouble", [RuntimeError("HTTP 429: rate limit"), 5.0, ""])
def test_without_a_quick_answer_the_big_one_answers_as_ever(house, caplog, trouble):
    caplog.set_level(logging.INFO)

    async def go():
        async with Duo(house, [trouble] if trouble else "", "Bye now.") as d:
            t = time.monotonic()
            await d.says_("Is the garage closed?")
            doc, _ = await d.big("Yes, it is closed.")
            assert (time.monotonic() - t < pair.FIRST_S + 0.8) and "\nquick:" not in doc
            assert "hears silence until you answer" in doc and "quick part has" not in doc
            await d.quiet()
            await until(lambda: d.chat() == [("sam", "Is the garage closed?"), ("big", "Yes, it is closed.")])
            await d.says_("Thanks.")
            await d.quiet()
            assert [m["content"] for m in d.asked[1][2][-2:]] == ["Yes, it is closed.", "[somebody on Sam's phone] Thanks."]

    run(go())
    assert "so the big one does" in caplog.text and "garage" not in caplog.text


def test_after_two_failures_she_rests(house):
    async def go():
        async with Duo(house, *[[RuntimeError("x")]] * 2) as d:
            for i in range(3):
                await d.says_(f"Question {i}?")
                doc, _ = await d.big("Yes.")
                await d.quiet()
            assert len(d.asked) == 2

    run(go())


SHED = "The shed was painted in May. It took two tins of green, and one of them is still in the garage."


def test_what_the_quick_one_has_said_already_is_not_said_again(house):
    """It waits while they talk; the quick one reads it as something to come, and says it herself."""
    async def go():
        async with Duo(house, "ASK: Let me check.", "Yes, it was sunny. " + SHED, "Sure.") as d:
            await d.says_("When was the shed painted?")
            _, a = await d.big(end=False)
            await d.quiet()
            free = d.call.duo._floor_is_free
            d.call.duo._floor_is_free = lambda: False           # they are talking
            await a.on_text(f"<say>{SHED}</say>")
            d.daemon.answered(a, "sam")
            await until(lambda: d.call.duo._later)
            await d.says_("Was the weather good?")
            await until(lambda: len(d.asked) == 2 and d.call._speaking)
            assert SHED in d.asked[1][1]                        # so that is how she knows it
            d.call.duo._floor_is_free = free
            await d.quiet()
            await asyncio.sleep(0.5)
            assert " ".join(t for _, t in d.chat()).count("two tins") == 1 and not d.call.duo._later
            assert " ".join(d.spoken()).count("two tins") == 1
            await d.says_("Good.")
            await d.quiet()
            assert "You will say this yourself" not in d.asked[2][1]

    run(go())


@pytest.mark.parametrize("sounded", [True, False])
def test_cut_off_it_does_not_begin_again_by_itself(house, sounded):
    """Not even if it was stopped within the first word. Only if there was no sound of it."""
    async def go():
        async with Duo(house, "ASK: Let me check.", "Sure.") as d:
            await d.says_("When was the shed painted?")
            await d.quiet()
            if not sounded:
                d.call._may_say = lambda sp: sp.turn > 0
            await d.big(f"<say>{SHED}</say>")
            await until(lambda: d.call.duo._saying and (d.call._now is not None or not sounded))
            await until(lambda: not sounded or d.call._now.begun)
            d.call.__dict__.pop("_may_say", None)
            await d.says_("Wait, something else.")
            await d.quiet()
            await asyncio.sleep(0.5)
            whole = [t for by, t in d.chat() if by == "big"]
            assert whole == ([] if sounded else [SHED])
            assert ("You were interrupted while saying this" in d.asked[1][1]) == sounded
            assert ("You will say this yourself" in d.asked[1][1]) != sounded

    run(go())


@pytest.mark.parametrize("heard,stopped,left", [
    ("It was sunny. " + SHED, "", ""),
    ("Yes, the shed was painted in May.", "", "It took two tins of green, and one of them is still in the garage."),
    ("It was sunny.", "", SHED),
    ("It was …", "It was sunny. " + SHED, SHED), ("", SHED, SHED),       # she hadn't come to it
    ("It was sunny. The …", "It was sunny. " + SHED, ""),                # they stopped her in it
    ("The shed was painted in May. It took …", SHED, ""),
])
def test_what_is_left_to_say(heard, stopped, left):
    assert quick.unsaid(SHED, heard, stopped) == left


def test_a_short_answer_is_not_taken_for_said():
    assert quick.unsaid("It's closed.", "Yes, I think the shop is closed on Sundays.") == "It's closed."
    assert quick.unsaid("It's closed.", "Right. It's closed.") == ""


# -- company ----------------------------------------------------------------


async def _party(d):
    """Sam and Nina are both there, and have both been answered."""
    for who in ("sam", "nina"):
        await d.says_("Hello there.", speaker=who)
        await d.quiet()


def test_they_talk_to_each_other_and_she_is_silent(house, caplog):
    caplog.set_level(logging.INFO)

    async def go():
        async with Duo(house, "Hi.", "Hi Nina.", "QUIET:", "QUIET: They are talking about supper.", "Half past six.") as d:
            await _party(d)
            n = len(d.call._speech)
            for words, who in (("Did you bring the salad?", "sam"), ("It is in the car, love.", "nina")):
                await d.says_(words, speaker=who)
                await d.quiet()
            await asyncio.sleep(session.FILL_AFTER_S[0] + 0.5)  # and no "one moment" either
            assert len(d.call._speech) <= n and not d.call._owed and not d.call._speaking
            assert [t for by, t in d.chat() if by != "sam"] == ["Hi.", "Hi Nina.", "…", "…"]
            assert not d.call.duo._failed and not d.call.duo.plain
            # Her name isn't needed.
            await d.says_("What time is it?", speaker="nina")
            await d.quiet()
            assert d.chat()[-1] == ("quick", "Half past six.")
            assert "It is in the car, love." in str(d.asked[-1][2])
            docs = [p.read_text() for p in d.site.surface_dir.glob("*.md")]
            assert sum("has stayed silent" in x for x in docs) == 2 and all("quick: " in x for x in docs)

    run(go())
    assert '"marks": ["QUIET"]' in caplog.text and "one does" not in caplog.text


def test_the_big_one_can_speak_up_when_somebody_was_waiting(house):
    async def go():
        async with Duo(house, "Hi.", "Hi Nina.", "QUIET:") as d:
            await _party(d)
            for _ in range(len(list(d.site.surface_dir.glob("*.md")))):
                await d.surface()
            await d.says_("Is the oven still on?", speaker="nina")
            doc, _ = await d.big("<say>The oven is off.</say>")
            assert "has stayed silent" in doc
            await until(lambda: d.chat()[-1] == ("big", "The oven is off."))

    run(go())


@pytest.mark.parametrize("who", [{}, {"speaker": "sam"}, {"speaker": "unknown"}])
def test_with_one_person_there_is_no_silence(house, who):
    """She isn't told of it, and should she do it all the same, the big one answers."""
    async def go():
        async with Duo(house, "Fine.", "White.", "QUIET:") as d:
            for words in ("How are you?", "Which colour?"):
                await d.says_(words, **who)
                await d.big("-")
                await d.quiet()
            await d.says_("And the door?", **who)
            await d.big("The door is green.")
            await until(lambda: d.chat()[-1] == ("big", "The door is green."))
            assert all("QUIET" not in system for _, system, _ in d.asked)
            assert [t for by, t in d.chat() if by == "quick"] == ["Fine.", "White."]

    run(go())


def test_with_her_name_in_it_she_always_answers(house):
    async def go():
        async with Duo(house, "Hi.", "Hi Nina.", "Green.") as d:
            await _party(d)
            await d.says_("Which colour was it, Alice?", speaker="nina")
            await d.quiet()
            assert "QUIET" in d.asked[1][1] and "QUIET" not in d.asked[2][1] and d.chat()[-1] == ("quick", "Green.")

    run(go())


@pytest.mark.parametrize("voices,several", [
    ([], False), (["", "", ""], False), (["sam", "", "sam"], False), (["unknown"] * 5, False),
    (["sam", "unknown", "sam"], False),                         # Sam, not recognised once
    (["sam", "probably:sam"], False), (["sam", "probably:nina"], False),
    (["multiple"], True), (["sam", "nina"], True), (["unknown", "probably:sam", "unknown"], True),
])
def test_who_is_there(voices, several):
    assert quick.company(voices) is several


def test_she_knows_the_time_at_home_and_who_she_is(monkeypatch):
    class Clock(quick.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2027, 1, 4, 1, 30, tzinfo=datetime.timezone.utc).astimezone(tz)

    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setattr(quick, "datetime", Clock)
    text = quick.prompt(quick.Known(name="Sam"))
    assert "It is Sunday, January 03, 2027, 20:30 where you live." in text
    assert "named after A.L.I.C.E., the 1995 chatbot" in text and "Jason has the ideas" in text


def test_what_was_promised_is_said_when_nobody_speaks(house):
    async def go():
        async with Duo(house, "ASK: Let me check.", "It is " + "very " * 40 + "nice out.") as d:
            await d.says_("What did the disk cost?")
            doc, a = await d.big(end=False)
            assert "quick: owed" in doc and 'Promised, and they are waiting for it: "What did the disk cost?"' in doc
            await d.says_("How is the weather?")
            await until(lambda: len(d.asked) == 2 and d.call._speaking and d.call._now.turn == 2)
            await a.on_text("I look it up. <say>The disk was 89 euros.</say>\n<page>Disk: 89 euros.</page>")
            d.daemon.answered(a, "sam")
            await until(lambda: d.call.duo.page == "Disk: 89 euros.")
            assert d.call.duo._later                           # she waits for the end of the other
            await d.quiet()
            assert d.chat()[-2][1].startswith("It is very") and d.chat()[-1] == ("big", "The disk was 89 euros.")
            assert not d.call.duo.owed and "Already being looked into" in d.asked[1][1]
            await d.says_("Okay.")
            await until(lambda: len(d.asked) == 3)
            assert "Disk: 89 euros." in d.asked[2][1] and "Already being" not in d.asked[2][1]

    run(go())


def test_a_sentence_they_spoke_over_before_it_began_is_said_later(house):
    async def go():
        async with Duo(house, "Quarter past nine.", "Sure.") as d:
            d.call._turns.can_speak = True
            await d.says_("When is the dentist?")
            await d.quiet()
            say = d.call._may_say
            d.call._may_say = lambda sp: sp.turn > 0 and say(sp)           # something is always in the way
            await d.big("<say>Hang on, it is quarter to ten.</say>")
            await until(lambda: d.call.duo._saying)
            d.call._may_say = say
            await d.says_("Good, and...")
            await until(lambda: len(d.asked) == 2)
            assert "right after your next answer" in d.asked[1][1] and "Hang on, it is" in d.asked[1][1]
            await d.quiet()
            assert d.chat()[-1] == ("big", "Hang on, it is quarter to ten.") and len(d.chat()) == 5

    run(go())


@pytest.mark.parametrize("begun", [True, False])
def test_never_mind(house, begun):
    async def go():
        async with Duo(house, "ASK: Let me check.", "DROP: Okay.") as d:
            await d.says_("What did the disk cost?")
            doc, a = await d.big(end=False)
            if not begun:                                       # she is done, and it waits
                d.call._may_say = lambda sp: sp.turn > 0
                await a.on_text("<say>89 euros.</say>")
                await until(lambda: d.call.duo._saying)
            await d.says_("Never mind.")
            await until(lambda: a.stopped.is_set())
            d.call._may_say = lambda sp: True
            d.daemon.answered(a, "sam")
            doc, _ = await d.big("-")
            await d.quiet()
            assert "quick: answered" in doc and not d.call._owed
            assert d.chat()[-1] == ("quick", "Okay.") and "89" not in str(d.chat())

    run(go())


def test_a_promise_never_ends_in_silence(house):
    async def go():
        async with Duo(house, "I'll look that up for you.", "ASK: One moment.") as d:
            await d.says_("What did the disk cost?")            # no ASK:, but a promise
            await d.big("-")
            await until(lambda: any(sp.text == duo.NOTHING for sp in d.call._speech) or d.call._now)
            await d.quiet()
            await d.says_("And the plumber?")
            await d.big("142 euros, in October.")               # she forgot how to say it
            await until(lambda: d.chat()[-1] == ("big", "142 euros, in October."))

    run(go())


@pytest.mark.parametrize("words,ends", [("Okay, talk to you later, bye!", True), ("What did she say?", False)])
def test_hanging_up(house, words, ends):
    async def go():
        async with Duo(house, "ASK: I'm on it.", "BYE: Bye, Sam.") as d:
            await d.says_("Text Nina that I'm late.")
            _, a = await d.big(end=False)
            await d.says_(words)
            if ends:
                await until(lambda: d.bridge.call is None)
                await a.on_text("<say>Nina knows.</say>")       # and what was promised is in the chat
                d.daemon.answered(a, "sam")
                await until(lambda: ("big", "Nina knows.") in d.chat())
                assert ("quick", "Bye, Sam.") in d.chat()
            else:
                await d.quiet()
                assert d.call._end_at is None

    run(go())


def test_a_call_that_ends_while_she_thinks_is_told_all_the_same(house):
    async def go():
        async with Duo(house, [1.5, "Yes."]) as d:
            await d.says_("Lock the door.")
            await asyncio.sleep(0.2)
            d.signal.end(7, "remote_hangup")
            doc = await d.surface()
            assert "Lock the door." in doc and "The call is over by now. Answer in writing." in doc

    run(go())


def test_something_in_the_chat_is_four_words(house):
    async def go():
        async with Duo(house) as d:
            with (d.status / ".chat-sam.jsonl").open("a") as fh:
                fh.write(json.dumps({"id": "x", "from": "alice", "at": "x", "kind": "status",
                                     "text": "The clinic wrote about SECRET"}) + "\n")
            await until(lambda: d.call.duo.in_chat)
            await d.says_("Anything new?")
            await until(lambda: d.asked)
            _, system, messages = d.asked[0]
            assert "\n\nSomething in the chat.\n" in system + "\n" and "SECRET" not in system + str(messages)

    run(go())


def test_a_hint_wears_off(house):
    async def go():
        async with Duo(house) as d:
            await d.says_("One.")
            await d.big("<hint>Ask about the shed.</hint>")
            for i in range(3):
                await d.quiet()
                await d.says_("More.")
                await until(lambda: len(d.asked) == i + 2)
            assert ["Ask about the shed." in system for _, system, _ in d.asked] == [False, True, True, False]

    run(go())


def test_an_old_status_page_means_no_quick_one(house):
    """It would have both of them answer."""
    async def go():
        d = Duo(house)
        d.ready = False
        async with d:
            assert d.call.duo is None
            await d.says_("Hello?")
            assert "\nquick:" not in await d.surface()

    run(go())


# -- what code decides about her words --------------------------------------


@pytest.mark.parametrize("text,known,busy,said,owed", [
    ("I've turned it off.", [], False, quick.INSTEAD, True),
    ("Done!", [], False, quick.INSTEAD, True),
    ("Okay, I just sent it.", [], False, quick.INSTEAD, True),
    ("I've turned it off.", ["I turned off the hall light."], False, "I've turned it off.", False),
    ("I'll text her.", [], False, "I'll text her.", True),
    ("I'll try to stop that order.", [], True, "I'll try to stop that order.", True),
    ("Let me check.", [], False, "Let me check.", True),
    ("Let me check.", [], True, "Let me check.", True),         # something new
    ("I'm still looking into it.", [], True, "I'm still looking into it.", False),
    ("On it.", [], False, "On it.", True),
    ("I haven't sent anything.", [], False, "I haven't sent anything.", False),
    ("I'd go for green.", [], False, "I'd go for green.", False),
    ("I'll look forward to that.", [], False, "I'll look forward to that.", False),
])
def test_no_promise_without_a_hand_over(text, known, busy, said, owed):
    s = quick.check(quick.Sentence(text), known=known, busy=busy)
    assert (s.text, "ASK" in s.marks) == (said, owed)


@pytest.mark.parametrize("raw,said,marks", [
    ("ASK: On it. One moment.", ["On it.", "One moment."], {"ASK"}),
    ("DROP: ASK: Fine. ", ["Fine."], {"DROP", "ASK"}),
    ("Sure. ASK: I'm checking.", ["Sure.", "I'm checking."], {"ASK"}),
    ("[Alice] Hello there!", ["Hello there!"], set()),
    ("It costs 9.50 euros", ["It costs 9.50 euros"], set()),
    ("BYE:", [""], {"BYE"}),
])
def test_marks_are_not_spoken(raw, said, marks):
    async def go():
        async def letters():
            for c in raw:
                yield c
        got = [s async for s in quick.sentences(letters())]
        assert [s.text for s in got] == said and set().union(*(s.marks for s in got)) == marks

    asyncio.run(go())


@pytest.mark.parametrize("who,label", [
    ({}, "[somebody on Sam's phone]"), ({"speaker": "unknown"}, "[a voice you don't know]"),
    ({"speaker": "probably:kate"}, "[probably Kate]"),
    ({"speaker": "kate", "speaker_new": "kate"}, "[Kate; new on this call: greet Kate by name]"),
])
def test_she_is_told_whose_voice_it_is(who, label):
    assert quick.label("Sam", who) == label


# -- nothing private on the page --------------------------------------------


@pytest.fixture
def chats(tmp_path):
    def write(name, *rows):
        (tmp_path / name).write_text("".join(json.dumps(r) + "\n" for r in rows))
    write(".chat.jsonl", {"from": "jason", "at": "1", "text": "The clinic wants me back for another blood test."})
    write(".chat-sam.jsonl",
          {"from": "sam", "at": "2", "text": "is the shed going to be green or grey then", "voice_mode": "call"},
          {"from": "alice", "at": "3", "in_reply_to": "2", "text": "The shed door is white and that is decided."})
    write("turns.jsonl", {"inbound": "Keep the boathouse party for Nina a secret please", "outbound": None})
    return call_director.private_texts(tmp_path, tmp_path / "turns.jsonl")


def test_a_page_repeats_no_other_conversation(chats):
    page = ("Shed: the door is white and that is decided.\n"
            "- He said the clinic wants me back for another blood test. Dentist: Thursday 9:45.\n"
            "- Plan: keep the boathouse party for Nina a secret.\n- Is the shed going to be green or grey then?")
    assert without_private(page, chats()) == (
        "Shed: the door is white and that is decided.\nDentist: Thursday 9:45.\n"
        "- Is the shed going to be green or grey then?")


@pytest.mark.parametrize("typed", [False, True])
def test_only_what_is_marked_leaves_her_turn(tmp_path, chats, typed):
    """Her notes to herself never do, and no page once something typed has joined the turn."""
    sent = []

    async def go():
        a = Direction(bridge=tmp_path / "none", chat_log=tmp_path / "log", at="9", owed=False, private=chats)
        a._w = types.SimpleNamespace(write=lambda b: sent.append(json.loads(b)), close=lambda: None)
        if typed:
            a.elsewhere()
        for d in ("I think SECRET. <sa", "y>Hello ", "there.</say> hm <page>Sam said: the clinic wants me back for "
                  "another blood test.\nDentist: Thursday.</page>"):
            await a.on_stream_delta(StreamDelta(kind="text", key="m:0", delta=d, name=None))
        a.close()

    asyncio.run(go())
    assert "SECRET" not in str(sent) and "blood" not in str(sent)
    if typed:
        assert not any("say" in m or "page" in m for m in sent)
        assert json.loads((tmp_path / "log").read_text())["text"] == "Hello there."
    else:
        assert [m["say"] for m in sent if "say" in m] == ["Hello there."]
        assert [m["page"] for m in sent if "page" in m] == ["Dentist: Thursday."]


def test_the_quick_one_reads_nothing_by_herself():
    """All she sees goes through ``Known`` and the words of the call."""
    known = quick.Known(name="Sam", about="ABOUT", page="PAGE", busy_with=["BUSY"], hint="HINT")
    assert all(x in quick.prompt(known) for x in ("ABOUT", "PAGE", "BUSY", "HINT"))
    source = (quick.__file__, duo.__file__)
    for name in source:
        text = open(name).read()
        assert "open(" not in text and "read_text" not in text and "chat_log" not in text


# -- the setting, and what the big one is told ----------------------------------


@pytest.mark.parametrize("value,model", [
    (True, "claude-sonnet-"), ("haiku-latest", "claude-haiku-"), ("some-model", "some-model"),
    (False, ""), (None, ""), (3, ""),
])
def test_the_setting(tmp_path, value, model):
    speaking = {"calls": {"enabled": True, "allow": [], **({} if value is None else {"quick": value})}}
    assert daemon_calls.quick_model(speaking).startswith(model) and bool(daemon_calls.quick_model(speaking)) == bool(model)
    daemon_calls.Calls(folder=tmp_path, speaking=speaking, book=types.SimpleNamespace(all_principals=lambda: []),
                       owner_id=None, on_no_answer=lambda _n: None).write_policy()
    assert ("quick" in json.loads((tmp_path / "policy.json").read_text())) == bool(model)
    assert bridge.read_policy(tmp_path / "policy.json").quick.startswith(model)


@pytest.mark.parametrize("quick_,queued,surfaces", [
    ({"answered": True, "said": "Hi."}, False, 1), ({"hold": True}, False, 0), ({"answered": False}, True, 1),
])
def test_on_the_owners_own_phone(tmp_path, monkeypatch, quick_, queued, surfaces):
    """Alice is busy with something else. What has been answered isn't shown as waiting."""
    (tmp_path / "status" / "threads").mkdir(parents=True)
    site = server.Config(status_dir=tmp_path / "status", surface_dir=tmp_path / "surface", upload_dir=tmp_path / "up",
                         key="k", port=0, host="127.0.0.1", upload_dir_alias="/x", max_upload=1024)
    monkeypatch.setattr(server._chat_status, "chat_turn_active", lambda _rows: True)
    server.handle_chat(site, {"key": "k", "text": "hello", "input": "voice", "voice_mode": "call",
                              "spoken_over": {"quick": quick_}})
    [row] = [json.loads(x) for x in (tmp_path / "status" / ".chat.jsonl").read_text().splitlines()]
    assert row.get("queued", False) is queued and len(list((tmp_path / "surface").glob("*.md"))) == surfaces


def test_the_prompt_of_the_big_one():
    owed, fine = (load_prompt("speaking.turn.direct", body="B", surface_id="s", left_behind="", owed=o) for o in (True, False))
    assert "there has to be a `<say>`" in owed and "write only `-`" in fine
    assert len(call_quick.NOTE) < 850


def test_silence_is_an_answer_unless_the_turn_broke_off(tmp_path):
    async def go():
        for failed, said, answered in ((False, "", True), (True, "", False), (True, "<say>Hi.</say>", True)):
            a = Direction(bridge=tmp_path / "none", chat_log=None, at="9", owed=False, private=lambda: set())
            await a.on_stream_delta(StreamDelta(kind="text", key="m:0", delta=said, name=None))
            a.close(failed=failed)
            assert a.answered is answered

    asyncio.run(go())


@pytest.mark.parametrize("calls", [True, False])
def test_one_hello_is_enough(house, calls):
    """Whoever has begun it: neither of the two says hello once more."""
    async def go():
        async with Duo(house, "White.", opening=OPENING if calls else "") as d:
            if calls:
                await d.says_("Hello?")
                await until(lambda: d.call._answers and d.call._answers[0].settled)
            await d.says_("Which colour is it?")
            doc = await d.surface()
            await d.quiet()
            [(_, system, messages)] = d.asked                        # the hello itself was put to nobody
            assert "Don't greet Sam a second time" in system
            hello = messages[1]["content"]
            assert hello == OPENING if calls else hello in phrases.hellos(9) + phrases.hellos(14) + phrases.hellos(20)
            assert calls or f'you (quick part): "{hello}"' in doc
            assert "quick: answered" in doc and [by for by, _ in d.chat()][-2:] == ["sam", "quick"]

    run(go())


def test_the_big_one_alone_is_told_of_her_hello():
    note = server.spoken_over_note("Sam", {"before": [], "greeted": "Hey there."}, True)
    assert "Hey there." in note and "answered nothing" in note
    assert "greet" not in server.spoken_over_note("Sam", {"before": [], "greeted": ["x"]}, True)
