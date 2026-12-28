"""They say something and hang up at once: nothing of it is lost, nothing comes twice, and
what she has to say to it reaches them in writing.

Whole calls against the stand-ins of test_alice_console_calls.py and test_calls_quick.py,
in real time. Everything said here is invented.
"""
from __future__ import annotations

import asyncio
import dataclasses
import importlib
import json
import time
import types

import pytest

pytest.importorskip("numpy")

from alice_speaking import call_minutes, call_over, calls as calls_module  # noqa: E402
from prompts import load as load_prompt  # noqa: E402
from status_site import server  # noqa: E402
from tests.test_alice_console_calls import (  # noqa: E402,F401
    ROBIN, ask, hears, house, more, no_fillers, phrases, run, session, tone, until, voice, words,
)
from tests.test_calls_quick import Duo  # noqa: E402
from tests.test_signal_calls import AT, Console, alice, folder, phone, site, write  # noqa: E402,F401


async def hang_up(h, how="remote_hangup"):
    began = time.monotonic()
    if how == "line":
        h.signal.lines[7].close()
    elif how == "time":
        h.bridge.call.over("alice_hung_up")
    elif how == "signal-cli":
        h.bridge._lost()
    else:
        h.signal.end(7, how)
    await h.over()
    return time.monotonic() - began


# -- the moments, with Alice alone on the line ----------------------------------


@pytest.mark.parametrize("how", ["remote_hangup", "line", "time", "signal-cli"])
@pytest.mark.parametrize("after", [-0.25, 0.3, 0.6])      # s after their last word; she would answer after 0.8
def test_the_last_sentence_goes_out(house, hears, no_fillers, how, after):
    async def go():
        async with house as h:
            h.reply = ""
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            hears("please lock the garage door")
            line.say(words("please lock the garage door"))
            await asyncio.sleep(1.6 + after)
            assert not h.posts
            call = h.bridge.call
            assert await hang_up(h, how) < 3
            assert [t for t, _ in h.posts] == ["please lock the garage door"] and h.about[0]["ended"] is True
            assert call._stream is call._early is None and not call._ring       # and the sound is gone
            assert not call._finals and not call._ears and not call._out

    run(go())


def slow(monkeypatch, secs):
    """The final transcript takes this long."""
    real = voice.transcribe_file

    async def later(*a, **kw):
        await asyncio.sleep(secs)
        return await real(*a, **kw)

    monkeypatch.setattr(voice, "transcribe_file", later)


def test_while_it_is_being_written_down(house, hears, no_fillers, monkeypatch):
    slow(monkeypatch, 1.2)

    async def go():
        async with house as h:
            h.reply = ""
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            hears("please lock the garage door")
            line.say(words("please lock the garage door"))
            await until(lambda: h.bridge.call._finals)
            await hang_up(h)
            assert [t for t, _ in h.posts] == ["please lock the garage door"]
            assert h.about == [{"before": [], "ended": True}]

    run(go())


def test_if_that_takes_too_long_what_was_heard_so_far_goes_out(house, hears, no_fillers, monkeypatch):
    monkeypatch.setattr(session, "LAST_WORDS_S", 0.5)
    slow(monkeypatch, 30)

    async def go():
        async with house as h:
            h.reply = ""
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            hears("please lock the garage door")
            line.say(words("please lock the garage door"))
            await asyncio.sleep(2.0)
            assert await hang_up(h) < 2
            [(text, _)] = h.posts
            assert text.startswith("please lock") and h.about == [{"before": [], "ended": True, "cut_off": True}]

    run(go())


def test_the_recogniser_fails_at_the_end(house, hears, no_fillers, monkeypatch):
    async def broken(*_a, **_kw):
        raise RuntimeError("x")

    monkeypatch.setattr(voice, "transcribe_file", broken)

    async def go():
        async with house as h:
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            hears("please lock the garage door")
            line.say(words("please lock the garage door"))
            await asyncio.sleep(2.0)
            await hang_up(h)
            assert len(h.posts) == 1 and h.posts[0][0].startswith("please lock") and h.about[0]["cut_off"]

    run(go())


def test_two_sentences_and_then_they_hang_up(house, hears, no_fillers):
    """She is thinking about the first one: it is taken back, and she gets both, in order."""
    async def go():
        async with house as h:
            line = await ask(h, hears, "is the front door locked")
            hears("and close the kitchen window")
            line.say(words("and close the kitchen window"))
            await asyncio.sleep(1.9)
            await hang_up(h)
            assert [t for t, _ in h.posts] == ["is the front door locked", "and close the kitchen window"]
            assert h.about[1] == {"before": ["is the front door locked"], "ended": True}

    run(go())


def test_the_first_is_still_on_its_way_to_the_chat(house, hears, no_fillers):
    async def go():
        async with house as h:
            h.reply, real, told = "", h._post, []

            async def post(*a):
                await asyncio.sleep(0.6)
                await real(*a)

            h.bridge._deps = dataclasses.replace(h.bridge._deps, post=post)
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            call = h.bridge.call
            call._tell = lambda **m: told.append(m) or True
            call.over("signal:remote_hangup")                          # just as two turns come out of the machine
            await call._do([{"do": "send", "text": t, "turn": n, "tokens": []}
                            for n, t in enumerate(("lock the front door", "and the back door"), 1)])
            await h.over()
            assert [t for t, _ in h.posts] == ["lock the front door", "and the back door"]
            assert h.about[1]["before"] == ["lock the front door"]
            assert [m["op"] for m in told] == ["wake", "cut", "wake"] or [m["op"] for m in told] == ["wake", "wake", "cut"]
            seconds = [int(float(json.loads(x)["at"])) for x in h.log(None).read_text().splitlines()]
            assert len(set(seconds)) == 2                               # or taking back one takes back both

    run(go())


@pytest.mark.parametrize("sound,text", [
    (tone(1.5, hz=3200), "hello"),                                     # a squeal
    (tone(0.04, amp=0.9), "yeah"),                                     # the phone is put down
    (tone(0.18), "the"),                                               # half a syllable
])
def test_a_noise_at_the_end_is_not_a_message(house, hears, no_fillers, sound, text):
    async def go():
        async with house as h:
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            hears(text)
            line.say(sound)
            await asyncio.sleep(0.3)
            await hang_up(h)
            assert not h.posts

    run(go())


def driver(*steps):
    """The turn driver by itself: a stream is open, these are the requests."""
    async def go():
        from backend.calls.turns import Turns

        t = await Turns.start()
        try:
            await t.ask("pcm", rate=48000, playing=False, busy=False, voice=True, talking=True,
                        b64="AAAA" * 1600)
            return [e for name, req in steps for e in await t.ask(name, **req) if e["do"] != "stream_cancel"]
        finally:
            await t.close()

    return asyncio.run(go())


@pytest.mark.parametrize("seen,final,speech,sent", [
    ("", "Yeah.", 0.4, False), ("", "The", 0.4, False), ("", "Look", 0.35, False),       # nobody heard a word before
    ("stop", "Stop.", 0.35, True), ("", "Turn the heating off.", 0.9, True), ("", "", 0.9, False),
])
def test_what_counts_when_nobody_can_ask(seen, final, speech, sent):
    msg = {"text": seen, "words": [[seen, 0.1, 0.3]] if seen else [], "stable": 0, "audio_ms": 400}
    fx = driver(("partial", {"id": "s1", "msg": msg}), ("hang_up", {}),
                ("final", {"id": "s1", "res": {"text": final, "speech_s": speech}}))
    assert [e["do"] for e in fx if e["do"] in ("stream_final", "send")] == ["stream_final"] + ["send"] * sent


@pytest.mark.parametrize("text,open_", [("Turn off the", True), ("I would like, uh", True), ("Turn it off", False)])
def test_a_sentence_that_breaks_off(text, open_):
    fx = driver(("hang_up", {}), ("final", {"id": "s1", "res": {"text": text, "speech_s": 1}}))
    assert fx[-1]["do"] == "send" and fx[-1]["open"] is open_


@pytest.mark.parametrize("text,asked,only_bye", [
    ("Bye.", False, True), ("Okay, bye!", False, True), ("Alright, thanks Alice, talk to you later.", False, True),
    ("Okay.", False, False), ("Yes, bye.", True, False), ("Yeah, bye.", False, True), ("Bye.", True, True),
    ("Bye, and lock the door.", False, False), ("No, thanks.", True, False), ("", False, False),
    ("Tomorrow.", False, False), ("Have to go, bye.", False, True), ("I've got to go, that's all, bye", False, True),
])
def test_only_a_goodbye(text, asked, only_bye):
    assert phrases.is_goodbye(text, asked=asked) is only_bye


def test_a_goodbye_goes_into_the_chat_and_needs_no_answer(house, hears, no_fillers):
    async def go():
        async with house as h:
            async def yes():
                return True

            h.reply = ""
            h.bridge._deps = dataclasses.replace(h.bridge._deps, quick_ready=yes)
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            hears("okay thanks bye")
            line.say(words("okay thanks bye"))
            await asyncio.sleep(1.2)
            await hang_up(h)
            assert [t for t, _ in h.posts] == ["okay thanks bye"] and h.about[0]["quick"] == {"hold": True}

    run(go())


def test_the_status_page_is_just_being_restarted(house, hears, no_fillers, monkeypatch):
    monkeypatch.setattr(session, "AGAIN_S", (0.3, 0.3, 0.3))
    fails = [ConnectionError(), ConnectionError()]

    async def go():
        async with house as h:
            real = h._post

            async def post(*a):
                if fails:
                    raise fails.pop()
                await real(*a)

            h.reply = ""
            h.bridge._deps = dataclasses.replace(h.bridge._deps, post=post)
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            hears("please lock the garage door")
            line.say(words("please lock the garage door"))
            await asyncio.sleep(1.9)
            await hang_up(h)
            await until(lambda: h.posts)
            assert not fails and len(h.posts) == 1

    run(go())


def test_the_console_stops_in_the_middle_of_a_sentence(house, hears, no_fillers):
    async def go():
        async with house as h:
            h.reply = ""
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            hears("please lock the garage door")
            line.say(words("please lock the garage door"))
            await asyncio.sleep(1.4)
        assert [t for t, _ in h.posts] == ["please lock the garage door"]
        assert h.signal.did("hangupCall") == [{"callId": 7}]

    run(go())


def test_the_next_call_can_come_soon_and_knows_what_belongs_to_the_last(house, hears, no_fillers):
    async def go():
        async with house as h:
            await ask(h, hears, "is the front door locked")
            at = h.at
            await hang_up(h)
            got, _ = await h.request(op="speak", at=at, id="r")
            assert got == {"ok": False, "over": True}
            line = await h.signal.ring(8, number=ROBIN)
            await h.answered(line)
            for op in ("speak", "direct"):
                got, _ = await h.request(op=op, at=at, id="r")
                assert got == {"ok": False, "over": True}
            got, _ = await h.request(op="speak", at="unknown", id="r")     # typed, say: not for the phone, but not over
            assert got == {"ok": False}

    run(go())


# -- the moments, with the quick one in front ----------------------------------


async def docs(d):
    await until(lambda: d.bridge.call is None)
    await asyncio.sleep(0.2)
    return [p.read_text() for p in sorted(d.site.surface_dir.glob("*.md"), key=lambda p: p.stat().st_mtime_ns)] \
        if d.site.surface_dir.exists() else []


@pytest.mark.parametrize("moment", ["she writes", "nothing was heard", "in the middle of it", "heard"])
def test_while_the_quick_one_answers(house, moment):
    async def go():
        long = "Yes, it is locked, as far as the lock says, and the garage is closed as well, as it is every evening. " * 2
        async with Duo(house, [1.5, "Yes."] if moment == "she writes" else "It is." if moment == "heard" else long) as d:
            if moment == "nothing was heard":
                d.call._may_say = lambda _sp: False
            await d.says_("Is the door locked?")
            if moment == "in the middle of it":
                await until(lambda: d.call._speaking)
                await asyncio.sleep(1.2)
            elif moment == "heard":
                await d.quiet()
            else:
                await asyncio.sleep(0.4)
            d.daemon._surface_dir = d.site.surface_dir
            d.signal.end(7, "remote_hangup")
            all_ = await docs(d)
            assert "Is the door locked?" in all_[0]
            # She was told that it is answered. If it wasn't heard, she hears of that.
            assert len(all_) == 1 + (moment in ("nothing was heard", "in the middle of it"))
            if moment == "nothing was heard":
                assert "They heard nothing of it" in all_[1] and "Yes, it is locked" in all_[1]
            elif len(all_) > 1:
                assert 'They heard: "Yes' in all_[1]
            assert [t for by, t in d.chat() if by == "sam"] == ["Is the door locked?"]
            if moment == "she writes":
                assert "call: over" in all_[0] and "has answered this" not in all_[0]
                assert "Phone call, over by now" in all_[0] and "with you now" not in all_[0]

    run(go())


def test_two_sentences_then_a_goodbye_with_the_quick_one(house):
    """She gets one message with all of it, and the chat has each once, in order."""
    async def go():
        async with Duo(house, [5.0, "Yes."], [5.0, "Yes."]) as d:
            await d.says_("Is the door locked?")
            await asyncio.sleep(0.1)
            d.call.over("signal:remote_hangup")
            for i, t in enumerate(("Then lock the garage.", "Okay, bye."), 2):
                await d.call._do([{"do": "send", "text": t, "turn": i, "tokens": [], "open": False}])
            [doc] = await docs(d)
            assert [t for by, t in d.chat()] == ["Is the door locked?", "Then lock the garage.", "Okay, bye."]
            assert doc.index("Is the door locked?") < doc.index("Then lock the garage.")
            assert doc.split("Attachments")[0].count("Then lock the garage.") == 1 and "Okay, bye." not in doc.split("Attachments")[0]

    run(go())


def test_the_big_one_is_busy_with_an_earlier_turn(house):
    """She goes on; what she finds out reaches them, and the new sentence comes after it."""
    async def go():
        async with Duo(house, "ASK: Let me check.") as d:
            woken = []
            d.daemon._surface_dir, d.daemon._on_message = d.site.surface_dir, lambda: woken.append(1)
            await d.says_("What did the disk cost?")
            _, a = await d.big(end=False)
            await asyncio.sleep(1.5)
            d.call.over("signal:remote_hangup")
            await d.call._do([{"do": "send", "text": "And text Nina that I am", "turn": 2, "tokens": [], "open": True}])
            await until(lambda: d.bridge.call is None)
            assert not a.stopped.is_set()
            doc = await d.surface()
            assert "And text Nina that I am" in doc and "cut off in the middle" in doc and "call: over" in doc
            await a.on_text("<say>The disk was 89 euros.</say>")
            d.daemon.answered(a, "sam")
            await until(lambda: ("big", "The disk was 89 euros.") in d.chat())
            left = await d.surface()
            assert "call-over" in d.docs[-1].name and "The disk was 89 euros." in left and "heard nothing" in left
            assert "chat_thread: sam" in left and "voice_mode: call" in left and "call: over" in left

    run(go())


def test_she_has_not_begun_on_it_when_they_hang_up(house):
    async def go():
        async with Duo(house, "ASK: Let me check.") as d:
            await d.says_("What did the disk cost?")
            doc = await d.surface()
            d.signal.end(7, "remote_hangup")
            await until(lambda: d.bridge.call is None)
            at = server.re.search(r"^message_at: (\S+)$", doc, server.re.M)[1]
            a = await d.daemon.answer(at, "sam", d.status, quick="owed")
            assert isinstance(a, call_over.Afterwards) and a.who.id == "sam"
            d.daemon.answered(a, "sam")

    run(go())


# -- her turn afterwards ------------------------------------------------------


OVER = "voice_mode: call\ncall: over\n"


@pytest.fixture
def signal(phone, alice, monkeypatch):  # noqa: F811
    """What left on Signal, at night, with the console open in front of them."""
    sent = []

    async def outbound(channel, text, attachments=None, **kw):
        sent.append((channel.address, text, kw["bypass_quiet"]))

    monkeypatch.setattr(alice, "_dispatch_outbound", outbound)
    presence = importlib.import_module("alice_speaking.infra.presence")
    monkeypatch.setattr(presence, "check_focused", lambda: types.SimpleNamespace(focused=True, focused_within_s=1.0, error=None))
    return sent


def theirs(alice, thread=None):  # noqa: F811
    from alice_speaking.transports.base import ChannelRef

    who = alice._calls._whose(thread)
    return ChannelRef("signal", calls_module.signal_ids(who)[0], durable=True)


@pytest.mark.parametrize("known_by", ["the message", "the console", "nobody listens"])
@pytest.mark.parametrize("ago,awake", [(60, True), (7200, False)])
def test_she_answers_on_signal(phone, alice, folder, signal, known_by, ago, awake):  # noqa: F811
    at = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time() - ago))

    async def act(on, _k):
        assert isinstance(on, call_over.Afterwards)
        await alice._send_message(theirs(alice), "The garage is locked.")
        await write(on, "a1", "Sent.")

    async def go():
        k = await phone(act, at=at, more=OVER if known_by == "the message" else "voice_mode: call\nquick: owed\n")
        assert "send_message" in k.prompt and "<say>" not in k.prompt and "The call is over" in k.prompt
        assert signal == [(theirs(alice).address, "The garage is locked.", awake)]
        assert phone.chat() == [] and "a.md" in phone.handled() and "missed_reply" not in phone.events

    async def with_console():
        if known_by != "the console":
            return await go()
        async with OverConsole(folder):
            await go()

    asyncio.run(with_console())


class OverConsole(Console):
    async def __aenter__(self):
        self.path.parent.mkdir(exist_ok=True)

        async def serve(r, w):
            await r.readline()
            w.write(b'{"ok": false, "over": true}\n')
            w.close()

        self.server = await asyncio.start_unix_server(serve, str(self.path))
        return self


def test_nothing_to_say_and_what_goes_wrong(phone, alice, folder, signal):  # noqa: F811
    async def says(on, text):
        await write(on, "a1", text)

    async def fails(on, _k):
        raise RuntimeError("API error")

    async def sends_and_fails(on, _k):
        await alice._send_message(theirs(alice), "Done.")
        raise RuntimeError("API error")

    async def go():
        await phone(lambda on, _k: says(on, "-"), more=OVER)
        assert phone.chat() == [] and "a.md" in phone.handled() and "missed_reply" not in phone.events
        await phone(lambda on, _k: says(on, "It is locked."), name="b.md", more=OVER)      # she forgot to send it
        assert [r["text"] for r in phone.chat()] == ["It is locked."]
        await phone(fails, name="c.md", more=OVER)
        assert "c.md" not in phone.handled()                                                # once more
        await phone(sends_and_fails, name="d.md", more=OVER)
        assert "d.md" in phone.handled()                                                    # never twice
        assert len(signal) == 1

    asyncio.run(go())


@pytest.mark.parametrize("heard,follows", [("It is locked.", False), ("It is …", True), ("", True)])
def test_they_hang_up_while_she_answers(phone, alice, folder, tmp_path, heard, follows):  # noqa: F811
    alice._calls._surface_dir = tmp_path / "left"

    async def go():
        async with Console(folder, result={"why": "over", "heard": heard}) as _c:
            await phone(lambda on, _k: write(on, "a1", "It is locked."))
            assert [r["text"] for r in phone.chat()] == ["It is locked."]
            left = [p.read_text() for p in alice._calls._surface_dir.glob("*.md")]
            assert len(left) == follows
            if follows:
                assert "You were saying: \"It is locked.\"" in left[0] and f"message_at: {AT}" in left[0]
                assert ("heard nothing" in left[0]) is (heard == "")

    asyncio.run(go())


def test_what_the_status_page_writes(site):  # noqa: F811
    for thread in (None, "partner"):
        server.handle_chat(site, {"key": "k", "text": "lock the", "input": "voice", "voice_mode": "call",
                                  "spoken_over": {"before": [], "ended": True, "cut_off": True}, "thread": thread})
        [p] = site.surface_dir.glob("*.md")
        doc = p.read_text()
        p.unlink()
        assert "\ncall: over\n" in doc.split("\n---")[0] + "\n"
        assert "over by now" in doc and "cut off in the middle" in doc and "hears silence" not in doc
    prompt = load_prompt("speaking.turn.call_over", body="B", surface_id="s", left_behind="", owed=True,
                         name="Sam", recipient="sam")
    assert "`send_message` to `sam`" in prompt and "minutes" in prompt


@pytest.mark.parametrize("question", [True, False])
def test_yes_bye_is_an_answer_if_she_has_asked(house, question):  # noqa: F811
    async def go():
        async with Duo(house, "Shall I order it?" if question else "It is 89 euros.") as d:
            await d.says_("What about the disk?")
            await d.big("-")
            await d.quiet()
            d.call.over("signal:remote_hangup")
            await d.call._do([{"do": "send", "text": "Yes, bye.", "turn": 2, "tokens": []}])
            assert len(await docs(d)) == 1 + question
            assert d.chat()[-1] == ("sam", "Yes, bye.")

    run(go())


def test_the_minutes_have_the_last_words_and_wait_for_her_answer(house, monkeypatch):  # noqa: F811
    monkeypatch.setattr(call_minutes, "WAIT_S", 0)

    async def go():
        async with Duo(house, "All right.") as d:
            await d.says_("The disk was 89 euros.")
            await d.big("-")
            await d.quiet()
            for p in d.site.surface_dir.glob("*.md"):
                p.unlink()                                      # that turn is over
            d.call.over("signal:remote_hangup")
            await d.call._do([{"do": "send", "text": "Send me the invoice.", "turn": 2, "tokens": []}])
            await until(lambda: d.bridge.call is None)
            await asyncio.sleep(0.2)
            minutes = d.daemon.minutes
            minutes.look()
            [entry] = minutes._load()
            rows = call_minutes._rows(d.status / ".chat-sam.jsonl")
            assert "Send me the invoice." in call_minutes.transcript(rows, entry["calls"], "Sam")
            assert minutes.due(d.site.surface_dir) == []        # first her answer to it
            for p in d.site.surface_dir.glob("*.md"):
                p.unlink()
            assert minutes.due(d.site.surface_dir) == [entry["id"]]
            call_over.drop_unheard(d.site.surface_dir, at="x", thread="sam", name="Sam", unheard=[("It is locked.", "")])
            assert minutes.due(d.site.surface_dir) == []        # and what they hung up on

    run(go())
