"""tools/wakeword: the Echo's decision, its limits on a model file, and the splits.  No TensorFlow, no downloads."""

from __future__ import annotations

import json
import re
import struct
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "wakeword"))
import audio
import device
import words


def as_the_echo_does(prob, cutoff, window, hold=33):
    """wake_mww.c:81-92, line by line."""
    thr, buf, nprob, h, out = int(np.float32(cutoff) * 255), [0] * 20, 0, hold, []
    for i, p in enumerate(prob):
        buf = [int(p)] + buf[:19]
        if nprob < window:
            nprob += 1
        if h:
            h -= 1
            continue
        if nprob < window or sum(buf[:window]) <= thr * window:
            continue
        out.append(i)
        nprob, h = 0, hold
    return out


@pytest.mark.parametrize("seed", range(12))
def test_detections_are_the_echos(seed):
    rng = np.random.default_rng(seed)
    p = np.clip(np.cumsum(rng.normal(0, 40, 900)) % 400, 0, 255).astype(np.uint8)
    for cutoff, window in ((0.5, 1), (0.8, 5), (0.97, 3), (0.6, 20)):
        assert device.detections(p, cutoff, window) == as_the_echo_does(
            p, cutoff, window
        )


def test_nothing_wakes_in_the_first_second_and_one_word_wakes_once():
    p = np.zeros(200, np.uint8)
    p[5:25] = 255
    assert device.detections(p, 0.5, 5) == []
    p[100:115] = 255
    assert device.detections(p, 0.9, 5) == [104]


def test_peak_is_the_threshold_that_just_misses():
    p = np.zeros(100, np.uint8)
    p[50:55] = [100, 200, 250, 250, 200]
    pk = device.peak(p, 5)
    assert pk == 200.0
    assert device.detections(p, 0.78, 5) and not device.detections(p, 0.79, 5)
    assert device.peak(p, 5, 60) == 0.0


def test_manifest_is_one_hassmic_takes():
    m = device.manifest("Hey Alice", "hey_alice.tflite", 0.834, 6)
    assert device.check_manifest(json.dumps(m)) == []
    m["micro"].update(
        probability_cutoff=0.4, sliding_window_size=30, feature_step_size=20
    )
    assert len(device.check_manifest(json.dumps(m))) == 3
    assert (
        device.good_id("hey_alice")
        and not device.good_id("Hey Alice")
        and not device.good_id("a" * 41)
    )


def test_a_file_that_is_no_model():
    assert device.check_model(b"\0" * 64) == (["not a TensorFlow Lite model"], {})


def flat_model(op: int) -> bytes:
    """A .tflite with one operator and nothing else, put together by hand."""
    b = bytearray(struct.pack("<I4s", 0, b"TFL3"))

    def table(
        fields,
    ):  # {field: (fmt, value) or ("ref", target)}; targets are written before, so offsets go through a list
        n = max(fields) + 1
        vt = len(b)
        b.extend(
            struct.pack("<HH", 4 + 2 * n, 4 + 4 * n)
            + struct.pack(
                f"<{n}H", *[4 + 4 * i if i in fields else 0 for i in range(n)]
            )
        )
        while len(b) % 4:
            b.append(0)
        t = len(b)
        b.extend(struct.pack("<i", t - vt) + b"\0" * (4 * n))
        for i, (kind, v) in fields.items():
            if kind == "ref":
                refs.append((t + 4 + 4 * i, v))
            else:
                struct.pack_into("<i", b, t + 4 + 4 * i, v)
        return t

    refs: list = []
    root = table({1: ("ref", "codes"), 2: ("ref", "subs")})
    struct.pack_into("<I", b, 0, root)
    at = {}

    def vec(name, items):
        at[name] = len(b)
        b.extend(struct.pack("<I", len(items)))
        for x in items:
            refs.append((len(b), x))
            b.extend(b"\0" * 4)

    vec("codes", ["code"])
    vec("subs", ["sub"])
    at["code"] = table({3: ("i", op)})
    at["sub"] = table({3: ("ref", "ops")})
    vec("ops", ["op"])
    at["op"] = table({0: ("i", 0)})
    for where, name in refs:
        struct.pack_into("<I", b, where, at[name] - where)
    return bytes(b)


def test_an_operator_hassmic_lacks_is_named():
    bad, facts = device.check_model(
        flat_model(0)
    )  # ADD, what a residual connection needs
    assert "operator 0 is not one hassmic knows" in bad
    assert facts["ops"] == {"operator 0": 1}


def shipped():
    return sorted((Path(device.__file__).parent / "models").glob("*.tflite"))


@pytest.mark.parametrize("f", shipped(), ids=lambda f: f.stem)
def test_shipped_models_fit_hassmic(f):
    bad, facts = device.check_model(f.read_bytes())
    assert bad == [] and facts["input"] == [1, 3, 40]
    assert device.good_id(f.stem)
    assert device.check_manifest(f.with_suffix(".json").read_text()) == []
    assert json.loads(f.with_suffix(".json").read_text())["model"] == f.name


def test_voices_and_sentences_are_kept_apart():
    assert (
        words.kokoro_split("bf_alice") == "test"
        and words.kokoro_split("af_heart") == "train"
    )
    assert not set(words.KOKORO["val"]) & set(words.KOKORO["test"])
    s = [words.piper_split("en_US-libritts-high", i, 904) for i in range(904)]
    assert s.count("test") == 91 and s.count("val") == 90
    for a in (words.COMMANDS, words.ABOUT, words.NATURAL, words.CARRIERS):
        assert not set(a["train"]) & set(a["test"])


@pytest.mark.parametrize("phrase", ["Alice", "Hey Alice"])
def test_no_negative_holds_the_phrase(phrase):
    for split in words.SPLITS:
        assert all(
            phrase.lower() in t.lower() for _, t in words.positives(phrase, split)
        )
        said = re.compile(rf"\b{phrase}\b", re.IGNORECASE)
        assert not [t for _, _, t in words.negatives(phrase, split) if said.search(t)]
    assert any(w == "Alice" for _, w, _ in words.negatives("Hey Alice", "test"))


def test_levels_and_noise_come_out_as_asked():
    rng = np.random.default_rng(0)
    x = np.zeros(32000, np.float32)
    x[8000:16000] = 3000 * np.sin(np.arange(8000) * 0.3)
    y = audio.mix(x, rng.standard_normal(32000), -42, 20, -90, rng, (8000, 16000))
    assert audio.dbfs(y[8000:16000]) == pytest.approx(-42, abs=0.3)
    assert audio.dbfs(y[20000:]) == pytest.approx(-62, abs=0.5)
    assert audio.bounds(x) == (8000, 16000)


def test_a_room_keeps_the_word_in_place():
    pytest.importorskip("scipy")
    x = np.zeros(4000, np.float32)
    x[1000] = 1
    h = np.zeros(800, np.float32)
    h[100], h[300] = 1.0, 0.4  # the direct sound comes 100 samples in
    y = audio.room(x, h)
    assert (
        len(y) == 4000
        and int(np.argmax(y)) == 1000
        and y[1200] == pytest.approx(0.4, abs=1e-3)
    )


def test_a_name_that_begins_and_one_in_the_middle():
    x = np.zeros(64000, np.float32)
    tone = 3000 * np.sin(np.arange(64000) * 0.3)
    x[1000:20000] = tone[1000:20000]  # a sentence, a pause of a quarter second, more
    x[24000:50000] = tone[24000:50000]
    assert audio.begins(x, 1000)
    assert audio.begins(x, 24000)
    assert not audio.begins(x, 12000)
    assert not audio.begins(x, 40000)


def test_words_that_hold_the_name_are_measured_but_not_trained_on():
    pytest.importorskip("scipy")
    import features

    assert set(words.REPORTED) & words.RHYMES
    assert features.rhyme({"kind": "sim_alone", "word": "malice", "text": "Malice."})
    assert features.rhyme(
        {"kind": "natural", "word": "", "text": "The palace is open."}
    )
    assert not features.rhyme(
        {"kind": "sim_alone", "word": "at least", "text": "At least."}
    )
    assert features.rhyme({"words": ["palace"], "text": "the palace"})
    assert not features.rhyme(
        {"words": ["alice", "palace"], "text": "alice in the palace"}
    )


def test_models_are_judged_by_misses_at_the_same_false_alarms(tmp_path):
    pytest.importorskip("scipy")
    import json

    import measure

    # three calls (one weak), one sentence without the name, and an hour of recording with one loud false alarm
    call, weak, no = np.full(80, 5), np.full(80, 5), np.full(80, 5)
    call[45:55], weak[45:55] = 250, 160
    p = np.concatenate([call, call, weak, no]).astype(np.uint8)
    np.savez(
        tmp_path / "scenes.npz", p=p, off=np.arange(5) * 80, a=[40] * 4, b=[50] * 4
    )
    m = [
        dict(
            true=i < 3,
            kind="alone" if i < 3 else "command",
            cond="near",
            group="piper",
            word="",
        )
        for i in range(4)
    ]
    (tmp_path / "scenes.json").write_text(json.dumps(m))
    hour = np.zeros(120000, np.uint8)
    hour[60000:60012] = 200
    np.savez(
        tmp_path / "stream-ami.npz",
        p=hour,
        n=[len(hour)],
        off=[0],
        source="ami-val.jsonl",
    )
    v = measure.Scores(tmp_path)
    assert v.rate(("ami",), 0.6, 5) == (1, pytest.approx(1.0))
    cut, _, missed = measure.choose(v, target=0.5)
    assert cut > 200 / 255 - 0.02 and missed == pytest.approx(1 / 3)
    assert measure.choose(v, target=1.0)[2] == 0
