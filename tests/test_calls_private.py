"""Private mode on a call: who can switch it on, what ends it, and that nothing of it is
left for the quick one, the chat, the status page or a log.

Real sockets, the real turn machine, status page and daemon parts, as in test_calls_quick.py;
the words of both models are given. Everything said here is invented. ``MARZIPAN`` and
``LIGHTHOUSE`` are in what is private, and must not turn up where a careful call is.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import types
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")

from alice_speaking import call_minutes, call_private, calls as daemon_calls  # noqa: E402
from alice_speaking.infra.signal_rpc import _parse_envelope  # noqa: E402
from core.kernel import StreamDelta  # noqa: E402
from tests.test_alice_console_calls import (  # noqa: E402,F401
    KATES, NOBODYS, ROBINS, SAM, STRANGER, audio, hears, house, run, session, speaker, tone, until, voice)
from tests.test_calls_quick import Duo, pause  # noqa: E402
from tests.test_calls_voices import GUEST, KATE_, ROBIN_, sounds  # noqa: E402,F401
from backend.calls import bridge, private, quick, voices  # noqa: E402

LONG = "The marzipan is hidden behind the lighthouse painting, and nobody else knows about any of it yet. "
CANARIES = ("marzipan", "lighthouse")


def clean(what) -> bool:
    text = what if isinstance(what, str) else json.dumps(what)
    return not any(c in text.lower() for c in CANARIES)


@pytest.fixture(autouse=True)
def enrolled_sam(request, monkeypatch):
    """Sam and Kate have enrolled; a pitch is a person."""
    if "house" not in request.fixturenames:
        return
    request.getfixturevalue("house")

    def by_pitch(_self, x):
        hz = np.fft.rfftfreq(len(x), 1 / 16000)[np.abs(np.fft.rfft(x)).argmax()]
        return np.eye(3, dtype="float32")[int(np.argmin([abs(hz - p) for p in (ROBINS, KATES, NOBODYS)]))]

    monkeypatch.setattr(speaker.FakeEmbedder, "embed", by_pitch)
    monkeypatch.setattr(voice, "CALL_NAME_WAIT_S", 10)
    for name, hz in (("sam", ROBINS), ("kate", KATES)):
        speaker.save_speaker(name, speaker.FakeEmbedder().embed(audio.to_stt(tone(2, hz)).astype("float32") / 32768), 5, 1.0)


def message(text="Earbuds in", *, source=SAM, at=None, **more):
    """A Signal message, as signal-cli logs it."""
    ts = int((time.time() if at is None else at) * 1000)
    return _parse_envelope(json.dumps({"envelope": {
        "source": source, "sourceNumber": source, "timestamp": ts, "dataMessage": {"timestamp": ts, "message": text, **more}}}))


class Signals:
    """Her end of Signal."""

    def __init__(self) -> None:
        self.reacted, self.sent, self.turns = [], [], types.SimpleNamespace(append=lambda _t: None)
        self.signal_transport = self

    async def react(self, _channel, _at, emoji):
        self.reacted.append(emoji)

    async def send(self, out):
        self.sent.append(out.text)


async def text(d, words="Earbuds in", **kw) -> Signals:
    """Sam texts this from his own chat."""
    env, s = message(words, **kw), Signals()
    on = d.daemon.private.texted(env)
    if on is not None:
        await d.daemon.private.switch(s, env, "Sam", on)
    return s


def alone(house, *says, texted=True, **kw) -> Duo:
    """A call with Sam that is private from the start."""
    d = Duo(house, *says, **kw)
    d.settings = {"private": ["sam"]}
    if texted:
        d.before_the_call = text
    return d


def on_paper(d) -> str:
    """All that was written down: the chat, what the status page got, everything in the folder."""
    return "\n".join(p.read_text(errors="replace") for p in d.h.folder.rglob("*") if p.is_file())


async def tell(d, *texts, then=None):
    """Her turn on what was said last; ``then`` happens in the middle of it."""
    doc, a = await d.big(*texts, end=then is None)
    if then is not None:
        await then(a)
    return doc, a


async def more(a, words, n=9):
    await a.on_stream_delta(StreamDelta(kind="text", key=f"m{n}:0", delta=words, name=None))
    await a.on_text(words)


# -- on, and what it is good for ------------------------------------------------------


def test_for_one_call_nothing_is_kept_back_and_nothing_of_it_is_written_down(house, caplog):
    caplog.set_level(logging.DEBUG)

    async def go():
        async with alone(house, "ASK: Let me look.", LONG, "Fine.") as d:
            assert d.call.private
            await d.says_("What did the letter say?", speaker="sam")
            doc, a = await d.big(f"<say>{LONG}</say><page>{LONG}</page>")
            assert a.private and a.real["said"] == "Let me look."
            await d.quiet()
            assert LONG.strip() in d.spoken()
            await d.says_("And what else?", speaker="sam")
            await until(lambda: len(d.asked) == 2)
            name, system, messages = d.asked[-1]
            assert not clean(system) and "PAGE FOR sam" in system and "PUBLIC PAGE" not in system
            assert "nobody else hears you" in system and "others may be listening" not in system
            doc, a = await d.big("-")
            assert "marzipan" in a.real["said"] and "(said in private)" in doc and "And what else?" in doc
            await d.quiet()
            # His words are in the chat as after any call; hers aren't.
            assert [t for by, t in d.chat() if by == "sam"] == ["What did the letter say?", "And what else?"]
            assert {t for by, t in d.chat() if by != "sam"} == {private.SAID}
            d.h.signal = d.signal
            d.signal.end(7, "remote_hangup")
            await until(lambda: d.bridge.call is None)
            await asyncio.sleep(0.3)
            assert clean(on_paper(d))

    run(go())
    assert clean(caplog.text) and "private mode is on" in caplog.text


def test_what_a_careful_call_is_like_does_not_change(house):
    async def go():
        async with alone(house, "Fine.", texted=False) as d:
            await d.says_("How are you?", speaker="sam")
            _, a = await d.big("-")
            await d.quiet()
            [(_, system, _)] = d.asked
            assert not a.private and "PUBLIC PAGE" in system and "others may be listening" in system
            assert '"earbuds in" on Signal' in system and d.chat()[-1] == ("quick", "Fine.")

    run(go())


def test_somebody_without_the_setting_hears_nothing_of_it(house):
    async def go():
        async with Duo(house, "Fine.") as d:
            assert (await text(d)).reacted == [] and not d.call.private
            await d.says_("Earbuds in", speaker="sam")
            await until(lambda: d.asked)
            assert "earbuds" not in d.asked[0][1].lower()

    run(go())


# -- every other way to switch it on ----------------------------------------------------


@pytest.mark.parametrize("words, on", [
    ("earbuds in", True), ("Earbuds in.", True), ("EARBUDS ARE IN", True), ("my headphones are in!", True), (" ear buds in ", True),
    ("AirPods in", True), ("earphones in", True),
    ("earbuds out", False), ("Headphones off.", False), ("“Earbuds out”", False), ("my earbuds are out", False),
    ("earbuds in?", None), ("\"earbuds in\"", None), ("earbuds in 5 minutes", None), ("not earbuds in", None), ("Alice, earbuds in", None),
    ("earbuds in\nKate", None), ("earbuds in, and call me", None), ("> earbuds in", None), ("Sam: earbuds in", None),
    ("I have my earbuds in", None), ("earbuds in earbuds in", None), ("in", None), ("", None), ("earbuds", None)])
def test_the_words(words, on):
    assert call_private.switch(words) is on


def member(pid, address, transport="signal", **kw):
    return types.SimpleNamespace(**{"id": pid, "display_name": pid.capitalize(), "allowed": True, "acts_on_behalf_of": None,
                                    "channels": [types.SimpleNamespace(transport=transport, address=address, preferred=True)], **kw})


def switchboard(setting=("sam",), allow=("sam", "kate", "bot", "gone"), **more):
    people = [member("sam", SAM), member("kate", "+15550100003"), member("bot", "+15550100004", acts_on_behalf_of="sam"),
              member("gone", "+15550100005", allowed=False)]
    book = types.SimpleNamespace(all_principals=lambda: people, lookup_by_native=lambda t, a: next(
        (p for p in people if t == "signal" and p.channels[0].address == a), None))
    return daemon_calls.Calls(folder=Path("/nowhere"), book=book, owner_id="sam", on_no_answer=lambda _n: None, speaking={
        "calls": {"enabled": True, "allow": list(allow), "private": setting if isinstance(setting, str) else list(setting), **more}}).private


def test_a_plain_text_of_his_own_counts():
    p = switchboard()
    assert p.texted(message()) is True and p.texted(message("earbuds out")) is False
    assert p.texted(message("hello")) is None


@pytest.mark.parametrize("env", [
    message(source=STRANGER), message(source="+15550100003"), message(source="+15550100004"), message(source="+15550100005"),
    message(groupInfo={"groupId": "Zm9v"}), message(groupV2={"id": "Zm9v"}),
    message(quote={"id": 1, "author": SAM, "text": "earbuds in"}), message(quote={"id": 1}),
    message(attachments=[{"id": "a.jpg", "contentType": "image/jpeg"}]), message(sticker={"packId": "x"}),
    message(mentions=[{"start": 0, "length": 1, "number": SAM}]), message(forwarded=True), message(storyContext={"x": 1}),
    message(previews=[{"url": "https://example.com"}])])
@pytest.mark.parametrize("setting", [("sam", "kate", "bot", "gone")])
def test_nothing_else_does(env, setting):
    p = switchboard(setting)
    if env.source == "+15550100003":           # Kate is listed here: hers is hers alone
        assert p.texted(env) is True and switchboard().texted(env) is None
    else:
        assert p.texted(env) is None


def test_an_edited_message_and_what_her_own_account_sent():
    ts = 1_700_000_000_000
    body = {"timestamp": ts, "message": "earbuds in"}
    assert _parse_envelope(json.dumps({"envelope": {"source": SAM, "timestamp": ts, "editMessage": {
        "targetSentTimestamp": 1, "dataMessage": body}}})) is None
    own = {"envelope": {"source": SAM, "sourceNumber": SAM, "timestamp": ts, "syncMessage": {"sentMessage": {
        **body, "destination": SAM, "destinationNumber": SAM}}}}
    assert _parse_envelope(json.dumps(own)) is None
    env = _parse_envelope(json.dumps(own), account=SAM)          # linked to his own account
    assert env.from_self_sync and switchboard().texted(env) is None


@pytest.mark.parametrize("setting", [(), "sam", ("Sam",), (True,), ("nobody",)])
def test_the_setting_is_a_list_of_ids(setting):
    assert switchboard(setting).texted(message()) is None


def test_not_with_calls_switched_off_or_for_somebody_who_may_not_call():
    assert switchboard(enabled=False).texted(message()) is None
    assert switchboard(allow=("kate",)).texted(message()) is None


def test_the_policy_names_who_may(tmp_path):
    calls = switchboard()._calls
    calls._folder = tmp_path
    calls.write_policy()
    people = {p.id: p for p in bridge.read_policy(tmp_path / "policy.json").people.values()}
    assert people["sam"].private and not people["kate"].private
    doc = json.loads((tmp_path / "policy.json").read_text())
    for wrong in ("yes", 1, None, ["sam"]):
        doc["people"][0]["private"] = wrong
        (tmp_path / "policy.json").write_text(json.dumps(doc))
        assert not bridge.read_policy(tmp_path / "policy.json").people["sam"].private


@pytest.mark.parametrize("said", ["Earbuds in", "Alice, my earbuds are in now.", "Okay, I've got my headphones in.", "I have my earbuds in"])
def test_saying_it_on_the_phone_changes_nothing(house, said):
    async def go():
        async with alone(house, LONG, texted=False) as d:
            pause(d, said, speaker="sam")
            await d.says_(said, speaker="sam")
            await d.quiet()
            assert not d.call.private and d.asked == []         # and no model decides what to say to that
            assert d.chat()[-1] == ("quick", private.TEXT_IT)
            _, a = await d.big("-")
            assert not a.private

    run(go())


@pytest.mark.parametrize("said, where", [
    ("Earbuds out", "out"), ("okay my earbuds are out now", "out"), ("the headphones are off", "out"), ("Earbuds in.", "in"),
    ("Where are my earbuds?", ""), ("Put the earbuds in the drawer", ""), ("are the earbuds in stock", "")])
def test_what_is_said_about_earbuds(said, where):
    assert private.spoken(said) == where


@pytest.mark.parametrize("ago, ok", [(5, True), (1790, True), (1801, False), (86400, False), (-30, True), (-3600, False)])
def test_it_counts_for_half_an_hour(ago, ok):
    texts = private.Texts()
    texts._began = 0
    assert texts.too_late("sam", time.time() - ago) is not ok
    for nonsense in (None, True, "now", {}, float("nan")):
        assert texts.too_late("sam", nonsense)


def test_half_an_hour_is_counted_until_the_call_begins(monkeypatch):
    texts, now = private.Texts(), private.time.time()
    texts.keep("sam", now)
    monkeypatch.setattr(private.time, "time", lambda: now + private.ARMED_S + 1)
    assert not texts.use("sam")


def test_two_calls_in_a_row(house):
    async def go():
        async with alone(house, LONG, "Fine.") as d:
            sent = message(at=None)
            await d.says_("What is it?", speaker="sam")
            await d.quiet()
            d.signal.end(7, "remote_hangup")
            await until(lambda: d.bridge.call is None)
            # The same text again, or one from during that call that comes in only now.
            for env in (sent,):
                s = Signals()
                await d.daemon.private.switch(s, env, "Sam", True)
                assert s.reacted == [] and "too late" in s.sent[0]
            line = await d.signal.ring(8, number=SAM)
            await until(lambda: line.loud)
            d.call = d.bridge.call
            assert not d.call.private and not d.bridge._texts._texted
            await d.says_("What is it?", speaker="sam")
            await until(lambda: len(d.asked) == 2)
            assert clean(d.asked[-1]) and "others may be listening" in d.asked[-1][1]

    run(go())


def test_a_call_that_never_connected_uses_nothing_up(house):
    async def go():
        async with alone(house, texted=False) as d:
            d.signal.end(7, "remote_hangup")
            await until(lambda: d.bridge.call is None)
            await text(d)
            await d.signal.ring(8, number=SAM)
            d.signal.end(8, "remote_hangup")                    # hung up while it rang
            await until(lambda: d.bridge.call is None)
            line = await d.signal.ring(9, number=SAM)
            await until(lambda: line.loud)
            assert d.bridge.call.private

    run(go())


def test_she_stops_in_the_middle_of_a_word(house):
    """Not only once the other one's sentence is a message: at that moment."""
    async def go():
        async with alone(house, LONG * 4) as d:
            await d.says_("What did the letter say?", speaker="sam")
            await until(lambda: d.call._now is not None and "marzipan" in d.call._now.text)
            word, gen = d.call._now, d.call._gen
            d.call._voices._alarm = "another voice"
            d.call._mind_voices()
            assert d.call._gen > gen and word.dropped and not d.call._ahead
            await until(lambda: d.call._now is not word, 0.3)
            await until(lambda: d.call._now is not None and d.call._now.text == private.NEUTRAL)
            await d.quiet()
            assert clean(d.chat())

    run(go())


def test_what_she_was_saying_is_not_shown_as_still_to_come(house):
    """Somebody else speaks into it, and the quick one answers them at once."""
    async def go():
        async with alone(house, "ASK: Let me look.", "Fine.") as d:
            await d.says_("What did the letter say?", speaker="sam")
            _, _a = await d.big(f"<say>{LONG * 3}</say>")
            await until(lambda: d.call._now is not None and "marzipan" in d.call._now.text)
            await d.says_("Who is that talking there?", speaker="kate")
            await until(lambda: len(d.asked) == 2)
            assert not d.call.private and clean(d.asked[-1])

    run(go())


def test_he_is_told_if_something_he_waits_for_is_not_coming(house):
    async def go():
        async with alone(house, "ASK: Let me look.") as d:
            await d.says_("What did the letter say?", speaker="sam")
            await until(lambda: d.call.duo.owed)
            await d.quiet()
            await text(d, "earbuds out")
            assert not d.call.duo.owed and d.call.duo.lines[-1].words == private.NEUTRAL

    run(go())


def test_a_text_is_for_his_own_calls_only(house):
    async def go():
        async with alone(house) as d:
            assert d.bridge._private("kate", True, private.time.time()) == "not_allowed"
            assert d.bridge._private("sam", True, None) == "late"
            assert d.bridge._private("", False, None) == "" and d.call.private

    run(go())


def test_without_a_voice_to_go_by_it_stays_careful(house, monkeypatch):
    """Then nothing could end it."""
    async def go():
        async with alone(house, "Fine.", texted=False) as d:
            monkeypatch.setattr(speaker, "enrolled", lambda: {"kate": {}})
            s = await text(d)
            assert not d.call.private and s.reacted == [] and "Enroll your voice" in s.sent[0]
            d.signal.end(7, "remote_hangup")
            await until(lambda: d.bridge.call is None)
            assert "Enroll your voice" in (await text(d)).sent[0] and not d.bridge._texts._texted

    run(go())


def test_the_console_or_the_daemon_restarts(house):
    async def go():
        async with alone(house, "ASK: Let me look.", LONG, "Fine.") as d:
            await d.says_("What did the letter say?", speaker="sam")
            # Her daemon: the console knows, so her next turn is private again.
            d.daemon.close()
            old, d.daemon = d.daemon, daemon_calls.Calls(
                folder=d.h.folder, speaking=d.daemon._speaking, book=d.daemon._book, owner_id=None,
                on_no_answer=lambda _n: None, chat_dir=lambda: d.status)
            d.daemon.listen()
            _, a = await d.big(f"<page>{LONG}</page>")
            assert a.private
            # The console: the call is over, and what was texted is forgotten.
            await text(d)
            d._run.cancel()
            await asyncio.wait({d._run})
            assert d.call.ended and not d.call.private
            deps = d.bridge._deps
            d.bridge = bridge.Bridge(d.h.folder, deps)
            d._run = asyncio.create_task(d.bridge.run())
            await until(lambda: d.bridge._quick_ok and d.bridge._listening and d.signal._w)
            await asyncio.sleep(0.2)
            line = await d.signal.ring(9, number=SAM)
            await until(lambda: line.loud)
            assert not d.bridge.call.private
            assert old is not d.daemon

    run(go())


def test_the_setting_is_taken_away_during_a_call(house):
    async def go():
        async with alone(house) as d:
            d.daemon._speaking["calls"]["private"] = []
            d.daemon.write_policy()
            await until(lambda: not d.call.private, 3)

    run(go())


# -- a text during the call ---------------------------------------------------------


def test_texted_during_the_call(house):
    async def go():
        async with alone(house, "Fine.", LONG, "Fine.", texted=False) as d:
            await d.says_("How are you?", speaker="sam")
            _, before = await tell(d, then=lambda a: text(d))    # she has begun on it: this turn stays careful
            assert d.call.private and not before.private
            d.daemon.answered(before, "sam")
            await d.quiet()
            assert d.chat()[-1] == ("quick", "Fine.")
            await d.says_("What did the letter say?", speaker="sam")
            await until(lambda: d.asked[-1][2][-1]["content"].endswith("letter say?"))
            assert "nobody else hears you" in d.asked[-1][1]
            s = await text(d, "earbuds out")
            assert s.reacted == ["👍"] and s.sent == [] and not d.call.private
            await d.says_("How are you now?", speaker="sam")
            await d.quiet()
            assert clean(d.asked[-1]) and clean(d.chat()) and "How are you?" in str(d.asked[-1])

    run(go())


def test_he_says_that_they_are_out(house):
    async def go():
        async with alone(house, LONG, "Okay.") as d:
            await d.says_("What did the letter say?", speaker="sam")
            await d.quiet()
            await d.says_("Earbuds are out.", speaker="sam")
            await d.quiet()
            assert not d.call.private and clean(d.asked[-1])

    run(go())


# -- it ends -------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["unknown", "kate", "multiple"])
def test_another_voice_in_the_middle_of_an_answer(house, who):
    async def go():
        async with alone(house, "ASK: Let me look.", LONG * 4, "Hello there.") as d:
            await d.says_("What did the letter say?", speaker="sam")
            await d.big(f"<page>{LONG}</page><hint>Mention the lighthouse.</hint>")
            await until(lambda: d.call.duo.page)
            await d.quiet()
            await d.says_("Go on.", speaker="sam")
            await until(lambda: d.call._now is not None and "marzipan" in d.call._now.text and d.line.loud)
            assert not clean(d.asked[-1])
            await asyncio.sleep(0.5)
            await d.says_("Who are you talking to?", speaker=who)
            assert not d.call.private and not d.call.duo.page
            assert all(sp.over for sp in d.call._speech if not clean(sp.text))          # not another word of it
            doc, a = await d.big("-")
            assert not a.private and a.was_private and a.real == {} and clean(doc)
            await d.quiet()
            _, system, messages = d.asked[-1]
            assert clean(system) and clean(messages) and "PAGE FOR sam" not in system
            assert "others may be listening" in system and "letter" not in str(d.asked[-1])
            assert messages[-1]["content"].endswith("Who are you talking to?")
            assert [line.words for line in d.call.duo.lines].count(private.NEUTRAL) == 1
            assert clean(d.chat()) and d.chat()[-1] == ("quick", "Hello there.")
            # It doesn't come back by itself, whoever speaks.
            await d.says_("It's only me again.", speaker="sam")
            assert not d.call.private
            _, a = await d.big("-")
            assert not a.private and not a.was_private

    run(go())


@pytest.mark.parametrize("who", [{}, {"speaker": "probably:sam"}, {"speaker": "probably:kate"}, {"speaker": "short"}])
def test_an_unsure_sentence_changes_nothing(house, who):
    async def go():
        async with alone(house, "Fine.", "Fine.") as d:
            await d.says_("Hm.", **who)
            assert d.call.private
            assert (await text(d, "earbuds out")).reacted and not d.call.private
            await d.says_("Hm again.", **who)
            assert not d.call.private

    run(go())


@pytest.mark.parametrize("hz, ends", [(ROBINS, False), (KATES, True), (NOBODYS, None)])
def test_by_the_sound_alone(house, monkeypatch, hz, ends):
    """Spoken on the phone, and noticed in the first pause, before the turn is over. Of a voice
    nobody knows it takes four seconds."""
    async def go():
        async with alone(house, *["Fine."] * 9) as d:
            monkeypatch.setattr(session.Call, "_final", lambda *_a: asyncio.sleep(0))
            d.line.say(tone(1.8, hz))
            await asyncio.sleep(2.6)
            assert d.call.private is (ends is not True)
            if ends is None:
                d.line.say(tone(4.6, hz))
                await until(lambda: not d.call.private, 8)

    run(go())


def test_a_draft_and_what_waited_to_be_said_are_dropped(house):
    async def go():
        async with alone(house, "ASK: Let me look.", LONG, "Hello there.") as d:
            await d.says_("What did the letter say?", speaker="sam")
            d.call._over_her = True                            # he is just speaking, so she has to wait
            _, a = await d.big(f"<say>{LONG}</say>")
            await until(lambda: d.call.duo._later)
            pause(d, "And what", speaker="sam")
            await until(lambda: any(not clean(s) for s in d.call._ahead))
            d.call.careful("a test", say=True)
            assert not d.call.duo._later and not d.call._ahead and d.call.duo._draft is None
            assert not d.call.duo.owed
            d.call._over_her = False
            pause(d, "And what", speaker="unknown")
            await d.says_("And what", speaker="unknown")
            await d.quiet()
            assert clean(d.asked[-1]) and clean(d.spoken()) and clean(d.chat())
            assert private.NEUTRAL in [line.words for line in d.call.duo.lines]
            assert "(said in private)" not in [t for by, t in d.chat() if by == "big"]   # it was never said

    run(go())


@pytest.mark.parametrize("again", [False, True])
def test_what_she_writes_too_late_counts_for_nothing(house, again):
    """Her turn began in private. When she has the answer, somebody else is there; or he is
    alone again, but that is another time."""
    async def go():
        async with alone(house, "ASK: Let me look.", "Hello there.", "Fine.") as d:
            await d.says_("What did the letter say?", speaker="sam")

            async def late(a):
                assert a.private
                d.call.careful("a test", say=True)
                await until(lambda: a.private_over)
                if again:
                    assert (await text(d)).reacted == ["👍"] and d.call.private
                await more(a, f"<say>{LONG}</say><page>{LONG}</page><hint>{LONG}</hint>")
                d.daemon.answered(a, "sam")

            await tell(d, then=late)
            await asyncio.sleep(0.5)
            assert not d.call.duo.page and not d.call.duo._hint and not d.call.duo._later
            await d.says_("Hello?", speaker="sam" if again else "unknown")
            await d.quiet()
            assert clean(d.asked[-1]) and clean(d.spoken()) and clean(on_paper(d))

    run(go())


def test_a_sentence_of_his_goes_on_after_it_has_ended(house):
    """What he said in private isn't joined with what is said now."""
    async def go():
        async with alone(house, [0.5, "Hm."], "Fine.") as d:
            await d.says_("The marzipan", speaker="sam")
            await asyncio.sleep(0.05)
            await text(d, "earbuds out")
            await d.says_("is very sweet")
            await d.quiet()
            assert d.asked[-1][2][-1]["content"].endswith("] is very sweet") and clean(d.asked[-1])

    run(go())


def test_a_careful_page_does_not_repeat_what_was_private(house):
    async def go():
        async with alone(house, "Fine.", "Fine.", "Fine.") as d:
            await d.says_("What did the letter say?", speaker="sam")
            _, a = await d.big(f"<page>{LONG}</page>")
            await d.quiet()
            await d.says_("Who is that?", speaker="unknown")
            _, a = await d.big(f"<page>The shed is green. {LONG}</page><say>Hello. {LONG}</say>")
            await until(lambda: d.call.duo.page)
            assert d.call.duo.page == "The shed is green."
            await d.quiet()
            assert "Hello." in d.spoken() and clean(d.spoken())

    run(go())


def test_the_neutral_sentence_says_nothing():
    assert not any(w in private.NEUTRAL.lower() for w in ("private", "careful", "earbud", "listen", "alone", "voice", "later"))


# -- without the quick one ------------------------------------------------------------


@pytest.mark.parametrize("ends", ["voice", "hang up", None])
def test_alice_alone_on_the_line(house, ends):
    async def go():
        d = alone(house)
        d.ready = False                                        # the status page doesn't know the quick one
        async with d:
            assert d.call.duo is None and d.call.private
            await d.says_("What did the letter say?", speaker="sam")
            _, a = await d.big(LONG * 4, end=False)
            assert a.private
            await until(lambda: any(sp.said for x in d.call._answers.values() for sp in x.parts))
            if ends == "hang up":
                d.signal.end(7, "remote_hangup")
                await until(lambda: d.bridge.call is None)
            else:
                await d.says_("Who is that?", speaker="unknown" if ends else "sam")
                await until(a.stopped.is_set)                  # she needn't go on writing
            d.daemon.answered(a, "sam")
            await asyncio.sleep(0.4)
            assert clean(on_paper(d)) and "(said in private)" in on_paper(d)
            if ends == "hang up":
                assert a.unheard == [("(said in private)", "(said in private)")]
                return
            assert all(sp.over for sp in d.call._speech if not clean(sp.text))
            _, a = await d.big("Hello.")
            assert a.private is (ends is None) and a.was_private is (ends is not None)
            assert ("marzipan" in str(a.real)) is (ends is None)

    run(go())


# -- whose voice it is ------------------------------------------------------------------


def test_what_the_voices_say(sounds, monkeypatch):  # noqa: F811
    v = voices.Voices("robin", "Robin")
    assert v.owner() == "robin" and voices.Voices("nobody").owner() == ""

    def after(who, by, secs):
        v.judge(*sounds.say(who, by, secs))
        return v.alarm()

    assert after(ROBIN_, 0.75, 5) == "" and after(ROBIN_, 0.5, 2) == "" and after(ROBIN_, 0.0, 0.8) == ""
    assert after(KATE_, 0.55, 2) == ""                         # probably Kate
    assert after(KATE_, 0.9, 5) == "another voice" and v.alarm() == ""
    assert after(GUEST, 0.0, 2) == ""                          # a television says a few words
    assert after(GUEST, 0.0, 3) == "another voice"             # …and goes on
    (a, _), (b, _) = sounds.say(ROBIN_, 0.75, 2), sounds.say(GUEST, 0.1, 2)
    sounds.split = [(0.0, 2.0, 0), (2.0, 4.0, 1)]
    v.judge(np.concatenate([a, b]), 4.0)
    assert v.alarm() == "several voices"
    sounds.split = []
    monkeypatch.setattr(sounds, "embed", lambda _x: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        v.judge(*sounds.say(ROBIN_, 0.75, 5))
    assert v.alarm() == "unknown"
    v._looking[1] = voices.time.monotonic() - voices.HANGS_S - 1
    assert v.alarm() == "unknown"


def test_a_voice_that_is_known_too_late_counts_too(house):
    async def go():
        async with alone(house) as d:
            d.call._voices._alarm = "another voice"
            await until(lambda: not d.call.private, 1)
            assert any(sp.text == private.NEUTRAL for sp in d.call._speech) or d.call._now is not None

    run(go())


# -- the daemon and what gets out of it --------------------------------------------------


def test_the_confirmation_is_a_reaction_or_one_line(tmp_path):
    async def go():
        p, s = switchboard(), Signals()
        p._calls._folder = tmp_path                            # nobody is there
        await p.switch(s, message(), "Sam", True)
        call_private.OFF_WAIT_S = 0.01
        await p.switch(s, message("earbuds out"), "Sam", False)
        assert s.reacted == [] and ["staying careful" in s.sent[0], "hang up" in s.sent[1]] == [True, True]
        assert all(len(x) < 180 for x in s.sent)

    run(go())


def test_the_minutes_say_that_something_was_private():
    call = {"began": 0.0, "ended": 100.0, "closed": 100.0, "opening": "", "why": "signal:remote_hangup"}
    rows = [{"from": "sam", "at": "1970-01-01T00:00:10+00:00", "voice_mode": "call", "speaker": "sam", "text": "What is it?"},
            {"from": "alice", "at": "1970-01-01T00:00:12+00:00", "by": "quick", "in_reply_to": "1970-01-01T00:00:10+00:00",
             "text": private.SAID}]
    said = call_minutes.transcript(rows, [call], "Sam")
    assert "you: (said in private)" in said and private.SAID == call_private.SAID


def test_the_prompt_of_the_quick_one():
    def of(**kw):
        return quick.prompt(quick.Known(name="Sam", **kw))

    assert "alone and listens on earbuds" in of(private=True) and "earbuds" not in of()
    assert "earbuds in" in of(may_text=True) and "others may be listening" in of(may_text=True)
    for k in ({}, {"private": True}, {"may_text": True}):
        assert "Confirm in two or three words" in of(**k) and "{" not in of(**k)
