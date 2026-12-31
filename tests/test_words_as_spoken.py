"""When each word on the screen is said (apps/alice-console/backend/word_times.py), and how a client hears of it.

No voice model: the stand-ins of the say-as tests, whose phonemes are all three frames long, and a real socket
with the stand-ins of the call tests. In the browser: scripts/verify_words_as_spoken.py.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("fastapi")
pytest.importorskip("websockets")
pytest.importorskip("uvicorn")

from tests.test_alice_console_say_as import FRAME, tts  # noqa: E402,F401
from tests.test_alice_console_voice import client, engines  # noqa: E402,F401
from tests.test_console_conversation import Desk, enrolled, hears, house, mic, no_fillers, run, until, voice as _voice  # noqa: E402,F401

from backend import say_as, word_times as w  # noqa: E402
from backend.calls import answer  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


# ── from the voice ──

def begins(tts, text):  # noqa: F811
    _, said = w.make(tts, text)
    assert said.by == w.VOICE
    return said


def test_the_voice_says_when(tts):  # noqa: F811
    said = begins(tts, "Dinner is at seven.")
    assert [x for x, _ in said.words] == ["Dinner", "is", "at", "seven."]
    # One token of silence, then a letter each, 3 frames of 25 ms; heard a little sooner than the model's edge.
    want = [(1 + n) * 3 * FRAME - say_as.EARLY for n in (0, 7, 10, 13)]
    head = max(0.0, want[0] / 24000 - said.words[0][1])            # the silence taken away in front
    assert [t for _, t in said.words] == pytest.approx([max(0, x / 24000 - head) for x in want], abs=.03)


def test_a_hum_that_is_made_longer_moves_what_follows(tts):  # noqa: F811
    plain, hum = begins(tts, "aa, that smells good."), begins(tts, "Mm, that smells good.")
    assert len(hum.words) == 4
    assert hum.words[1][1] - plain.words[1][1] == pytest.approx(11 * FRAME / 24000, abs=.03)    # one of its two is 14 frames, not 3
    assert hum.words[-1][1] < hum.seconds


def test_a_long_text_in_batches(tts):  # noqa: F811
    text = "this is a long sentence about nothing " * 4 + "and that was it."
    said = begins(tts, text)
    at = [t for _, t in said.words]
    assert [x for x, _ in said.words] == text.split() and at == sorted(at) and at[-1] < said.seconds


def test_nothing_is_written_down_for_somebody_else(tts):  # noqa: F811
    begins(tts, "Dinner is at seven.")
    tts.synth("Lunch is at one.")
    assert tts._own.here.runs is None


def test_a_model_that_doesnt_tell(tts):  # noqa: F811
    tts._own = None
    _, said = w.make(tts, "Dinner is at seven.")
    assert said.by == w.LENGTH and len(said.words) == 4


@pytest.mark.parametrize("text, phonemes, first", [
    ("one of the best, in 2026.", "wˈʌn ʌvðə bˈɛst, ɪn tˈuː θˈaʊzənd twˈɛnti sˈɪks.",
     {"one": "w", "of": "ʌvðə", "best,": "b", "in": "ɪn", "2026.": "tˈuː"}),
    ("at 10:30 on Monday.", "æt tˈɛn θˈɜːɾi ˌɔn mˈʌndeɪ.", {"10:30": "tˈɛn", "on": "ˌɔn", "Monday.": "mˈʌ"}),
])
def test_words_and_phonemes_that_dont_match_one_to_one(text, phonemes, first):
    edges = np.arange(len(phonemes) + 1) * .1
    got = dict(w.fit(text, w._groups(phonemes, edges)))
    assert list(got) == text.split()
    for word, sound in first.items():
        assert got[word] == pytest.approx(phonemes.index(sound) * .1, abs=.01), word


# ── only by length ──

def test_by_length_with_the_pauses():
    said = w.spread("One two. Three four.", 3.0)
    at = dict(said.words)
    assert at["One"] == w.LEAD_S and said.by == w.LENGTH
    assert at["Three"] - at["two."] > 2 * (at["two."] - at["One"])       # there is a pause between


# ── what is written, not what is said ──

@pytest.mark.parametrize("written, said, at", [
    ("It costs $5 today.", "It costs five dollars today.", [0, 1000, 2000, 4000]),
    ("See [the page](https://x.org) now.", "See the page now.", [0, 1000, 2000, 3000]),
    ("**Bold** — and plain.", "Bold and plain.", [0, 0, 1000, 2000]),
    ("🙂 Fine then.", "Fine then.", [0, 0, 1000]),
    ("…", "", [0]),
])
def test_the_written_form_is_shown(written, said, at):
    spoken = [(x, float(i)) for i, x in enumerate(said.split())]
    assert w.onto(written, w.Said(spoken, len(spoken) + .5, w.VOICE)) == at


def test_up_to_where_a_reworded_sentence_goes():
    text = "It costs $5 today.\n\n| a | b |\n\nShall I order it?"
    at = w.reach(text, 0, "It costs five dollars today.")
    assert text[:at] == "It costs $5 today."
    assert w.reach(text, at, "Something quite different.") == at


# ── over HTTP: the page and the app of today ──

def test_speak_says_when(client, engines):  # noqa: F811
    r = client.post("/api/voice/speak", json={"text": "It costs five dollars.", "shown": "It costs **$5**."})
    at = [int(x) for x in r.headers["x-voice-words"].split(",")]
    assert len(at) == 3 and at == sorted(at) and r.headers["x-voice-words-by"] == "length"
    r = client.post("/api/voice/speak", json={"text": "Good evening."})
    assert r.headers["x-voice-words"].count(",") == 1


# ── over the socket: the engine ──

def test_pieces_are_the_text():
    text, at, out = "One two.\n\nIt costs $5. [Here](https://x.org) it is.\n\n```\ncode\n```", 0, []
    said = answer.sentences("One two. It costs five dollars. Here it is.")
    for s in said:
        shown, at = answer.as_written(text, at, s, last=s is said[-1])
        out.append(shown)
    assert "".join(out) == text and out[0].endswith("\n\nIt costs $5.")


SAYS = "The door is locked. Every window is closed, too. Shall I look again?"


def test_the_words_come_with_their_sound(house):  # noqa: F811
    async def go():
        house.reply = SAYS
        async with Desk(house) as d:
            c = await d.client()
            c.say(mic(1.6))
            await until(lambda: c.states[-1] == "listening" and c.words)
            assert "".join(m["text"] for _, m in c.words) == SAYS
            assert len({m["id"] for _, m in c.words}) == 1                      # one answer
            assert [m["n"] for _, m in c.words] == sorted({m["n"] for _, m in c.words})
            before = -1
            for got, m in c.words:                                             # each stands before the sound it belongs to
                assert got > before and len(m["at"]) == len(m["text"].split()) and m["at"] == sorted(m["at"])
                before = got
            ends = [got for got, _ in c.words[1:]] + [c.got]
            for (got, m), end in zip(c.words, ends):
                assert m["at"][-1] < (end - got) / 24                           # …and its last word is within it

    run(go())


def test_spoken_over_the_rest_isnt_told(house, hears, no_fillers):  # noqa: F811
    async def go():
        house.reply = "This is a very long answer about a lot of things. " * 6
        async with Desk(house) as d:
            c = await d.client()
            c.say(mic(1.6))
            await until(lambda: c.loud)
            await c.tell(type="stop")
            await until(lambda: "stop" in c.first)
            n = len(c.words)
            import asyncio
            await asyncio.sleep(1.5)
            assert len(c.words) == n < 6

    run(go())


def test_after_a_dropped_line_the_rest_is_told_again(house, no_fillers):  # noqa: F811
    async def go():
        house.reply = "This is one long sentence that goes on and on about the garden and the weather and the lake. Yes."
        async with Desk(house) as d:
            c = await d.client()
            c.say(mic(1.6))
            await until(lambda: c.loud)
            first = c.words[0][1]
            await c.drop()
            c2 = await d.client(resume=c.id)
            await until(lambda: c2.words)
            got, again = c2.words[0]
            assert again["n"] == first["n"] and again["text"] == first["text"] and got == 0
            assert again["at"][0] == 0 and again["at"][-1] < first["at"][-1]    # counted from the sound that comes now

    run(go())


# ── in a browser, with sound that is really played ──

RUNS = ["offset", "whole", "stop", "fails", "stuck", "calm", "typed", "in-app", "offset-iphone"]


def test_no_browser_run_is_left_out():
    script = (ROOT / "apps/alice-console/scripts/verify_words_as_spoken.py").read_text()
    assert all(f'"{x}"' in script.split("CASES = ")[1].split("\n")[0] for x in RUNS)


@pytest.mark.parametrize("runs", [RUNS[i::3] for i in range(3)], ids=" ".join)
def test_words_as_spoken_in_browser(tmp_path, runs):
    pytest.importorskip("playwright.async_api")
    r = subprocess.run([sys.executable, str(ROOT / "apps/alice-console/scripts/verify_words_as_spoken.py"),
                        "--out", str(tmp_path), "--cases", ",".join(runs)], capture_output=True, text=True, timeout=400)
    out = r.stdout + r.stderr
    if "Executable doesn't exist" in out or "playwright install" in out:
        pytest.skip("chromium not installed for playwright")
    assert r.returncode == 0, out[-4000:]


LINE = ["offset", "first", "over", "after-all", "tap", "fails", "stuck", "unsaid", "dropped", "calm", "greeting", "draft", "undo", "order"]
LINE_RUNS = [c + x for x in ("", "-phone") for c in LINE]


def test_no_browser_run_on_the_line_is_left_out():
    script = (ROOT / "apps/alice-console/scripts/verify_words_on_line.py").read_text()
    assert json.loads(script.split("CASES = ")[1].split("\n")[0]) == LINE


@pytest.mark.parametrize("runs", [LINE_RUNS[i::4] for i in range(4)], ids=" ".join)
def test_words_on_the_line_in_browser(tmp_path, runs):
    """The same for a page that is a line into the conversation on the server."""
    pytest.importorskip("playwright.async_api")
    r = subprocess.run([sys.executable, str(ROOT / "apps/alice-console/scripts/verify_words_on_line.py"),
                        "--out", str(tmp_path), "--cases", ",".join(runs)], capture_output=True, text=True, timeout=400)
    out = r.stdout + r.stderr
    if "Executable doesn't exist" in out or "playwright install" in out:
        pytest.skip("chromium not installed for playwright")
    assert r.returncode == 0, out[-4000:]
