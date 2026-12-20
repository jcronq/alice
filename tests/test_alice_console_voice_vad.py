"""Server-side speech check before STT (backend/vad.py) + adaptive end of turn."""
from __future__ import annotations

import importlib
import io
import json
import math
import shutil
import struct
import subprocess
import sys
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

np = pytest.importorskip("numpy")

_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))

try:
    main = importlib.import_module("backend.main")
    voice = importlib.import_module("backend.voice")
    vad = importlib.import_module("backend.vad")
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)


def wav(samples, rate=16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(struct.pack(f"<{len(samples)}h", *[int(max(-1, min(1, s)) * 32767) for s in samples]))
    return buf.getvalue()


def tone(hz, secs, amp=0.3, lead=0.0, rate=16000):
    return [0.0] * int(lead * rate) + [amp * math.sin(2 * math.pi * hz * i / rate) for i in range(int(secs * rate))]


class RecordingSTT:
    def __init__(self):
        self.seen: list[float] = []

    def transcribe(self, path: Path) -> str:
        with wave.open(str(path)) as w:
            self.seen.append(w.getnframes() / w.getframerate())
        return "turn off the lights"


@pytest.fixture
def client(monkeypatch):
    stt = RecordingSTT()
    monkeypatch.setattr(voice, "VOICE_BACKEND", "fake")
    monkeypatch.setattr(voice, "_ENGINES", {"stt": stt, "tts": voice.FakeTTS()})
    monkeypatch.setattr(vad, "_VAD", {})
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    try:
        with TestClient(main.app) as c:
            c.stt = stt
            yield c
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)


def post(client, samples):
    return client.post("/api/voice/transcribe", files={"audio": ("voice.wav", wav(samples), "audio/wav")}).json()


def test_noise_never_reaches_stt(client):
    j = post(client, tone(3200, 1.5))          # a squeal (fake VAD: centroid > 2.5 kHz)
    assert j["noise"] is True and j["text"] == "" and client.stt.seen == []
    j = post(client, [0.0] * 16000)            # silence
    assert j.get("noise") is True and client.stt.seen == []


def test_speech_is_trimmed_to_segments(client):
    # 2 s silence, 1 s "speech", 2 s silence → STT sees ~1 s + 2 × PAD_S
    j = post(client, [0.0] * 32000 + tone(300, 1.0) + [0.0] * 32000)
    assert j["text"] == "turn off the lights" and not j.get("noise")
    assert 0.9 <= j["speech_s"] <= 1.1
    assert abs(client.stt.seen[0] - (1.0 + 2 * vad.PAD_S)) < 0.1


def test_trim_merges_overlapping_spans():
    x = np.zeros(16000 * 5, dtype="float32")
    y = vad.trim(x, [(1.0, 1.5), (1.7, 2.0), (4.0, 4.2)], pad=0.3)
    # [0.7, 2.3] merged + [3.7, 4.5]
    assert len(y) == int(1.6 * 16000) + int(0.8 * 16000)
    assert len(vad.trim(x, [])) == len(x)


def test_analyze_noise_flag():
    class V:
        def segments(self, x):
            return [(0.0, 0.2)]

    import backend.vad as m
    old = m._VAD.get("v")
    m._VAD["v"] = V()
    try:
        assert m.analyze(np.zeros(100, dtype="float32"))["noise"] is True
    finally:
        if old is None:
            m._VAD.pop("v", None)
        else:
            m._VAD["v"] = old


def test_undecodable_clip_still_transcribed(client, monkeypatch):
    monkeypatch.setattr(client.stt, "transcribe", lambda path: "fine")
    r = client.post("/api/voice/transcribe", files={"audio": ("voice.webm", b"x" * 500, "audio/webm")})
    assert r.status_code == 200 and "noise" not in r.json()


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_awaits_more(tmp_path):
    mod = (Path(__file__).resolve().parents[1] / "web_components/alice_chat/src/chat-helpers.js").as_uri()
    cut = ["Turn on the lights and", "If it's an unknown person, then you can uh", "Yeah uh another idea.",
           "So I was thinking that maybe we could.", "Can you um?", "But then", "I want to check the um."]
    done = ["Turn off the kitchen lights.", "What time is it?", "Yeah, that sounds good.", "Okay, thanks.",
            "No, it was fine. I just needed to hear it again.", "Lock the front door, please.", ""]
    js = tmp_path / "a.mjs"
    js.write_text(f"import * as ux from {json.dumps(mod)};\n"
                  f"console.log(JSON.stringify([{json.dumps(cut)}.map(ux.awaitsMore), "
                  f"{json.dumps(done)}.map(ux.awaitsMore), ux.CONV_CONTINUE_SILENCE_MS]));")
    a, b, ms = json.loads(subprocess.run(["node", str(js)], capture_output=True, text=True, check=True).stdout)
    assert all(a), dict(zip(cut, a))
    assert not any(b), dict(zip(done, b))
    assert ms == 1800


def test_speech_after_join():
    segs = [(0.5, 1.5), (2.0, 2.4)]
    assert vad.speech_after(segs, 1.8) == 0.4
    assert vad.speech_after(segs, 1.0) == 0.9
    assert vad.speech_after(segs, 3.0) == 0.0


def test_resumed_part_that_is_only_a_squeal_is_noise(client):
    # 1 s speech, 0.3 s gap, then a squeal: the part after the join isn't speech
    samples = tone(300, 1.0) + [0.0] * 4800 + tone(3400, 0.8)
    meta = json.dumps({"mode": "conv", "cut": "merged", "merge_at_ms": 1300})
    r = client.post("/api/voice/transcribe", files={"audio": ("voice.wav", wav(samples), "audio/wav")},
                    data={"meta": meta}).json()
    assert r.get("noise") is True and r.get("continuation_noise") is True and client.stt.seen == []
    # …and a real continuation goes to STT as one clip
    samples = tone(300, 1.0) + [0.0] * 4800 + tone(250, 1.0)
    r = client.post("/api/voice/transcribe", files={"audio": ("voice.wav", wav(samples), "audio/wav")},
                    data={"meta": meta}).json()
    assert not r.get("noise") and len(client.stt.seen) == 1
