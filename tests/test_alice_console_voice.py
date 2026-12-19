"""alice-console voice mode: /api/voice/* with fake STT/TTS engines.

Never loads faster-whisper / Kokoro: the engine cache is pre-seeded with
fakes, so no model download and no CPU-heavy inference in tests.
"""
from __future__ import annotations

import importlib
import io
import sys
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))

try:
    main = importlib.import_module("backend.main")
    voice = importlib.import_module("backend.voice")
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)


class RecordingSTT:
    def __init__(self, text="turn on the office lights"):
        self.text = text
        self.calls: list[tuple[str, bytes]] = []

    def transcribe(self, path: Path) -> str:
        self.calls.append((path.suffix, path.read_bytes()))
        return self.text


class RecordingTTS:
    def __init__(self):
        self.calls: list[str] = []

    def synth(self, text: str) -> bytes:
        self.calls.append(text)
        return voice.wav_bytes([0.0] * 160, 16000)


@pytest.fixture
def engines(monkeypatch):
    stt, tts = RecordingSTT(), RecordingTTS()
    monkeypatch.setattr(voice, "VOICE_BACKEND", "fake")
    monkeypatch.setattr(voice, "_ENGINES", {"stt": stt, "tts": tts})
    return stt, tts


@pytest.fixture
def client(engines):
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    try:
        with TestClient(main.app) as c:
            yield c
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)


def test_voice_routes_require_session(engines):
    with TestClient(main.app) as c:
        assert c.get("/api/voice/status").status_code == 401
        r = c.post("/api/voice/transcribe", files={"audio": ("v.webm", b"x" * 100, "audio/webm")})
        assert r.status_code == 401
        assert c.post("/api/voice/speak", json={"text": "hi"}).status_code == 401
    stt, tts = engines
    assert stt.calls == [] and tts.calls == []


def test_every_voice_route_is_session_gated():
    """Any route under /api/voice must carry the require_session dependency."""
    flat = []
    for r in main.app.routes:
        # FastAPI >= 0.16x wraps include_router() in an _IncludedRouter.
        ctx = getattr(r, "effective_route_contexts", None)
        flat.extend(ctx() if callable(ctx) else [r])
    voice_routes = [r for r in flat if (getattr(r, "path", None) or "").startswith("/api/voice")]
    assert {r.path for r in voice_routes} >= {"/api/voice/status", "/api/voice/transcribe", "/api/voice/speak"}
    for r in voice_routes:
        deps = [d.call for d in r.dependant.dependencies]
        assert main.require_session in deps, r.path


def test_transcribe_returns_text_and_keeps_suffix(client, engines):
    stt, _ = engines
    r = client.post("/api/voice/transcribe", files={"audio": ("voice.m4a", b"\x00fake-aac" * 50, "audio/mp4")})
    assert r.status_code == 200
    assert r.json()["text"] == "turn on the office lights"
    assert stt.calls[0][0] == ".m4a"
    assert stt.calls[0][1].startswith(b"\x00fake-aac")


def test_transcribe_does_not_send_a_chat_turn(client, engines, monkeypatch):
    """The browser sends the transcript through /api/chat; this route never does."""
    called = []
    monkeypatch.setattr(main, "_chat_post", lambda *a, **k: called.append(1))
    client.post("/api/voice/transcribe", files={"audio": ("v.webm", b"x" * 100, "audio/webm")})
    assert called == []


def test_transcribe_rejects_oversize(client, engines, monkeypatch):
    monkeypatch.setattr(voice, "MAX_AUDIO_BYTES", 1000)
    r = client.post("/api/voice/transcribe", files={"audio": ("v.webm", b"x" * 5000, "audio/webm")})
    assert r.status_code == 413
    assert engines[0].calls == []


def test_transcribe_engine_error_is_500_without_internals(client, engines):
    stt, _ = engines

    def boom(path):
        raise RuntimeError("/secret/path exploded")

    stt.transcribe = boom
    r = client.post("/api/voice/transcribe", files={"audio": ("v.webm", b"x" * 100, "audio/webm")})
    assert r.status_code == 500
    assert "secret" not in r.text


def test_speak_returns_wav_of_cleaned_text(client, engines):
    _, tts = engines
    r = client.post("/api/voice/speak", json={"text": "**Done.** See [the PR](https://x.y/1).\n```py\nx=1\n```"})
    assert r.status_code == 200
    assert r.headers["content-type"] == "audio/wav"
    with wave.open(io.BytesIO(r.content)) as w:
        assert w.getframerate() == 16000 and w.getnchannels() == 1
    said = tts.calls[0]
    assert "Done." in said and "the PR" in said
    assert "https" not in said and "x=1" not in said and "*" not in said


def test_speak_empty_is_400(client, engines):
    assert client.post("/api/voice/speak", json={"text": "  "}).status_code == 400
    assert client.post("/api/voice/speak", json={"text": "```\ncode only\n```"}).status_code == 200


def test_voice_off_is_503(client, monkeypatch):
    monkeypatch.setattr(voice, "VOICE_BACKEND", "off")
    assert client.get("/api/voice/status").json() == {"enabled": False, "backend": "off"}
    assert client.post("/api/voice/speak", json={"text": "hi"}).status_code == 503


def test_speech_text_truncates_at_sentence():
    long = "Short sentence. " * 300
    out = voice.speech_text(long, limit=200)
    assert len(out) <= 200 and out.endswith(".")


def test_speech_text_strips_markdown():
    out = voice.speech_text("# Heading\n- one\n- two `cmd`\n> quote")
    assert out == "Heading\none\ntwo cmd\nquote"


def test_fake_engines_are_deterministic(tmp_path):
    p = tmp_path / "a.webm"
    p.write_bytes(b"abc")
    assert voice.FakeSTT().transcribe(p)
    (tmp_path / "e.webm").write_bytes(b"")
    assert voice.FakeSTT().transcribe(tmp_path / "e.webm") == ""
    assert voice.FakeTTS().synth("hi")[:4] == b"RIFF"


def test_index_wires_voice_url():
    html = (_CONSOLE_DIR / "frontend" / "index.html").read_text()
    assert 'voice-url="/api/voice"' in html
