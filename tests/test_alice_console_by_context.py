"""Words that are spelled one way and said two (backend/by_context.py): "I live here", "it's live".

The sentences are in fixtures/homographs.txt. eSpeak isn't here: a stand-in says every word as itself, and
the words in question in their usual way.
"""
from __future__ import annotations

import re
import sys
import time
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "apps" / "alice-console"))

from backend import by_context, say_as, voice  # noqa: E402
from backend.calls import answer  # noqa: E402

SENTENCES = [(*head.split(), s.strip())
             for line in (_ROOT / "tests/fixtures/homographs.txt").read_text().splitlines() if line and line[0] != "#"
             for head, rest in [line.split(": ", 1)] for s in rest.split(" | ")]
#: Known to be wrong; whoever gets one right takes it out.
WRONG = {
    "The old invalid rarely went out.", "Wood contracts in winter.", "Sales decrease in winter.",
    "Raccoons had scattered kitchen refuse across the driveway.", "Copper and silver conduct electricity very well.",
    "Transfer fifty dollars to savings.",
}


def espeak(text: str) -> str:
    usual = {w: next(iter(x.said.values())) for w, x in by_context.WORDS.items()}
    return re.sub(r"[\w'’-]+", lambda m: usual.get(m[0].lower(), m[0].lower()), text).replace(say_as.STAND_IN[0], "zˈuːb")


def reading(text: str, word: str) -> list[str]:
    return [which for _, w, which in by_context.readings(text) if w == word]


def test_the_sentences():
    wrong = {s for word, which, s in SENTENCES if reading(s, word) != [which]}
    assert len(SENTENCES) > 2000 and wrong == WRONG


def test_the_same_when_a_call_says_it_in_pieces():
    for word, which, s in SENTENCES:
        if s not in WRONG:
            assert [r for piece in answer.sentences(s) for r in reading(piece, word)] == [which], s


@pytest.mark.parametrize("text, readings", [
    ("Everything lives behind there.", ["verb"]),
    ("The band is live. They live here, where he lives; our lives.", ["adj", "verb", "verb", "noun"]),
    ("I read it yesterday, and I'll read it again tonight.", ["past", "now"]),
    ("It’s live, they’ve read it, I’d read it.", ["adj", "past", "now"]),
    ("A record for Addie's record isn't what we'll record.", ["noun", "noun", "verb"]),
    ("I read 15 of 23 records.", ["past", "noun"]),
    ("LIVE now!", ["adj"]),
    ("", []),
    ("A lively reader, alive and well-read, houseboats, live/read, the record's end", []),
])
def test_several_in_one_text(text, readings):
    assert [r for *_, r in by_context.readings(text)] == readings


@pytest.mark.parametrize("text, sounds", [
    ("The red one I read, I read again to read more.", "the ɹˈɛd one i ɹˈɛd, i ɹˈiːd again to ɹˈiːd more."),       # "red" sounds like one
    ("It's live, he lives.", "it's lˈaɪv, he lˈɪvz."),
    ("Dinner is at seven.", "dinner is at seven."),
])
def test_only_that_word_changes(text, sounds):
    assert by_context.phonemes(text, lambda t: espeak(t).replace(" red ", " ɹˈɛd ")) == sounds


@pytest.mark.parametrize("text, readings", [
    ("and you don't get to read it", ["now"]),                      # heard as "red" on 2026-12-30: "get" misled eSpeak
    ("You never got to read it last night.", ["now"]),
    ("ready to read", ["now"]),
    ("I'll read it", ["now"]),
    ("I read it yesterday", ["past"]),
    ("have you read it", ["past"]),
    ("It has to be read.", ["past"]),
    ("He forgot to read it, so I read it to him.", ["now", "past"]),
])
def test_read(text, readings):
    assert reading(text, "read") == readings


def test_what_is_right_already_stays_to_the_letter():
    """Also with a lighter stress, and with the r that leads over to the next word."""
    assert by_context.phonemes("I wound up here.", lambda t: "aɪ wˌaʊnd ˌʌp hˈɪɹ.") == "aɪ wˌaʊnd ˌʌp hˈɪɹ."
    assert by_context.phonemes("Let me transfer it.", lambda t: "tɹˈænsfɜːɹ ɪt.") == "tɹænsfˈɜːɹ ɪt."


def test_a_word_drawn_together_with_its_neighbour_stays():
    assert by_context.phonemes("I live here.", lambda t: "aɪlaɪv hˈɪɹ.") == "aɪlaɪv hˈɪɹ."


def test_the_list_has_the_last_word(tmp_path):
    (tmp_path / "say-as.json").write_text('{"live": "/lˈuv/"}')
    words = say_as.words(tmp_path / "say-as.json")
    assert words.phonemes("Mm, I live where she lives.", espeak)[0].endswith("i lˈuv where she lˈuvz.")
    assert say_as.words(tmp_path / "none.json").phonemes("Mm, I live there.", espeak)[0].endswith("i lˈɪv there.")


def test_kokoro_knows_every_sound():
    known = set("abcdefghijklmnopqrstuvwxyzæðŋɐɑɔəɚɛɜɡɪɹʃʊʌʒθᵻˈˌː")
    for word, x in by_context.WORDS.items():
        assert not set("".join(x.said.values())) - known, word


class Kokoro:
    """Keeps what it is given."""
    class tokenizer:  # noqa: N801
        phonemize = staticmethod(lambda text, lang: espeak(text))

    def __init__(self) -> None:
        self.got: list[tuple[str, bool]] = []

    def create(self, text, is_phonemes=False, **_):
        self.got.append((text, is_phonemes))
        return [0.0] * 240, 24000


def test_what_reaches_the_voice(tmp_path, monkeypatch):
    monkeypatch.setattr(voice, "SETTINGS_FILE", tmp_path / "voice.json")
    t = voice.KokoroTTS("af_heart")
    t._k = Kokoro()
    t.synth("Dinner is at seven.")
    t.synth("Everything lives behind there.")
    assert t._k.got == [("Dinner is at seven.", False), ("everything lˈɪvz behind there.", True)]


def test_it_takes_no_time():
    text = " ".join(s for *_, s in SENTENCES[:60])
    by_context.phonemes(text, espeak)
    began = time.perf_counter()
    by_context.readings(text)
    assert time.perf_counter() - began < .25             # it is one or two ms
