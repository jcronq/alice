"""Private mode on a call: whose calls begin with it, what ends it, and that nothing of it is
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
from alice_speaking.call_private import real_words  # noqa: E402
from alice_speaking.infra.signal_rpc import _parse_envelope  # noqa: E402
from core.kernel import StreamDelta  # noqa: E402
from tests.test_alice_console_calls import (  # noqa: E402,F401
    KATES, NOBODYS, ROBINS, SAM, STRANGER, audio, hears, house, run, session, speaker, tone, until, voice)
from tests.test_calls_quick import Duo, pause  # noqa: E402
from backend.calls import bridge, private, quick  # noqa: E402
from backend.playing.words import Wish  # noqa: E402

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


def alone(house, *says, careful=False, **kw) -> Duo:
    """A call with Sam that is private from the first word. ``careful``: he has texted that it isn't."""
    d = Duo(house, *says, **kw)
    d.settings = {"private": ["sam"]}
    if careful:
        d.before_the_call = lambda d: text(d, "Not private")
    return d


def on_paper(d) -> str:
    """All that was written down: the chat, what the status page got, everything in the folder."""
    return "\n".join(p.read_text(errors="replace") for p in d.h.folder.rglob("*") if p.is_file())


def seen(d, person="sam") -> "list[tuple[str, str]]":
    """Sam's chat, as somebody who is signed in to the console would see it."""
    rows = [json.loads(x) for x in (d.status / ".chat-sam.jsonl").read_text().splitlines()]
    d.kept.fill(person, rows)
    return [("sam" if r["from"] == "sam" else r.get("by", "big") + (" cut" if r.get("cut") else ""), r["text"]) for r in rows]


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
            await until(lambda: len(d.chat()) == 3)            # she has said it to the end
            await d.says_("And what else?", speaker="sam")
            await until(lambda: len(d.asked) == 2)
            name, system, messages = d.asked[-1]
            assert not clean(system) and "PAGE FOR sam" in system and "PUBLIC PAGE" not in system
            assert "This conversation is private" in system and "others may be listening" not in system
            doc, a = await d.big("-")
            assert "marzipan" in a.real["said"] and a.real["text"] == "And what else?"
            assert "(said in private)" in doc and "what else" not in doc and "letter" not in doc
            await d.quiet()
            # Neither his words nor hers are in the chat, nor in what the big one is sent.
            assert {t for _, t in d.chat()} == {private.SAID}
            d.h.signal = d.signal
            d.signal.end(7, "remote_hangup")
            await until(lambda: d.bridge.call is None)
            await asyncio.sleep(0.3)
            assert clean(on_paper(d)) and "letter" not in on_paper(d) and "what else" not in on_paper(d)
            # He sees all of it, word for word and in its place. Nobody else sees any.
            assert [t for _, t in seen(d)] == ["What did the letter say?", "Let me look.", LONG.strip(), "And what else?", LONG.strip()]
            assert seen(d, "kate") == d.chat()

    run(go())
    assert clean(caplog.text) and "letter" not in caplog.text and "private mode is on" in caplog.text


def test_what_a_careful_call_is_like_does_not_change(house):
    async def go():
        async with alone(house, "Fine.", careful=True) as d:
            await d.says_("How are you?", speaker="sam")
            _, a = await d.big("-")
            await d.quiet()
            [(_, system, _)] = d.asked
            assert not a.private and "PUBLIC PAGE" in system and "others may be listening" in system
            assert "Somebody else may be there now" in system and d.chat()[-1] == ("quick", "Fine.")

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
    ("AirPods in", True), ("earphones in", True), ("private", True), ("Private again.", True), ("It’s private now", True),
    ("not private", False), ("This is not private!", False), ("it isn't private any more", False), ("private off", False),
    ("just us", None), ("somebody's here", None), ("is it private?", None), ("private school starts Monday", None),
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


@pytest.mark.parametrize("said", ["Just us.", "She's gone.", "Okay, private again.", "Alice, my earbuds are in now."])
@pytest.mark.parametrize("who, on", [("sam", True), ("probably:sam", True), ("", True), ("kate", False), ("unknown", False)])
def test_he_says_that_they_are_alone_again(house, said, who, on):
    """Not somebody else: then no model decides what to say to it."""
    async def go():
        async with alone(house, "Good.", careful=True) as d:
            assert not d.call.private
            await d.says_(said, **({"speaker": who} if who else {}))
            assert d.call.private is on
            await d.quiet()
            assert d.chat()[-1] == ("quick", private.SAID if on else private.TEXT_IT) and bool(d.asked) is on
            _, a = await d.big("-")
            assert a.private is on

    run(go())


def test_words_that_are_ordinary_ones_too_count_only_on_the_phone(monkeypatch):
    p = switchboard()
    for words, on in (("just us", True), ("She's gone.", True), ("Somebody's here", False), ("we're not alone", False)):
        monkeypatch.setattr(p._calls, "talking_to", lambda _a: False)
        assert p.texted(message(words)) is None
        monkeypatch.setattr(p._calls, "talking_to", lambda _a: True)
        assert p.texted(message(words)) is on


WHO_IS_THERE = {
    "off": [
        "This is not private.", "It isn't private right now", "not private", "Somebody's here.",
        "Hold on, someone just walked in", "There's somebody with me", "Earbuds out.", "I took my earbuds out",
        "You're on speaker", "We're not alone anymore", "somebody else can hear you", "careful, somebody is listening",
        "I have company", "Addie's here", "The kids are here.", "Katie just walked in", "My wife is listening",
        "I'm in the car with Katie", "Don't say that out loud", "It's not private", "Somebody else is here"],
    "greets": [
        "Hello Addie!", "Hey Katie.", "Hi Mama", "Hey Eddie, how was school?", "Oh, hi Katie.", "Hi, Addie.",
        "One second. Hi Sam!", "hi eddie", "Hello everyone", "Good morning, sunshine", "Hey guys", "Hello.",
        "Hi there.", "Hello there!", "Hey Eddie come here for a second", "Hi Alice and Sam", "Welcome home Katie",
        "wait, hello Mr. Miller"],
    "on": [
        "Just us.", "It's just us again.", "She's gone.", "Okay, they're gone now.", "Private again.", "It's private",
        "We're alone now.", "I'm alone", "Nobody's here.", "Earbuds in.", "Okay, my earbuds are in now",
        "Katie is gone", "everybody left", "Alice, private again", "She left", "No, it's private.",
        "You can talk freely now"],
    "bye": [
        "Bye Katie!", "Bye, Addie.", "See you later, Eddie.", "Okay, good night Addie", "Bye bye sweetie",
        "Love you, bye Mama"],
    "": [
        "Hey Alice, what's the weather?", "Hi Alice.", "Hello Ellis", "Katie said hello to me",
        "Katie said she's coming at five.", "Hey, what's the time?", "Hey what's the time", "Hello?",
        "Can you say hi to Katie?", "Tell Katie hello", "I'll call Katie later", "Hey", "Is it private?",
        "Is she gone?", "What's a private key?", "I want a private room", "Bye Alice", "Okay, bye.",
        "Good night, Alice", "She's gone to the store with the kids", "Nobody else is coming",
        "Hi, I wanted to ask about the garage", "Hey can you turn on the light", "Hey Alice, tell Katie I'm late",
        "Is anybody here?", "The earbuds are in the drawer", "Hello again", "Hey, add milk to the list",
        "Where are my earbuds?", "what does hello mean", "Hello, can you hear me?", "Hi, how are you?",
        "He's gone to bed", "I'm fine with that", "I'm done with dinner", "It's here", "Is Katie here?",
        "Someone's calling me"],
}


@pytest.mark.parametrize("means, text", [(k, t) for k, ts in WHO_IS_THERE.items() for t in ts])
def test_what_he_says_about_who_is_there(means, text):
    assert private.said(text) == means


def test_the_first_hello_of_a_call_is_for_her():
    assert private.said("Hello.", first=True) == "" and private.said("Hello, Katie.", first=True) == "greets"


@pytest.mark.parametrize("ago, ok", [(5, True), (1790, True), (1801, False), (86400, False), (-30, True), (-3600, False)])
def test_it_counts_for_half_an_hour(ago, ok):
    assert private.Texts.too_late(time.time() - ago) is not ok
    for nonsense in (None, True, "now", {}, float("nan")):
        assert private.Texts.too_late(nonsense)


def test_half_an_hour_is_counted_until_the_call_begins(monkeypatch):
    texts, now = private.Texts(), private.time.time()
    assert texts.use("sam")
    texts.careful("sam")
    assert not texts.use("sam") and texts.use("sam")             # for one call
    texts.careful("sam")
    texts.private("sam")
    assert texts.use("sam")
    texts.careful("sam")
    monkeypatch.setattr(private.time, "time", lambda: now + private.ARMED_S + 9)
    assert texts.use("sam")


def test_the_next_call_starts_private_again(house):
    async def go():
        async with alone(house, "Fine.", LONG) as d:
            await d.says_("Somebody's here.", speaker="sam")
            assert not d.call.private
            await d.quiet()
            d.signal.end(7, "remote_hangup")
            await until(lambda: d.bridge.call is None)
            line = await d.signal.ring(8, number=SAM)
            await until(lambda: line.loud)
            assert d.bridge.call.private

    run(go())


def test_a_call_that_never_connected_uses_nothing_up(house):
    async def go():
        async with alone(house) as d:
            d.signal.end(7, "remote_hangup")
            await until(lambda: d.bridge.call is None)
            await text(d, "not private")
            await d.signal.ring(8, number=SAM)
            await until(lambda: d.bridge.call is not None)
            d.signal.end(8, "remote_hangup")                    # hung up while it rang
            await until(lambda: d.bridge.call is None)
            line = await d.signal.ring(9, number=SAM)
            await until(lambda: line.loud, 20)
            assert not d.bridge.call.private

    run(go())


def test_she_stops_in_the_middle_of_a_word(house):
    """He greets somebody: not only once that is a message, and she says nothing about it."""
    async def go():
        async with alone(house, LONG * 4) as d:
            await d.says_("What did the letter say?", speaker="sam")
            await until(lambda: d.call._now is not None and "marzipan" in d.call._now.text)
            word, gen = d.call._now, d.call._gen
            d.call._who_is_there("Hey Alice")
            d.call._who_is_there("Hi Eddie")                    # perhaps not the whole word yet
            assert d.call.private
            d.call._who_is_there("Hi Eddie how")
            assert not d.call.private and d.call._gen > gen and word.dropped and not d.call._ahead
            await asyncio.sleep(0.5)
            assert d.call._now is None and not any(sp.text == private.NEUTRAL for sp in d.call._speech)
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
            await d.says_("Hi Eddie! Who is that talking there?", speaker="sam")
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


def test_nobody_has_to_be_enrolled(house, monkeypatch):
    async def go():
        monkeypatch.setattr(speaker, "enrolled", lambda: {})
        async with alone(house) as d:
            assert d.call.private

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
            assert d.bridge.call.private and old is not d.daemon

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
        async with alone(house, "Fine.", LONG, "Fine.", careful=True) as d:
            await d.says_("How are you?", speaker="sam")
            _, before = await tell(d, then=lambda a: text(d))    # she has begun on it: this turn stays careful
            assert d.call.private and not before.private
            d.daemon.answered(before, "sam")
            await d.quiet()
            assert d.chat()[-1] == ("quick", "Fine.")
            await d.says_("What did the letter say?", speaker="sam")
            await until(lambda: d.asked[-1][2][-1]["content"].endswith("letter say?"))
            assert "This conversation is private" in d.asked[-1][1]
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


@pytest.mark.parametrize("who", ["unknown", "kate", "multiple", "short"])
def test_another_voice_ends_nothing(house, who):
    """A child, a television, or his own voice that isn't recognised."""
    async def go():
        async with alone(house, "ASK: Let me look.", LONG) as d:
            await d.says_("What did the letter say?", speaker="sam")
            await d.big("-")
            await d.quiet()
            await d.says_("Can I have some juice?", speaker=who)
            assert d.call.private
            _, a = await d.big("-")
            assert a.private and "PAGE FOR sam" in d.asked[-1][1]

    run(go())


def test_he_greets_somebody_in_the_middle_of_an_answer(house):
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
            await d.says_("Hello Eddie! Who are you talking to?", speaker="sam")
            assert not d.call.private and not d.call.duo.page
            assert all(sp.over for sp in d.call._speech if not clean(sp.text))          # not another word of it
            doc, a = await d.big("-")
            assert not a.private and a.was_private and a.real == {} and clean(doc)
            # What he said until then she has to know, but not what she said herself.
            assert a.theirs["text"] == "Go on." and clean(a.theirs) and a.wordless
            doc, a = await d.big("-")
            assert a.theirs["text"].startswith("Hello Eddie!") and clean(a.theirs) and "Eddie" not in doc
            await d.quiet()
            _, system, messages = d.asked[-1]
            assert clean(system) and clean(messages) and "PAGE FOR sam" not in system
            assert "others may be listening" in system and "letter" not in str(d.asked[-1])
            assert messages[-1]["content"].endswith("Who are you talking to?")
            assert [line.words for line in d.call.duo.lines].count(private.NEUTRAL) == 0
            assert clean(d.chat()) and "Eddie" not in str(d.chat())       # nobody knows where in that sentence it was over
            assert seen(d)[-2:] == [("sam", "Hello Eddie! Who are you talking to?"), ("quick", "Hello there.")]
            # It doesn't come back by itself. He says goodbye to him, or that they are alone.
            await d.says_("And what else is new?", speaker="sam")
            assert not d.call.private
            doc, a = await d.big("-")
            assert not a.private and not a.was_private and not a.theirs and "what else is new?" in doc
            await d.quiet()
            assert ("sam", "And what else is new?") in d.chat()
            await d.says_("Hey Katie!", speaker="sam")
            await d.says_("Bye, Eddie.", speaker="sam")
            assert not d.call.private                          # she is still there
            await d.says_("Bye Katie, see you later.", speaker="sam")
            assert d.call.private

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


@pytest.mark.parametrize("words, ends", [("hello Katie how was school today", True), ("what is on the list for today", False)])
def test_it_ends_before_the_sentence_is_over(house, monkeypatch, words, ends):
    async def go():
        async with alone(house, *["Fine."] * 9) as d:
            monkeypatch.setattr(session.Call, "_final", lambda *_a: asyncio.sleep(0))
            monkeypatch.setenv("ALICE_CONSOLE_VOICE_FAKE_TEXT", words)
            d.line.say(tone(1.8, KATES))
            await asyncio.sleep(3)
            assert d.call.private is not ends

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
            d.call.careful("a test")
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
                d.call.careful("a test")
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
            await d.says_("Somebody is here.", speaker="sam")
            _, a = await d.big(f"<page>The shed is green. {LONG}</page><say>Hello. {LONG}</say>")
            await until(lambda: d.call.duo.page)
            assert d.call.duo.page == "The shed is green."
            await d.quiet()
            assert "Hello." in d.spoken() and clean(d.spoken())

    run(go())


def test_the_neutral_sentence_says_nothing():
    assert not any(w in private.NEUTRAL.lower() for w in ("private", "careful", "earbud", "listen", "alone", "voice", "later"))


# -- without the quick one ------------------------------------------------------------


@pytest.mark.parametrize("ends", ["greeting", "hang up", None])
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
                await d.says_("Hi Eddie." if ends else "Who is that?", speaker="sam")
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

    assert "This conversation is private" in of(private=True) and "account number" in of(private=True)
    assert "private" not in of() and "Somebody else may be there" in of(may_text=True) and "others may be listening" in of(may_text=True)
    for k in ({}, {"private": True}, {"may_text": True}):
        assert "Confirm in two or three words" in of(**k) and "{" not in of(**k)


# -- his words, too -------------------------------------------------------------------
# What the big one, the minutes and he himself get of them, and that nobody else does.


QUESTION = "Where did I put the lighthouse key?"


async def hang_up(d) -> None:
    d.h.signal = d.signal
    d.signal.end(7, "remote_hangup")
    await until(lambda: d.bridge.call is None)
    await asyncio.sleep(0.3)


def his_and_hers(d) -> set:
    return {t for _, t in d.chat()}


def test_keep_next_about_a_sound_is_private_as_well(house):
    """What he thinks of a sound goes to her without an answer, and the next one begins by itself. Neither
    his words nor what was played is written down."""
    async def go():
        async with alone(house, "Fine.") as d:
            p, did = d.call.player, []
            p.understand = lambda *_a: Wish("next", more=True)
            p.news_and_next = lambda: "Short sounds, played just now: marzipan.wav."
            p.obey = did.append
            await d.says_("The lighthouse one is nice, keep it. Next.", speaker="sam")
            doc, a = await d.big("-")
            assert did == [Wish("next", more=True)] and clean(doc) and private.SAID in doc
            assert a.private and "lighthouse" in a.real["text"] and "marzipan" in a.real["audio"]
            assert "marzipan" in real_words(a.real)
            assert "lighthouse" in dict(seen(d))["sam"] and his_and_hers(d) == {private.SAID}
            assert clean(on_paper(d))

    run(go())


@pytest.mark.parametrize("quick_one", [True, False])
def test_the_whole_call_for_him_and_nothing_for_anybody_else(house, quick_one):
    async def go():
        d = alone(house, "In the marzipan tin.")
        d.ready = quick_one
        async with d:
            await d.says_(QUESTION, speaker="sam")
            doc, a = await d.big("-" if quick_one else "In the marzipan tin.")
            assert a.private and a.real["text"] == QUESTION and clean(doc)
            await d.quiet() if quick_one else await until(lambda: len(d.chat()) == 2)
            await until(lambda: QUESTION in dict(seen(d)).values() and "In the marzipan tin." in dict(seen(d)).values())
            assert his_and_hers(d) == {private.SAID} and seen(d, "kate") == d.chat()
            assert quick_one or d.changed                      # the page hears that the words are there
            await hang_up(d)
            assert clean(on_paper(d))

    run(go())


@pytest.mark.parametrize("careful", [False, True])
def test_what_he_says_as_he_hangs_up_reaches_her_and_no_paper(house, careful):
    """Her turn begins when nobody is on the line any more, and perhaps the console was restarted."""
    async def go():
        async with alone(house, careful=careful) as d:
            await d.call._do([])
            d.n += 1
            d.call._voices.who = lambda *_a: {"speaker": "sam"}
            say, d.call._last_words = d.call._last_words, None

            async def last_words():
                await say()
                await d.call._said_last(QUESTION, d.n, [], False)

            d.call._last_words = last_words
            await hang_up(d)
            doc = await d.surface()
            at = json.loads((d.status / ".chat-sam.jsonl").read_text().splitlines()[-1])["at"]
            if careful:
                assert QUESTION in doc and QUESTION in on_paper(d)
                return
            assert clean(doc) and clean(on_paper(d)) and "call: over" in doc and private.SAID in doc
            d.kept._memory.clear()
            a = await d.daemon.answer(at, "sam", d.status, quick="", over=True, hidden=True)
            assert a.real["text"] == QUESTION and not a.lost and QUESTION in call_private.real_words(a.real)
            a.discreet = True
            await a.on_text("It is in the marzipan tin.")       # she forgot to send it
            d.daemon.answered(a, "sam")
            await until(lambda: "It is in the marzipan tin." in dict(seen(d)).values())
            assert clean(on_paper(d)) and ("sam", QUESTION) in seen(d)
            await until(lambda: d.kept.owed("sam", d.bridge._client_id(d.bridge._policy.people["sam"], at)) is None)
            again = await d.daemon.answer(at, "sam", d.status, quick="", over=True, hidden=True)
            assert again.real == {}                             # once she is done, nobody gets it any more

    run(go())


def test_the_minutes_have_the_words_and_minutes_json_doesnt(house):
    async def go():
        async with alone(house, "In the marzipan tin.") as d:
            await d.says_(QUESTION, speaker="sam")
            await d.big("-")
            await d.quiet()
            await hang_up(d)
            minutes = d.daemon.minutes
            minutes.look()
            [entry] = minutes._load()
            why, who, what = minutes._why_not(entry)
            assert not why and clean(what) and private.SAID in what
            words = (await d.daemon.private.words(person="sam", calls=[c["id"] for c in entry["calls"]]))["words"]
            what = minutes._why_not(entry, words)[2]
            assert QUESTION in what and "you: In the marzipan tin." in what and private.SAID not in what
            assert clean(on_paper(d))
            await d.daemon._ask(op="told", person="sam", calls=[c["id"] for c in entry["calls"]])
            assert (await d.daemon.private.words(person="sam", calls=[c["id"] for c in entry["calls"]]))["words"] == {}
            assert QUESTION in dict(seen(d)).values()           # he still sees it

    run(go())


def test_why_she_calls_isnt_on_paper_either(house):
    async def go():
        d = alone(house, "White.", opening="The marzipan has arrived.")
        async with d:
            [talk] = [json.loads(p.read_text()) for p in d.h.folder.glob("talk-*.json")]
            assert talk["opening"] == private.SAID and clean(on_paper(d))
            assert d.kept.of_calls("sam", [talk["id"]]) == {f"opening-{talk['id']}": "The marzipan has arrived."}
            call = {**talk, "ended": talk["began"] + 9, "closed": talk["began"] + 9, "why": ""}
            said = call_minutes._one_call([], call, d.kept.of_calls("sam", [talk["id"]]))[1]
            assert said == ["you, when they picked up: The marzipan has arrived."]

    run(go())


@pytest.mark.parametrize("req", [
    {"op": "words", "person": "kate"}, {"op": "words", "person": "nobody"}, {"op": "words"}, {"op": "words", "person": "sam"},
    {"op": "words", "person": "sam", "at": "2020-01-01T00:00:00-0500"}, {"op": "words", "person": "sam", "calls": []},
    {"op": "words", "person": "sam", "calls": ["talk-00000000", "../sam", 3, None]}, {"op": "words", "person": "../sam", "calls": ["x"]},
    {"op": "keep", "person": "kate", "id": "x", "text": "y"}, {"op": "keep", "person": "sam", "id": "", "text": "y"}])
def test_the_bridge_gives_no_words_for_a_guess(house, req):
    async def go():
        async with alone(house, "In the marzipan tin.") as d:
            await d.says_(QUESTION, speaker="sam")
            await d.big("-")
            await d.quiet()
            got = await d.daemon._ask(**req)
            assert got and clean(got) and not got.get("words") and not got.get("real")

    run(go())


def test_a_sentence_begun_in_private_stays_so(house, monkeypatch):
    """He greets somebody at the end of a long sentence. Its beginning wasn't for them."""
    async def go():
        async with alone(house, "Hello there.", "Fine.") as d:
            d.call._stream = object()                          # he is speaking
            d.call.careful("a test")
            d.call._stream = None
            await d.says_("So the marzipan is gone, oh hello Eddie", speaker="sam")
            await d.quiet()
            assert clean(on_paper(d)) and "Eddie" in str(seen(d))
            doc, a = await d.big("<say>It is done.</say>")
            assert not a.private and "marzipan" in a.theirs["text"] and a.wordless
            await until(lambda: ("big", "It is done.") in seen(d))
            assert ("big", private.SAID) in d.chat() and d.call.duo.lines[-1].written("x") == private.SAID
            await d.says_("How are you?", speaker="sam")
            await d.quiet()
            assert ("sam", "How are you?") in d.chat() and ("quick", "Fine.") in d.chat()

    run(go())


def test_with_no_place_for_the_words_the_call_goes_on(house):
    async def go():
        async with alone(house, "In the marzipan tin.") as d:
            d.kept._folder = None
            await d.says_(QUESTION, speaker="sam")
            _, a = await d.big("-")
            assert a.real["text"] == QUESTION
            await d.quiet()
            assert his_and_hers(d) == {private.SAID} and seen(d) == d.chat() and clean(on_paper(d))

    run(go())
