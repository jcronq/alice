"""Per-word speaker tags: diarization → "Jason: … / Katie: …" lines.

Fake engines: FakeDiarizer treats each steady tone as a person (two summed
tones = overlap), FakeSTT spreads its phrase evenly over the clip, the fake
embedder fingerprints the spectrum. Everything in tmp_path.
"""
from __future__ import annotations

import importlib
import io
import json
import sys
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

np = pytest.importorskip("numpy")
_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

try:
    main = importlib.import_module("backend.main")
    voice = importlib.import_module("backend.voice")
    speaker = importlib.import_module("backend.speaker")
    diarize = importlib.import_module("backend.diarize")
    clips = importlib.import_module("backend.clips")
    vad = importlib.import_module("backend.vad")
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)

from test_alice_console_speaker import tone  # noqa: E402

R = 16000


def sig(hz, secs):
    i = np.arange(int(R * secs))
    return (0.3 * np.sin(2 * np.pi * hz * i / R) * (1 + 0.3 * np.sin(2 * np.pi * 3 * i / R)) / 1.3).astype("float32")


def wav(x):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(R)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())
    return buf.getvalue()


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(voice, "VOICE_BACKEND", "fake")
    monkeypatch.setattr(voice, "_ENGINES", {"stt": voice.FakeSTT(), "tts": voice.FakeTTS()})
    monkeypatch.setenv("ALICE_CONSOLE_VOICE_CLIPS_DIR", str(tmp_path / "clips"))
    monkeypatch.setattr(clips, "CLIPS_DIR", tmp_path / "clips")
    monkeypatch.setattr(speaker, "SPEAKERS_FILE", tmp_path / "cfg" / "speakers.json")
    monkeypatch.setattr(speaker, "SCORES_LOG", tmp_path / "cfg" / "speaker-scores.jsonl")
    monkeypatch.setattr(speaker, "_EMB", {})
    monkeypatch.setattr(speaker, "_tokens", {})
    monkeypatch.setattr(vad, "_VAD", {})
    monkeypatch.setattr(diarize, "_D", {})
    monkeypatch.setenv("ALICE_CONSOLE_VOICE_FAKE_TEXT", "turn off the lights and the fan too please")
    return tmp_path


@pytest.fixture
def client(env):
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    try:
        with TestClient(main.app) as c:
            yield c
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)


def enroll(client, name, hz):
    files = [("clips", (f"c{i}.wav", tone(hz * (1 + 0.004 * i)), "audio/wav")) for i in range(5)]
    assert client.put(f"/api/voice/speakers/{name}", files=files).status_code == 200


def say(client, x, mode="conv"):
    return client.post("/api/voice/transcribe", files={"audio": ("v.wav", wav(x), "audio/wav")},
                       data={"meta": json.dumps({"mode": mode})}).json()


# ─── pure helpers ────────────────────────────────────────────────────────

def test_clamp_and_overlaps():
    segs = diarize.clamp([(-0.1, 2.0, 0), (1.5, 4.9, 1), (5.0, 5.4, 1)], 4.5)
    assert segs == [(0.0, 2.0, 0), (1.5, 4.5, 1)]            # ends past the clip clamped / dropped
    assert diarize.overlaps(segs) == [(1.5, 2.0)]
    assert diarize.overlaps([(0, 2, 0), (1, 3, 0)]) == []      # same speaker: not an overlap


def test_group_words_takes_off_the_pad():
    ws = voice.group_words([" Turn", " off", " the", " ligh", "ts."], [0.5, 0.9, 1.1, 1.3, 1.5],
                           [0.9, 1.1, 1.3, 1.5, 1.8], offset=0.5)
    assert ws == [("Turn", 0.0, 0.4), ("off", 0.4, 0.6), ("the", 0.6, 0.8), ("lights.", 0.8, 1.3)]
    # onnx-asr 0.12 (aimax1): no end timestamps → a token ends where the next
    # starts; the last timed token gets LAST_TOKEN_S (#1036: ~a syllable, not
    # one 80 ms frame — streaming end-of-turn runs from the last word's end).
    ws = voice.group_words([" Turn", " off", " ligh", "ts."], [0.5, 0.9, 1.1, 1.3], None, offset=0.5)
    assert ws == [("Turn", 0.0, 0.4), ("off", 0.4, 0.6), ("lights.", 0.6, round(0.8 + voice.LAST_TOKEN_S, 3))]


def test_assign_tags_overlap_and_merges_same_person():
    info = {"segments": [(0.0, 2.0, 0), (1.6, 4.0, 1)],
            "labels": {0: {"speaker": "jason", "display": "Jason"}, 1: {"speaker": "katie", "display": "Katie"}}}
    words = [("a", 0.1, 0.5), ("b", 0.6, 1.4), ("c", 1.65, 1.95), ("d", 2.2, 3.0), ("e", 3.0, 3.9)]
    turns = diarize.assign(words, info)
    assert [(t["speaker"], t["text"]) for t in turns] == [("jason", "a b"), ("overlapping", "c"), ("katie", "d e")]
    assert diarize.render(turns) == "Jason: a b\n(overlapping): c\nKatie: d e"
    # "probably Jason" next to "Jason" is one person: no split, no overlap.
    info["labels"][1] = {"speaker": "probably:jason", "display": "Jason"}
    assert diarize.assign(words, info) is None


def test_two_strangers_stay_apart_and_numbered():
    info = {"segments": [(0.0, 1.0, 0), (1.2, 2.0, 1)],
            "labels": {0: {"speaker": "unknown"}, 1: {"speaker": "short"}}}
    turns = diarize.assign([("hi", 0.1, 0.5), ("yo", 1.3, 1.6)], info)
    assert [t["display"] for t in turns] == ["Unrecognized voice 1", "Unrecognized voice 2"]
    assert {t["speaker"] for t in turns} == {"unknown"}


def test_wanted_gate():
    assert not diarize.wanted(None, 9)
    assert not diarize.wanted({"speaker": "jason", "id_on": False}, 9)
    assert diarize.wanted({"speaker": "jason", "id_on": True}, 2.4)
    assert not diarize.wanted({"speaker": "jason", "id_on": True}, 1.8)
    assert diarize.wanted({"speaker": "probably:jason", "id_on": True}, 1.8)


# ─── end to end through /transcribe and /api/chat ────────────────────────

def test_two_people_split_into_lines(client, env):
    enroll(client, "jason", 220)
    enroll(client, "katie", 1430)
    x = np.concatenate([sig(220, 2.0), np.zeros(int(0.6 * R), "float32"), sig(1430, 2.0)])
    j = say(client, x)
    sp = j["speaker"]
    assert sp["speaker"] == "multiple" and sp["all_known"] is True and sp["display"] == "Jason + Katie"
    assert [t["speaker"] for t in sp["turns"]] == ["jason", "katie"]
    assert j["text"].startswith("Jason: turn off") and "\nKatie: " in j["text"]
    assert "diar_ms" in sp
    rec = json.loads(next((env / "clips").glob(f"*/{j['clip_id']}.json")).read_text())
    assert rec["text"] == "turn off the lights and the fan too please" and rec["lines"] == j["text"]
    assert rec["diar"]["segments"]
    # The lines (server-written) keep "multiple"; Speaking is told what they mean.
    assert speaker.chat_voice(True, j["voice_token"], j["text"])[0] == "multiple"
    note = main.speaker_note("multiple")
    assert "split into lines" in note and "(overlapping)" in note


def test_edited_lines_lose_their_labels(client):
    enroll(client, "jason", 220)
    enroll(client, "katie", 1430)
    j = say(client, np.concatenate([sig(220, 2.0), np.zeros(int(0.6 * R), "float32"), sig(1430, 2.0)]))
    forged = j["text"].replace("Katie:", "Jason:")
    assert speaker.chat_voice(True, j["voice_token"], forged)[0] == "unknown"


def test_overlap_is_marked_not_guessed(client):
    enroll(client, "jason", 220)
    enroll(client, "katie", 1430)
    x = np.concatenate([sig(220, 2.0), sig(220, 1.5) + sig(1430, 1.5), sig(1430, 2.0)])
    sp = say(client, x)["speaker"]
    assert sp["speaker"] == "multiple"
    kinds = [t["speaker"] for t in sp["turns"]]
    assert kinds[0] == "jason" and kinds[-1] == "katie" and "overlapping" in kinds


def test_stranger_in_the_mix_is_held(client):
    enroll(client, "jason", 220)
    x = np.concatenate([sig(220, 2.0), np.zeros(int(0.6 * R), "float32"), sig(1430, 2.0)])
    sp = say(client, x)["speaker"]
    assert sp["speaker"] == "multiple" and sp["all_known"] is False
    assert [t["display"] for t in sp["turns"]] == ["Jason", "Unrecognized voice"]


def test_one_voice_is_not_split(client):
    enroll(client, "jason", 220)
    j = say(client, sig(220, 4.0))
    assert j["speaker"]["speaker"] == "jason" and "turns" not in j["speaker"]
    assert j["text"] == "turn off the lights and the fan too please"


def test_short_clear_clip_skips_diarization(client):
    enroll(client, "jason", 220)
    j = say(client, sig(220, 1.5))
    assert j["speaker"]["speaker"] == "jason" and "diar_ms" not in j["speaker"]


def test_mixed_clip_teaches_no_voiceprint(client):
    enroll(client, "jason", 220)
    enroll(client, "katie", 1430)
    before = json.dumps(speaker.load_store())
    say(client, np.concatenate([sig(220, 3.0), sig(1430, 3.0)]))
    assert json.dumps(speaker.load_store()) == before


def test_reserved_names_cannot_enroll(client):
    files = [("clips", (f"c{i}.wav", tone(300), "audio/wav")) for i in range(5)]
    for n in ("unknown", "multiple", "short", "overlapping"):
        assert client.put(f"/api/voice/speakers/{n}", files=files).status_code == 400


def test_status_site_note_for_multiple():
    ss = importlib.import_module("status_site.server")
    assert ss.chat_speaker("multiple") == "multiple"
    assert "split into lines" in ss.chat_speaker_note("multiple")
    assert ss.chat_speaker_note("multiple") == main.speaker_note("multiple")


# ─── overlapped words → GPU separation (aimax1 only) ─────────────────────

gpu_voice = importlib.import_module("backend.gpu_voice")


def _stem(hz, secs, rate=8000):
    i = np.arange(int(rate * secs))
    y = (0.3 * np.sin(2 * np.pi * hz * i / rate)).astype("float32")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes((y * 32767).astype("<i2").tobytes())
    return buf.getvalue()



def _overlap_clip():
    return np.concatenate([sig(220, 2.0), sig(220, 1.5) + sig(1430, 1.5), sig(1430, 2.0)])


def test_overlap_separated_into_one_line_per_voice(client, monkeypatch):
    enroll(client, "jason", 220)
    enroll(client, "katie", 1430)
    calls = []

    def sep(audio, filename="clip.wav", **kw):
        calls.append(len(audio))
        return [_stem(220, 1.4), _stem(1430, 1.4)]

    monkeypatch.setattr(gpu_voice, "configured", lambda: True)
    monkeypatch.setattr(gpu_voice, "separate", sep)
    j = say(client, _overlap_clip())
    sp = j["speaker"]
    assert calls and sp["sep"]["ok"] is True
    shown = [t["display"] for t in sp["turns"]]
    assert "Jason (overlapping)" in shown and "Katie (overlapping)" in shown
    assert "(overlapping)" not in shown            # the bare tag is gone
    assert sp["all_known"] is True
    assert "\nJason (overlapping): " in j["text"]
    assert speaker.chat_voice(True, j["voice_token"], j["text"])[0] == "multiple"


@pytest.mark.parametrize("why", ["busy", "slow"])
def test_separation_falls_back_to_overlapping(client, monkeypatch, why):
    enroll(client, "jason", 220)
    enroll(client, "katie", 1430)
    import time as _t

    def sep(audio, filename="clip.wav", **kw):
        if why == "busy":
            raise gpu_voice.GpuVoiceUnavailable("busy", busy=True)
        _t.sleep(0.5)
        return [_stem(220, 1.4), _stem(1430, 1.4)]

    monkeypatch.setattr(gpu_voice, "configured", lambda: True)
    monkeypatch.setattr(gpu_voice, "separate", sep)
    monkeypatch.setattr(diarize, "SEPARATE_BUDGET_S", 0.1)
    t0 = _t.perf_counter()
    sp = say(client, _overlap_clip())["speaker"]
    assert _t.perf_counter() - t0 < 5
    assert sp["sep"]["ok"] is False and sp["sep"]["why"] == ("GpuVoiceUnavailable" if why == "busy" else "budget")
    assert "overlapping" in [t["speaker"] for t in sp["turns"]]


def test_no_gpu_configured_never_calls_it(client, monkeypatch):
    enroll(client, "jason", 220)
    enroll(client, "katie", 1430)
    monkeypatch.setattr(gpu_voice, "configured", lambda: False)
    monkeypatch.setattr(gpu_voice, "separate", lambda *a, **k: pytest.fail("called"))
    sp = say(client, _overlap_clip())["speaker"]
    assert "sep" not in sp and "overlapping" in [t["speaker"] for t in sp["turns"]]


def test_relabelling_a_mixed_clip_teaches_no_voiceprint(client):
    enroll(client, "jason", 220)
    enroll(client, "katie", 1430)
    j = say(client, np.concatenate([sig(220, 2.0), np.zeros(int(0.6 * R), "float32"), sig(1430, 2.0)]))
    assert j["speaker"]["speaker"] == "multiple"
    before = json.dumps(speaker.load_store())
    r = client.post(f"/api/voice/clips/{j['clip_id']}/speaker", json={"display": "Jason"}).json()
    assert r["ok"] is True and r["merged"] is False
    assert json.dumps(speaker.load_store()) == before


# ─── fireside mode: affect per line, private (no clip kept) ─────────────

def test_fireside_clip_gets_affect_per_line_and_is_not_kept(client, env, monkeypatch):
    gpu = importlib.import_module("backend.gpu_voice")
    calls = []

    def fake_emotion(wav_b, segs, timeout=None, **kw):        # fake SER backend
        calls.append(segs)
        return [{"a": 0.6, "v": 0.4, "d": 0.5} for _ in segs]

    monkeypatch.setattr(gpu, "configured", lambda: True)
    monkeypatch.setattr(gpu, "emotion", fake_emotion)
    enroll(client, "jason", 220)
    enroll(client, "katie", 1430)
    x = np.concatenate([sig(220, 2.0), np.zeros(int(0.6 * R), "float32"), sig(1430, 2.0)])
    j = say(client, x, mode="fireside")
    lines = j["text"].split("\n")
    assert len(lines) == 2 and len(j["affect"]) == 2
    a, b = j["affect"]
    assert 200 < a["f0"] < 240     # the 220 Hz voice (1430 Hz is outside 70-400 Hz pitch range)
    assert a["rms_db"] < 0 and a["a"] == 0.6 and "gap" in b
    assert len(calls) == 1 and len(calls[0]) == 2
    assert "clip_id" not in j and not list((env / "clips").glob("*/*.json"))   # private
    # Other modes keep their clip and get no affect.
    j2 = say(client, x, mode="transcript")
    assert "affect" not in j2 and j2.get("clip_id")


@pytest.mark.parametrize("mode", ["fireside", "call", "unheardof"])
def test_private_clips_leave_nothing_behind(client, env, mode):
    """No clip, no text and no voice cluster, also for a mode this version
    doesn't know (a page still open from another version)."""
    x = np.concatenate([sig(220, 2.0), np.zeros(int(0.6 * R), "float32"), sig(1430, 2.0)])
    before = {p.relative_to(env): p.read_bytes() for p in env.rglob("*") if p.is_file()}
    j = say(client, x, mode=mode)
    assert j["text"] and "clip_id" not in j
    after = {p.relative_to(env): p.read_bytes() for p in env.rglob("*") if p.is_file()}
    assert after == before
    assert say(client, x, mode="conv").get("clip_id")       # the check can tell


def test_fireside_affect_survives_ser_down(client, env, monkeypatch):
    gpu = importlib.import_module("backend.gpu_voice")

    def down(*a, **k):
        raise gpu.GpuVoiceUnavailable("busy", busy=True)

    monkeypatch.setattr(gpu, "configured", lambda: True)
    monkeypatch.setattr(gpu, "emotion", down)
    j = say(client, sig(220, 2.0), mode="fireside")
    assert j["text"] and len(j["affect"]) == 1
    assert "rms_db" in j["affect"][0] and "a" not in j["affect"][0]


def test_fireside_affect_keeps_prosody_on_any_ser_error(client, env, monkeypatch, caplog):
    """Live 2026-12-20: "speech emotion skipped ()" — the SER error was
    stringified empty, and non-Unavailable errors dropped prosody too."""
    gpu = importlib.import_module("backend.gpu_voice")

    def boom(*a, **k):
        raise RuntimeError()

    monkeypatch.setattr(gpu, "configured", lambda: True)
    monkeypatch.setattr(gpu, "emotion", boom)
    with caplog.at_level("INFO", logger="alice-console.voice"):
        j = say(client, sig(220, 2.0), mode="fireside")
    assert len(j["affect"]) == 1 and "rms_db" in j["affect"][0] and "a" not in j["affect"][0]
    msg = [r.getMessage() for r in caplog.records if "speech emotion skipped" in r.getMessage()]
    assert msg and "RuntimeError" in msg[0]


# ── the console goes on while it works ──

_HOLDS_THE_LOCK = '''
import ctypes, os


class _Any:
    def __init__(self, **k): self.__dict__.update(k)
    def validate(self): return True


OfflineSpeakerDiarizationConfig = OfflineSpeakerSegmentationModelConfig = _Any
OfflineSpeakerSegmentationPyannoteModelConfig = SpeakerEmbeddingExtractorConfig = FastClusteringConfig = _Any


class _Result(list):
    def sort_by_start_time(self): return sorted(self, key=lambda s: s.start)


class OfflineSpeakerDiarization:
    sample_rate = 16000

    def __init__(self, cfg): pass

    def process(self, x):
        if x[0] < 0:
            os._exit(3)
        print("something the library says")
        ctypes.PyDLL(None).usleep(2_000_000)      # PyDLL: with Python's lock held, like the real one
        return _Result([_Any(start=1.0, end=len(x) / 16000, speaker=1), _Any(start=0.0, end=1.0, speaker=0)])
'''


@pytest.fixture
def real(monkeypatch, tmp_path):
    import hashlib

    (tmp_path / "lib").mkdir()
    (tmp_path / "lib" / "sherpa_onnx.py").write_text(_HOLDS_THE_LOCK)
    monkeypatch.delitem(sys.modules, "sherpa_onnx", raising=False)
    monkeypatch.syspath_prepend(str(tmp_path / "lib"))
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "lib"))
    (tmp_path / diarize.SEG_MODEL_NAME).write_bytes(b"model")
    (tmp_path / "emb.onnx").write_bytes(b"model")
    monkeypatch.setattr(diarize, "SEG_MODEL_SHA256", hashlib.sha256(b"model").hexdigest())
    d = diarize.SherpaDiarizer(tmp_path, tmp_path / "emb.onnx")
    yield d
    getattr(d, "_stop", lambda: None)()
    sys.modules.pop("sherpa_onnx", None)


def test_the_console_does_not_stand_still_meanwhile(real):
    import threading
    import time

    real.load()
    out: list = []
    t = threading.Thread(target=lambda: out.append(real.segments(np.full(R * 3, 0.1))))
    worst, last = 0.0, time.perf_counter()
    t.start()
    while t.is_alive():
        time.sleep(0.01)
        now = time.perf_counter()
        worst, last = max(worst, now - last), now
    assert out == [[(0.0, 1.0, 0), (1.0, 3.0, 1)]]
    assert worst < 1.0                            # it works for 2 s


def test_a_dead_process_costs_one_clip(real):
    with pytest.raises(RuntimeError):
        real.segments(np.full(R, -1.0))
    assert real.segments(np.full(R * 2, 0.1)) == [(0.0, 1.0, 0), (1.0, 2.0, 1)]


def test_one_that_never_answers_is_given_up(real, monkeypatch):
    real.load()
    monkeypatch.setattr(real, "TIMEOUT_S", 0.3)
    with pytest.raises(RuntimeError):
        real.segments(np.full(R, 0.1))


def test_the_process_gets_no_keys(real, monkeypatch):
    monkeypatch.setenv("SOME_API_KEY", "x")
    real.load()
    assert b"SOME_API_KEY" not in Path(f"/proc/{real._proc.pid}/environ").read_bytes()
