"""How the voice says "mm", "shh" and "hitchhiker" (backend/say_as.py).

The model isn't here: a stand-in for eSpeak that writes every word as itself, and one for
Kokoro's session that makes a tone as long as the phonemes are. What it sounds like was measured
when the entries were made (docs/components/say_as.md).
"""
from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import wave
from pathlib import Path

import numpy as np
import pytest

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "apps" / "alice-console"))

from backend import say_as, voice  # noqa: E402
from backend.calls import answer  # noqa: E402

VOCAB = {c: i for i, c in enumerate(";:,.!?—…\"()“” ˈˌːabcdefghijklmnopqrstuvwxyzæðŋɐɑɔəɚɛɜɡɪɹʃʊʌʒʤʧθᵻᵊɾTAIOWY↓", 1)}


def espeak(text: str) -> str:
    return text.lower().replace(say_as.STAND_IN[0], "zˈuːb")


@pytest.fixture
def said(tmp_path):
    """What reaches Kokoro, without the marks."""
    lists = say_as.words(tmp_path / "say-as.json")
    return lambda text: lists.phonemes(text, espeak)[0].replace(say_as.MARK, "")


MM, HM, MM_HM = "mm", "hmm", "mhˈm"


@pytest.mark.parametrize("text, phonemes", [
    ("Mm, that smells good.", "mm, that smells good."),
    ("I heard an mm there.", f"i heard an {MM} there."),
    ("mmm… mmmm!", f"{MM}… {MM}!"),
    ("Two mms and one mm's end.", "two mmz and one mmz end."),
    ("Two mm’s.", "two mmz."),
    ("Mm-hm. Mhm. mm-hmm, mmhm, Mm hm, mhmm", ". ".join([MM_HM] * 2) + ". " + ", ".join([MM_HM] * 4)),
    ("three mm-hms", f"three {MM_HM}z"),
    ("mm-mm, no", f"{MM} {MM}, no"),
    ("Hm. Hmm, hmmm hmmmmm, two hms", f"{HM}. {HM}, {HM} {HM}, two hmmz"),
    ("Mmkay, m'kay", "əmkˈeɪ, əmkˈeɪ"),
    ("Hmph. hmpf", "humf. humf"),
    ("Uh-huh. Uhuh, uh-uh", "uh-huh. uh-huh, uh-uh"),
    ("uhh uhm ummmm um uh", "uh um um um uh"),
    ("ah ahh ohh ooh oohs ohs ugh hums", "ah ahh ohh ooh oohs ohs ugh hums"),       # right as they are
    ("Oooh, awww, ewww, arrrgh", "ooh, aw, ew, argh"),
    ("Shh, shhhh! ssh", "ˈʌʃ, ˈʌʃ! ˈʌʃ"),
    ("Pff. Pfft, pffft; psst psh", "pˈʌf. pˈʌft, pˈʌft; pˈɛs pˈʌʃ"),
    ("tsk brrr grrr zzz oww", "tisk bˈɜː ɡˈɜː ˈʌz ˈaʊ"),
    ("Sooo nice, nooo, yaaay, yayyy, woooo", "so nice, no, yay, yay, woo"),
    ("The hitchhiker's bag, two hitchhikers, hitchhiking", "the hitch-hiker's bag, two hitch-hikers, hitch-hiking"),
])
def test_what_the_words_stand_for(said, text, phonemes):
    assert said(text) == phonemes


@pytest.mark.parametrize("text, phonemes", [
    ("A handsome species, two species.", "a hˈænsəm spˈiʃiz, two spˈiʃiz."),
    ("The coup's end, three coups", "the kˈuz end, three kˈuz"),
    ("Feta and mozzarella on the necktie, neckties", "fˈɛɾə and mˌɑtsəɹˈɛlə on the necktie, neck-ties"),
    ("Stagehands and shipowners", "stage-hands and ship-owners"),
])
def test_words_espeak_gets_wrong(said, text, phonemes):
    assert said(text) == phonemes


@pytest.mark.parametrize("text, phonemes", [
    ("It is 5 mm wide.", "it is 5 millimeters wide."),
    ("5mm, 0.5 mm and 1 mm", "5 millimeters, 0.5 millimeters and 1 millimeter"),
    ("a 5-mm gap", "a 5-millimeter gap"),
    ("a few mm of rain", "a few millimeters of rain"),
    ("a mm thick", "a millimeter thick"),
    ("MM, 5 MM, HM and MMs", "mm, 5 mm, hm and mms"),                    # eSpeak spells them, as before
    ("hh:mm and mm/dd", "hh:mm and mm/dd"),
    ("3, mm, maybe", f"3, {MM}, maybe"),
    ("two mm-hms", f"two {MM_HM}z"),
    ("homemade jam in the hammer room", "homemade jam in the hammer room"),
    ("comma's, summer, ohm, shhh", "comma's, summer, ohm, ˈʌʃ"),
])
def test_units_abbreviations_and_ordinary_words(said, text, phonemes):
    text_ = said(text)
    assert text_ == phonemes


def test_capitals_get_no_mark(tmp_path):
    out, sounds = say_as.words(tmp_path / "x.json").phonemes("MM and HM, 5 MM", espeak)
    assert say_as.MARK not in out and not sounds


def test_when_espeak_swallows_the_stand_in(tmp_path):
    """Then the text around it is done piece by piece."""
    swallow = lambda t: espeak(t).replace("an zˈuːb", "ɐnzuːb")  # noqa: E731
    out, sounds = say_as.words(tmp_path / "x.json").phonemes("an mm, yes", swallow)
    assert out.replace(say_as.MARK, "") == f"an {MM}, yes" and len(sounds) == 1


def test_every_shipped_entry_can_be_said():
    entries = json.loads(say_as.SHIPPED.read_text())
    for word, how in entries.items():
        assert word == word.lower()
        if how.startswith("/"):
            assert how.endswith("/") and not set(how) - set(VOCAB) - set("/[]{}0123456789"), word
        plain, sounds = say_as.Words({word: how}).phonemes(word.replace("+", ""), espeak)
        assert plain.count(say_as.MARK) == len(sounds)


# ─── this machine's own ──────────────────────────────────────────────────

def test_an_entry_counts_from_the_next_sentence_and_goes_first(tmp_path):
    own = tmp_path / "say-as.json"
    say = lambda t: say_as.words(own).phonemes(t, espeak)[0]  # noqa: E731
    assert say("gnocchi, psst") == f"gnocchi, {say_as.MARK}pˈɛs"
    own.write_text('{"gnocchi": "nyokki", "psst": "pist"}')
    assert say("Gnocchi, psst") == "nyokki, pist"               # the word itself before the shipped "ps+t"
    own.write_text("{broken")
    os.utime(own, (1, 1))
    assert say("gnocchi mm") == f"gnocchi {say_as.MARK}mm"


def test_the_command(tmp_path):
    """The real script, with an ``ssh`` that runs its commands here, in an empty home."""
    ssh, conf = tmp_path / "bin/ssh", tmp_path / ".config/alice-console"
    ssh.parent.mkdir()
    ssh.write_text('#!/bin/sh\nshift\nexec "$@"\n')
    ssh.chmod(0o755)
    conf.mkdir(parents=True)
    (conf / "console.env").write_text("ALICE_CONSOLE_VOICE=fake\n")
    (ssh.parent / "python3").symlink_to(sys.executable)
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("ALICE_")}, "HOME": str(tmp_path), "SAY_AS_ROOT": str(_ROOT),
           "PATH": f"{ssh.parent}:{os.environ['PATH']}", "PYTHONPATH": os.pathsep.join(sys.path)}
    run = lambda *a: subprocess.run([_ROOT / "apps/alice-console/scripts/say-as.sh", *a], cwd=tmp_path, env=env,  # noqa: E731
                                    capture_output=True, text=True)
    r = run("aimax1", "Gnocchi", "nyokki")
    assert r.returncode == 0, r.stderr
    run("aimax1", "mm", "/{ˈʌ}[m12m]/")
    assert json.loads((conf / "say-as.json").read_text()) == {"gnocchi": "nyokki", "mm": "/{ˈʌ}[m12m]/"}
    assert (conf / "say-as.json").stat().st_mode & 0o777 == 0o600
    assert "gnocchi: nyokki" in run("aimax1").stderr
    assert run("aimax1", "-", "gnocchi").returncode == 0 and run("aimax1", "-", "gnocchi").returncode == 1
    assert list(json.loads((conf / "say-as.json").read_text())) == ["mm"]
    assert run("aimax1", "word", "//").returncode == 1 and run("nowhere").returncode == 2


# ─── the sound ───────────────────────────────────────────────────────────

FRAME, NATURAL = 600, 3


class Model:
    """Every phoneme is a tone over 900 Hz, NATURAL frames long at speed 1."""

    def __init__(self, natural=NATURAL):
        self.runs, self.natural = [], natural

    def get_outputs(self):
        return [type("O", (), {"name": "audio"}), type("O", (), {"name": "sum"})]

    def run(self, names, inputs, options=None):
        self.runs.append(inputs)
        n = inputs["tokens"].shape[1]
        long = np.full(n, float(self.natural))
        frames = np.maximum(1, np.round(long / np.broadcast_to(inputs["speed"], n)))
        t = np.arange(int(frames.sum()) * FRAME) / 24000
        out = (.3 * np.sin(2 * np.pi * 220 * t) + .3 * np.sin(2 * np.pi * 1000 * t)).astype("float32")
        return [out, long[None]][:len(names)]


class Kokoro:
    def __init__(self, model):
        self.sess = say_as.Session(model)
        self.sess.vocab = VOCAB
        self.tokenizer = type("T", (), {"phonemize": staticmethod(lambda t, lang: espeak(t)), "vocab": VOCAB})
        self.got = []

    def create(self, text, voice, speed, lang, is_phonemes=False):
        self.got.append(text)
        text = text if is_phonemes else espeak(text)
        out = []
        for part in re.findall(r".{1,60}(?:\s|$)", text):          # in batches, as the real one does
            tokens = [VOCAB[c] for c in part if c in VOCAB]
            out.append(self.sess.run(None, {"tokens": np.array([[0, *tokens, 0]]), "speed": np.array([speed], "float32")})[0])
        return np.concatenate(out), 24000


@pytest.fixture
def tts(tmp_path, monkeypatch):
    monkeypatch.setattr(voice, "SETTINGS_FILE", tmp_path / "voice.json")
    t = voice.KokoroTTS("af_heart")
    t._k = Kokoro(Model())
    t._own = t._k.sess
    return t


def sound(tts, text):
    with wave.open(io.BytesIO(tts.synth(text))) as w:
        return np.frombuffer(w.readframes(w.getnframes()), "<i2") / 32768


def high(x):
    """How much of it is over 700 Hz, every 25 ms."""
    out = []
    for i in range(0, len(x) - FRAME, FRAME):
        s = np.abs(np.fft.rfft(x[i:i + FRAME] * np.hanning(FRAME))) ** 2
        out.append(s[np.fft.rfftfreq(FRAME, 1 / 24000) > 700].sum() / s.sum())
    return np.array(out)


def test_a_hum_is_held_with_the_lips_closed_and_nothing_else_is_touched(tts):
    x = sound(tts, "Mm, that smells good.")
    assert len(tts._k.sess._s.runs) == 1                           # made in one go
    h = high(x)
    assert (h[4:19] < .02).all() and (h[24:] > .3).all()          # 3 frames of the start, 14 + 3 of it
    speed = tts._k.sess._s.runs[0]["speed"]
    assert speed[1] == pytest.approx(3 / 14) and set(np.delete(speed, 1)) == {1.0}


def test_in_the_middle_only_the_hum(tts):
    h = high(sound(tts, "she said mm and nodded."))
    shut = np.flatnonzero(h < .1)
    assert 13 <= len(shut) <= 18 and np.ptp(shut) == len(shut) - 1 and h[0] > .3 and h[-1] > .3


def test_another_try_if_the_length_is_far_off(tts):
    tts._k.sess._s.natural = 12
    sound(tts, "Mm, yes.")
    a, b = tts._k.sess._s.runs
    assert b["speed"][1] == pytest.approx(12 / 14)


def test_each_word_gets_its_own_and_across_batches(tts):
    sound(tts, "Mm, " + "this is a long sentence about nothing " * 3 + "and mmm, and mm.")
    held = [round(3 / s) for r in tts._k.sess._s.runs for s in np.ravel(r["speed"]) if s < 1]
    assert held == [14, 18, 14] and not tts._k.sess.sounds


def test_only_a_hum(tts):
    """It is said as the beginning of a sentence, of which nothing is heard."""
    x = sound(tts, "Mm.")
    assert tts._k.got == [f"{say_as.MARK}mm{say_as.AFTER}"]
    assert len(x) < 26 * FRAME and (high(x)[4:19] < .02).all() and abs(x[-20:]).max() < .02
    assert len(sound(tts, "Mm, yes.")) > 26 * FRAME                 # and the next text is whole


def test_the_vowel_that_helps_is_left_out(tts):
    x = sound(tts, "Shh, a")                                         # 8 phonemes with the ends: 7 times 3 frames, and
    assert len(tts._k.sess._s.runs) == 1                             # 10 for the ʃ; the vowel had 6, its glides 40 ms
    assert abs(len(x) - (7 * 3 + 10 - 6) * FRAME + 960) <= 240


def test_a_text_without_such_words_is_as_it_was(tts):
    sound(tts, "Dinner is at seven.")
    [r] = tts._k.sess._s.runs                                       # as a text, for Kokoro to do as always
    assert tts._k.got == ["Dinner is at seven."] and r["speed"].shape == (1,)


def test_misaki_instead_of_espeak(tts):
    """Then every text goes through it, and the list still holds."""
    tts._misaki = lambda t: t.lower().replace("read", "ɹˈɛd").replace(say_as.STAND_IN[0], "zˈub")
    sound(tts, "I read it.")
    sound(tts, "Mm, yes.")
    assert tts._k.got == ["i ɹˈɛd it.", f"{say_as.MARK}mm, yes."]


def test_a_model_file_it_doesnt_know(tts):
    tts._own = None
    sound(tts, "Mm, yes.")
    assert tts._k.got == ["mm, yes."]
    assert say_as.with_lengths(b"something else") is None


def test_the_models_file_is_changed_in_two_bytes_and_added_to():
    speed = b"\x0a\x05speed\x12\x0a\x0a\x08\x08\x01\x12\x04\x0a\x02\x08\x01"
    a = b"head" + say_as._SUM + speed + b"rest"
    b = say_as.with_lengths(a)
    assert [i for i in range(len(a)) if a[i] != b[i]] == [a.index(b"rest") - 2, a.index(b"rest") - 1]
    assert b[len(a):].startswith(b"\x3a") and b.endswith(say_as._SUM)


# ─── only the sound ──────────────────────────────────────────────────────

def test_what_was_heard_is_what_was_written():
    """Nothing before the voice knows of it, so "cut off after …" counts the written words."""
    text = "Mm, 5 mm is what the hitchhiker said."
    assert answer.sentences(text) == [text] and voice.speech_text(text) == text
    sp = answer.Speech(text, length=80, done=40, made=True)
    assert sp.heard() == "Mm, 5 mm is"


def test_a_text_in_pieces():
    """It is cut at sentences and clauses, never inside one of these."""
    for text in ("Mm-hm, that is 5 mm. Mm. Yes, mm-hm.", "Well, mm, I had wondered about the hitchhiker's bag, and so on."):
        assert " ".join(answer.sentences(text)) == text
        assert not any(re.search(r"(?:\d|mm-)$", s) for s in answer.sentences(text))


