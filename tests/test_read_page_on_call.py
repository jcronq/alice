"""Pages of the console read out on a call and in a conversation (apps/alice-console/backend/playing/pages.py).

A real phone line or web socket and the real engine; the pages, and the voice that reads them, are made here: every
sentence is a tone, and its pitch says which sentence it is."""
from __future__ import annotations

import asyncio
import dataclasses
import json
import time

import pytest

np = pytest.importorskip("numpy")
av = pytest.importorskip("av")
pytest.importorskip("websockets")

from tests.test_alice_console_calls import (  # noqa: E402,F401
    ROBIN, enrolled, hears, house, no_fillers, run, session, tone, until, voice, words)
from tests.test_console_conversation import Desk  # noqa: E402
from tests.test_conversation_audio import allow, ask, media, save, steps  # noqa: E402,F401

from backend.calls.audio import RATE  # noqa: E402
from backend.playing.pages import PageItem, Shelf, decoded, meant  # noqa: E402
from backend.playing.places import Places  # noqa: E402
from backend.playing.words import Wish, go as says_go, to_section, understand  # noqa: E402
from backend.reading import reader as reader_module  # noqa: E402
from backend.reading import text as rt  # noqa: E402
from backend.reading import voice as rv  # noqa: E402
from backend.reading.pages import Page  # noqa: E402
from backend.reading.reader import Reader  # noqa: E402
from fastapi import HTTPException  # noqa: E402

PLAN = """# The boat house

Intro one is here. Intro two is here. Intro three is here.

## What we know

Fact one is this. Fact two is this. Fact three is this.

## Decisions

Choice one is red. Choice two is blue. Choice three is green.

## Open questions

Question one waits. Question two waits.
"""
SECONDS = 2.0                # each sentence


class Says:
    """The reading voice: every new sentence is a tone of its own."""

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.wait = 0.0

    def hz(self, text: str) -> int:
        return 300 + 40 * self.asked.index(text)

    async def say(self, text: str, _voice: str) -> bytes:
        if text not in self.asked:
            self.asked.append(text)
        await asyncio.sleep(self.wait)
        n = int(SECONDS * rv.RATE)
        return rv.encode((8000 * np.sin(2 * np.pi * self.hz(text) * np.arange(n) / rv.RATE)).astype("int16"))


class Pages:
    """The console's pages; Robin may open them, Sam may not."""

    def __init__(self) -> None:
        self.texts = {"page/boat-house": ("The boat house", PLAN), "page/garden": ("The garden", "# The garden\n\n" + "Dig and plant some more here. " * 5),
                      "review/new-map": ("Look at the new map", "# Look at the new map\n\nThe valley is redrawn with the river in it."),
                      "review/old-map": ("Look at the old map", "# Look at the old map\n\nThe valley is drawn without any river at all."),
                      "file/new-map/1-ab-soil.txt": ("The soil report", "The soil is dry and there is a lot of sand in it, they say."),
                      "page/tiny": ("Tiny", "Two words."), "about": ("What Alice knows about you", "You like boats and the smell of tar, and you hate the cold.")}
        self.hand: dict[str, bytes] = {}
        self.opened: list[tuple[str, str]] = []

    async def get(self, name, s):
        self.opened.append((name, s["p"]))
        if name not in self.texts:
            raise HTTPException(404, "not found")
        title, text = self.texts[name]
        return Page(title, sound=f"/api/{name}/x") if name in self.hand else Page(title, text)

    async def names(self, _s):
        return [(n, t) for n, (t, _) in self.texts.items() if not n.startswith("file/")]

    async def documents(self, slugs, _s):
        return [(n, f"{t} (x)") for n, (t, _) in self.texts.items() if n.startswith("file/") and n.split("/")[1] in slugs]

    async def sound(self, name, _s):
        return self.hand[name]


@pytest.fixture
def shop(house, media, tmp_path, monkeypatch):  # noqa: F811
    """``await shop(house)`` once calls are on."""
    pages, says = Pages(), Says()
    reader = Reader(pages, lambda: tmp_path / "audio" / "pages", says)
    pages.says, pages.reader = says, reader

    def shelf(who):
        return Shelf(reader, lambda: {"p": "robin", "role": "owner", "u": "robin"} if who.id == "robin" else None, who.id)

    async def on(h, people=("robin", "sam")):
        h.bridge._deps = dataclasses.replace(h.bridge._deps, pages=shelf)
        allow(h, media, people)
        await until(lambda: h.bridge.library is not None and h.bridge.person_of(None).audio)
        return pages

    pages.shelf, on.pages = shelf, pages
    yield on
    reader.close()


def pitch(x, rate) -> float:
    x = np.asarray(x, "float64")
    f = np.abs(np.fft.rfft(x * np.hanning(len(x)), 1 << 17))
    return float(np.argmax(f) * rate / (1 << 17))


def heard_now(c, pages, secs=0.25) -> str:
    """Which sentence is heard at the client just now?"""
    hz = pitch(np.frombuffer(bytes(c.heard[-int(24000 * secs) * 2:]), "<i2"), 24000)
    i = round((hz - 300) / 40)
    return pages.says.asked[i] if 0 <= i < len(pages.says.asked) and abs(hz - 300 - 40 * i) < 8 else ""


def place(tmp_path, name="page/boat-house"):  # noqa: F811
    return Places(tmp_path / "audio" / "pages", "robin").get(name)


# ── which page ──


def test_found_by_title(shop):
    async def go():
        s = shop.pages.shelf(type("Who", (), {"id": "robin"}))
        for what, name in (("the boat house", "page/boat-house"), ("boat house", "page/boat-house"), ("pages/page/garden", "page/garden"),
                           ("pages/page/garden (The garden)", "page/garden"), ("new map", "review/new-map"), ("the soil report", "file/new-map/1-ab-soil.txt"),
                           ("review/old-map", "review/old-map")):
            assert getattr((await s.pick(what))[0], "name", None) == name, what
        assert (await s.pick("map"))[0] is None and {i.name for i in (await s.pick("map"))[1]} == {"review/new-map", "review/old-map"}
        assert await s.pick("the moon landing") == (None, [])
        assert len(await s.find("")) == 6
        other = shop.pages.shelf(type("Who", (), {"id": "sam"}))
        with pytest.raises(PermissionError):
            await other.find("boat house")
        with pytest.raises(PermissionError):
            await other.read(PageItem("page/boat-house", ""))

    run(go())


def test_headings_are_known_and_the_sound_is_the_same_as_before():
    said, heads = rt.with_headings(PLAN)
    assert said == rt.pieces(PLAN) and [t for _, t in heads] == ["The boat house", "What we know", "Decisions", "Open questions"]
    assert [said[i][0] for i, _ in heads] == ["The boat house.", "What we know.", "Decisions.", "Open questions."]
    assert rt.with_headings("## 2. Rings\n\ntext here")[1] == [(0, "2. Rings")]


# ── what they say ──

TITLES = ["The boat house", "What we know", "Decisions", "Open questions", "Costs and time", "Costs and people"]


@pytest.mark.parametrize("text, wish", [
    ("Go to the decisions.", Wish("seek", chapter="decisions")), ("okay skip to the open questions please", Wish("seek", chapter="open questions")),
    ("Can you go back to the decision section?", Wish("seek", chapter="decision")), ("jump ahead to the part about open questions", Wish("seek", chapter="open questions")),
    ("Go back to the beginning.", Wish("seek", to_s=0.0)), ("start over", Wish("seek", to_s=0.0)),
    ("Go to the costs.", None), ("Go to the store.", None), ("What are the decisions?", None), ("Did we go to the decisions?", None),
    ("I don't like the decisions", None)])
def test_go_to_a_section(text, wish):
    assert to_section(text, lambda w: meant(w, TITLES)) == wish


def test_other_words_for_a_page():
    assert understand("Next section.", near=True) == Wish("seek", chapter=1) and understand("previous section", near=True) == Wish("seek", chapter=-1)
    assert understand("Go on with the page.", near=False) == Wish("resume")
    for yes in ("Go.", "Yes, please.", "Okay, go ahead.", "I'm ready.", "Read it to me.", "Start reading"):
        assert says_go(yes), yes
    for no in ("Hello?", "Who is this?", "Not now.", "No.", "Wait a second", "Go to the store"):
        assert not says_go(no), no


# ── in a conversation ──


@pytest.mark.parametrize("player", [False, True])
def test_it_is_read_paused_and_goes_to_a_heading(house, hears, no_fillers, shop, tmp_path, player):  # noqa: F811
    async def go():
        house.reply = "Noted."
        async with Desk(house) as d:
            pages = await shop(d.h)
            c = await d.client(player=player)
            asked = time.monotonic()
            got = await ask(d.h, do="play", what="the boat house", kind="pages")
            assert got["ok"] and "“The boat house”" in got["now"] and time.monotonic() - asked < 2
            p = d.talk().player
            await until(lambda: heard_now(c, pages) == "Intro one is here." and p._read.i == 1 and p._read.into > 0.6)
            assert all(m.get("type") != "player" for m in getattr(c, "news", []))      # also a client that plays files gets it mixed in
            # A remark in the middle of a sentence: it stops, and she can see where.
            hears("make that one shorter")
            c.say(words("make that one shorter")[::3].tobytes())
            await until(lambda: not p.playing)
            await until(lambda: d.h.posts)
            assert "A page of the console" in d.h.about[0]["audio"] and "is paused" in d.h.about[0]["audio"]
            text = (await ask(d.h, do="text"))["text"].splitlines()
            assert text[0] == "[The boat house]" and text[-1] == "(It stopped there.)" and text[-2] in ("Intro one is here.", "Intro two is here.")
            assert not any("Fact" in t or "Choice" in t for t in text)
            await until(lambda: not d.talk()._busy and c.states[-1] == "listening")
            stopped = p._read.i
            hears("go on")
            c.say(words("go on")[::3].tobytes())
            await until(lambda: p.playing and p._rolling)
            assert p._read.i in (stopped, stopped + 1) and len(d.h.posts) == 1
            # By rule, though nothing of that part is made in its turn yet.
            hears("go to the decisions")
            c.say(words("go to the decisions")[::3].tobytes())
            await until(lambda: heard_now(c, pages) == "Choice one is red.")
            assert len(d.h.posts) == 1
            await ask(d.h, do="pause")
            assert "“Decisions”" in (await ask(d.h, do="status"))["now"]
            await until(lambda: place(tmp_path).get("mark"))
            for how, i in (({"chapter": "open questions"}, 12), ({"chapter": -1}, 8), ({"chapter": 0}, 8), ({"by_s": -5.0}, 5), ({"to_s": 0.0}, 0), ({"chapter": 1}, 4)):
                await ask(d.h, do="seek", **how)
                await ask(d.h, do="pause")
                assert p._read.i == i, how
            assert (await ask(d.h, do="seek", chapter="the weather"))["error"] == "no_chapter"

    run(go())


def test_what_she_sees_of_it_is_what_they_heard(house, hears, no_fillers, shop):  # noqa: F811
    async def go():
        async with Desk(house) as d:
            pages = await shop(d.h)
            c = await d.client()
            assert (await ask(d.h, do="play", what="boat house", chapter="open questions"))["ok"]
            r = d.talk().player._read
            await until(lambda: heard_now(c, pages) == "Question one waits." and r.i == 13 and r.into > 0.5)
            assert (await ask(d.h, do="seek", chapter="what we know"))["ok"]
            await until(lambda: heard_now(c, pages) == "Fact one is this." and r.i == 5 and r.into > 0.5)
            await ask(d.h, do="pause")
            assert (await ask(d.h, do="text"))["text"] == "[Open questions]\nQuestion one waits.\n[What we know]\nFact one is this.\n(It stopped there.)"
            assert (await ask(d.h, do="text", what="question"))["text"] == "[Open questions]\nQuestion one waits."
            assert "Choice" not in (await ask(d.h, do="text", what="choice"))["text"]
            assert "Fact one is this." in d.talk().player.lately()

    run(go())


def test_the_place_is_the_pages_own(house, shop, tmp_path):  # noqa: F811
    """What the Read aloud button has kept counts here, and the other way round. After a change: the same sentence, else its section."""
    async def go():
        async with Desk(house) as d:
            pages = await shop(d.h)
            s = {"p": "robin"}
            script = await pages.reader.script("page/boat-house", s)
            pages.reader.sounds.want(script.key, script.name, script.said, script.voice)
            await until(lambda: pages.reader.sounds.size(script.key)[1])
            pages.reader.keep(script, "robin", 6, 0.5)              # "Fact two", from the page
            kept = place(tmp_path)
            assert kept["key"] == script.key and kept["at"] > 10
            await d.client()
            assert (await ask(d.h, do="play", what="boat house"))["ok"]
            p = d.talk().player
            assert p._read.i == 6 and p._read.into >= 0.5
            await until(lambda: p._read.i == 7 and p._read.into > 0.3)
            await ask(d.h, do="stop")
            await until(lambda: place(tmp_path)["i"] == 7)
            again = place(tmp_path)
            assert again["key"] == script.key and again["at"] == pytest.approx(kept["at"] + SECONDS + 0.15, abs=2)      # a time, for the button
            for change, sentence in ((("Intro one is here. ", ""), "Fact three is this."), (("Fact three is this.", "Fact four is new."), "What we know."),
                                     (("## What we know", "## All else"), "The boat house.")):
                pages.texts["page/boat-house"] = ("The boat house", pages.texts["page/boat-house"][1].replace(*change))
                pages.reader.save("robin", "page/boat-house", {k: v for k, v in again.items() if k != "when"})
                assert (await ask(d.h, do="play", what="boat house"))["ok"]
                assert p._read.script.said[p._read.i][0] == sentence
                await ask(d.h, do="stop")

    run(go())


def test_a_page_made_by_hand_and_its_end(house, shop, tmp_path):  # noqa: F811
    async def go():
        async with Desk(house) as d:
            pages = await shop(d.h)
            pages.hand["review/new-map"] = save(tmp_path / "x.mp3", steps(4), codec="mp3").read_bytes()
            c = await d.client(player=True)
            assert (await ask(d.h, do="play", what="new map"))["ok"]
            p = d.talk().player
            await until(lambda: c.loud and p._now > RATE)
            await ask(d.h, do="pause")
            await until(lambda: place(tmp_path, "review/new-map").get("at", 0) > 0.5)
            assert place(tmp_path, "review/new-map")["key"] == "/api/review/new-map/x"
            assert (await ask(d.h, do="resume"))["ok"]
            await until(lambda: p._ended)
            assert not pages.says.asked and "to the end" in p.line()
            await until(lambda: place(tmp_path, "review/new-map")["at"] == 0)

    run(go())


# ── who may ──


def test_only_pages_they_may_open(house, shop):  # noqa: F811
    async def go():
        async with Desk(house) as d:
            pages = await shop(d.h)
            await d.client("sam")
            for req in ({"do": "play", "what": "boat house", "kind": "pages"}, {"do": "find", "what": "", "kind": "pages"},
                        {"do": "play", "what": "pages/page/boat-house", "kind": "pages"}):
                assert (await ask(d.h, person="sam", **req))["error"] == "not_allowed"
            assert (await ask(d.h, person="sam", do="play", what="boat house"))["error"] == "not_found"
            assert "pages/" not in json.dumps(await ask(d.h, person="sam", do="find", what="boat house"))
            assert not pages.opened and not pages.says.asked
            await d.client()
            assert (await ask(d.h, do="play", what="tiny", kind="pages"))["error"] == "no_text"
            assert (await ask(d.h, do="play", what="pages/page/none", kind="pages"))["error"] == "not_found"
            got = await ask(d.h, do="play", what="the map", kind="pages")
            assert got["error"] == "which" and "pages/review/new-map (Look at the new map)" in got["items"]
            assert "pages/page/boat-house (The boat house)" in (await ask(d.h, do="find", what="boat house"))["items"]
            # What she knows about them: only when nobody else can listen.
            assert (await ask(d.h, do="play", what="pages/about"))["error"] == "company"
            d.talk().private = True
            assert (await ask(d.h, do="play", what="pages/about"))["ok"]
            await ask(d.h, do="pause")
            d.talk().private = False
            assert (await ask(d.h, do="resume"))["error"] == "company"

    run(go())


def test_the_consoles_own_rule_says_who(monkeypatch, tmp_path):
    from backend import main

    (tmp_path / "principals.yaml").write_text("principals:\n  olive: {role: owner, primary: true}\n  second: {role: owner}\n  pat: {role: household}\n")
    monkeypatch.setenv("ALICE_CONSOLE_PRINCIPALS", str(tmp_path / "principals.yaml"))
    monkeypatch.setattr(main, "AUTH_FILE", tmp_path / "auth.json")
    for who, at in (("olive", tmp_path / "auth.json"), ("second", tmp_path / "users/second/auth.json"), ("pat", tmp_path / "users/pat/auth.json")):
        at.parent.mkdir(parents=True, exist_ok=True)
        at.write_text(json.dumps({"username": who}))
    assert main._signed_in(None) == {"p": "olive", "role": "owner", "u": "olive"}
    assert main._signed_in("second")["p"] == "second"
    assert main._signed_in("pat") is None and main._signed_in("nobody") is None and main._signed_in("olive") is None


# ── she calls to read it ──


def test_she_calls_and_go_starts_it(house, hears, no_fillers, shop):  # noqa: F811
    async def go():
        async with house as h:
            pages = await shop(h)
            calling = asyncio.create_task(h.request(op="call", to="robin", opening="It's Alice. I'll read you the boat house. Say go.", read_page="boat house"))
            await until(lambda: h.signal.did("startCall"))
            assert pages.says.asked[0] == "The boat house."                                 # before the phone rings
            p = h.bridge.call.player
            await until(lambda: h.bridge.call.answered and 900 in h.signal.lines)
            line = h.signal.lines[900]
            hears("hello")
            line.say(words("hello"))
            await until(lambda: h.bridge.call._first is None and h.bridge.call._saying)
            await until(lambda: not h.bridge.call._speaking)
            assert not p.playing and "stands ready" in p.line()
            hears("yes go ahead")
            line.say(words("yes go ahead"))
            await until(lambda: p.playing)
            began = time.monotonic()
            await until(lambda: p._rolling and p._now > RATE // 10)
            assert time.monotonic() - began < 1 and not h.posts
            assert (await calling)[0]["ok"]

    run(go())


@pytest.mark.parametrize("page, why, items", [("the moon", "not_found", 0), ("map", "which", 2), ("tiny", "no_text", 0)])
def test_their_phone_doesnt_ring_for_a_page_there_isnt(house, shop, page, why, items):  # noqa: F811
    async def go():
        async with house as h:
            await shop(h)
            got, _ = await h.request(op="call", to="robin", opening="Hi.", read_page=page)
            assert (got["ok"], got["error"], got["why"], len(got["items"])) == (False, "no_page", why, items)
            assert not h.signal.did("startCall")
            await until(lambda: h.bridge.call is None)

    run(go())


# ── the sound ──


def test_a_sentence_before_its_turn(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(voice, "VOICE_BACKEND", "fake")
        monkeypatch.setattr(voice, "SETTINGS_FILE", tmp_path / "voice.json")
        pages, says = Pages(), Says()
        reader = Reader(pages, lambda: tmp_path / "pages", says)
        x = await reader.script("page/boat-house", {"p": "robin"})
        says.wait = 0.05
        reader.sounds.want(x.key, x.name, x.said, x.voice)
        data = await reader.sounds.sentence(x.key, 9)
        assert says.asked.index("Choice one is red.") <= 2                      # it didn't wait for the eight before it
        assert pitch(decoded(data)[RATE // 2:RATE], RATE) == pytest.approx(says.hz("Choice one is red."), abs=4)
        assert len(decoded(data)) == len(data) // rv.FRAME * 1152
        await until(lambda: reader.sounds.size(x.key)[1])
        assert sorted(says.asked) == sorted(t for t, _ in x.said) and len(says.asked) == len(x.said)       # nothing was made twice
        assert await reader.sounds.sentence(x.key, 9) == data                   # and it is in its place in the whole sound
        reader.close()

    run(go())


def test_the_place_is_kept_also_while_nobody_knows_the_time_yet(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(voice, "VOICE_BACKEND", "fake")
        monkeypatch.setattr(voice, "SETTINGS_FILE", tmp_path / "voice.json")
        reader = Reader(Pages(), lambda: tmp_path / "pages", Says())
        x = await reader.script("page/boat-house", {"p": "robin"})
        reader.keep(x, "robin", 9, 1.0)
        p, i, into = reader.place(x, "robin")
        assert (p["key"], i, into) == ("", 9, 1.0) and p["at"] > 5
        assert reader_module.possible()
        assert not any(w in (tmp_path / "pages").glob("places-*").__next__().read_text() for w in ("Choice", "Decisions"))      # hashes only

    run(go())
