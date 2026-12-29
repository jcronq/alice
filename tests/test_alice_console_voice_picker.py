"""Config → Voice: TTS voice catalog, previews, and the persisted live voice.
Plus audio attachments being accepted for upload (console + status-site).

Fake engines only; Kokoro is never loaded.
"""
from __future__ import annotations

import importlib
import json
import stat
import sys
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


class CountingTTS(voice.FakeTTS):
    def __init__(self):
        self.calls: list[tuple[str, str | None]] = []

    def synth(self, text, voice=None):
        self.calls.append((text, voice))
        return super().synth(text, voice)


@pytest.fixture
def tts(monkeypatch, tmp_path):
    t = CountingTTS()
    monkeypatch.setattr(voice, "VOICE_BACKEND", "fake")
    monkeypatch.setattr(voice, "_ENGINES", {"stt": voice.FakeSTT(), "tts": t})
    monkeypatch.setattr(voice, "VOICE_DIR", tmp_path / "cache")
    monkeypatch.setattr(voice, "SETTINGS_FILE", tmp_path / "cfg" / "voice.json")
    monkeypatch.setattr(voice, "_current_voice", None)
    return t


@pytest.fixture
def client(tts):
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    try:
        with TestClient(main.app) as c:
            yield c
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)


def test_picker_routes_require_session(tts):
    with TestClient(main.app) as c:
        assert c.get("/api/voice/voices").status_code == 401
        assert c.get("/api/voice/preview/af_heart").status_code == 401
        assert c.get("/api/voice/preview/chatterbox").status_code == 401
        assert c.post("/api/voice/voice", json={"voice": "af_heart"}).status_code == 401
    assert tts.calls == []


def test_catalog_shortlist_and_gpu_entries(client):
    j = client.get("/api/voice/voices").json()
    assert j["current"] == "af_sarah"  # default until Jason picks one
    by = {v["id"]: v for v in j["voices"]}
    live = [v["id"] for v in j["voices"] if v["live"]]
    assert live == ["af_heart", "af_bella", "af_nicole", "bf_emma", "am_michael", "bm_george", "af_sarah"]
    assert by["af_heart"]["grade"] == "A" and by["af_bella"]["grade"] == "A-"
    assert by["bm_george"]["grade"] == "C"
    gpu = {v["id"] for v in j["voices"] if not v["live"]}
    assert gpu == {"chatterbox", "chatterbox-turbo", "qwen3-serena", "qwen3-aiden"}
    for vid in gpu:
        assert by[vid]["note"] == "needs GPU — preview only"
        assert "file" not in by[vid]  # no server paths leak
    assert all(v["preview_url"] == f"/api/voice/preview/{v['id']}" for v in j["voices"])
    assert "thermostat" in j["sample"]


def test_use_voice_persists_mode_600_and_drives_speak(client, tts):
    r = client.post("/api/voice/voice", json={"voice": "af_heart"})
    assert r.status_code == 200 and r.json()["current"] == "af_heart"
    f = voice.SETTINGS_FILE
    assert json.loads(f.read_text()) == {"tts_voice": "af_heart"}
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    assert client.get("/api/voice/voices").json()["current"] == "af_heart"
    # A fresh process (cache cleared) reads it back from disk.
    voice._current_voice = None
    assert voice.current_voice() == "af_heart"


def test_settings_file_keeps_other_keys(client, tts):
    voice.SETTINGS_FILE.parent.mkdir(parents=True)
    voice.SETTINGS_FILE.write_text(json.dumps({"other": 1, "tts_voice": "af_sarah"}))
    client.post("/api/voice/voice", json={"voice": "bf_emma"})
    assert json.loads(voice.SETTINGS_FILE.read_text()) == {"other": 1, "tts_voice": "bf_emma"}


def test_corrupt_or_unknown_saved_voice_falls_back(tts):
    voice.SETTINGS_FILE.parent.mkdir(parents=True)
    voice.SETTINGS_FILE.write_text("{not json")
    assert voice.current_voice() == "af_sarah"
    voice._current_voice = None
    voice.SETTINGS_FILE.write_text(json.dumps({"tts_voice": "chatterbox"}))  # preview-only
    assert voice.current_voice() == "af_sarah"


def test_cannot_use_preview_only_or_unknown(client):
    assert client.post("/api/voice/voice", json={"voice": "chatterbox"}).status_code == 400
    assert client.post("/api/voice/voice", json={"voice": "../../etc"}).status_code == 404
    assert client.post("/api/voice/voice", json={}).status_code == 404
    assert not voice.SETTINGS_FILE.exists()


def test_kokoro_engine_speaks_in_the_selected_voice(tts, monkeypatch):
    """KokoroTTS.synth with no voice follows the live setting."""
    seen = []

    class K:
        def create(self, text, voice, speed, lang):
            seen.append(voice)
            return [0.0] * 10, 24000

    k = voice.KokoroTTS()
    k._k = K()
    k.synth("hi")
    voice.set_voice("am_michael")
    k.synth("hi")
    k.synth("hi", voice="bf_emma")
    assert seen == ["af_sarah", "am_michael", "bf_emma"]


def test_kokoro_preview_rendered_once_then_cached(client, tts):
    r1 = client.get("/api/voice/preview/af_bella")
    assert r1.status_code == 200 and r1.headers["content-type"] == "audio/wav"
    r2 = client.get("/api/voice/preview/af_bella")
    assert r2.content == r1.content
    assert tts.calls == [(voice.PREVIEW_TEXT, "af_bella")]
    assert voice.preview_path("af_bella").exists()
    # Range → 206 (iOS Safari's <audio> requires it).
    r3 = client.get("/api/voice/preview/af_bella", headers={"Range": "bytes=0-99"})
    assert r3.status_code == 206 and len(r3.content) == 100


def test_preview_cache_keyed_by_sentence(tts, monkeypatch):
    a = voice.preview_path("af_heart")
    monkeypatch.setattr(voice, "PREVIEW_TEXT", "Something else.")
    assert voice.preview_path("af_heart") != a


def test_gpu_preview_served_from_assets(client, tts):
    for vid, v in voice.VOICES_BY_ID.items():
        if v["live"]:
            continue
        r = client.get(f"/api/voice/preview/{vid}")
        assert r.status_code == 200, vid
        assert r.headers["content-type"] == "audio/mp4"
        assert r.content[4:8] == b"ftyp"  # real m4a
        assert r.content == (voice.PREVIEW_ASSETS / v["file"]).read_bytes()
    assert tts.calls == []  # never synthesised
    r = client.get("/api/voice/preview/chatterbox", headers={"Range": "bytes=0-9"})
    assert r.status_code == 206


def test_preview_unknown_404(client):
    assert client.get("/api/voice/preview/nope").status_code == 404
    assert client.get("/api/voice/preview/..%2fvoice.py").status_code == 404


def test_warmup_prerenders_every_live_preview(tts):
    for v in voice.VOICES:
        if v["live"]:
            voice.render_preview(tts, v["id"])
    assert sorted(c[1] for c in tts.calls) == sorted(v["id"] for v in voice.VOICES if v["live"])


def test_assets_not_reachable_via_static_mount(client):
    """The GPU samples live outside frontend/, so only the gated route serves them."""
    assert client.get("/assets/voice-previews/chatterbox.m4a").status_code in (401, 404)
    assert client.get("/voice-previews/chatterbox.m4a").status_code in (401, 404)


# ─── audio attachments are accepted for upload ──────────────────────────

@pytest.mark.parametrize("name,declared", [
    ("memo.wav", "audio/wav"), ("memo.wav", "audio/x-wav"), ("song.mp3", "audio/mpeg"),
    ("Voice Memo.m4a", "audio/x-m4a"), ("memo.m4a", "audio/mp4"), ("clip.ogg", "audio/ogg"),
    ("memo.m4a", "application/octet-stream"), ("memo.mp3", ""),
])
def test_console_accepts_audio_uploads(name, declared):
    assert (main._chat_mime(name, declared) or "").startswith("audio/")


def test_status_site_accepts_audio_uploads():
    ss = importlib.import_module("status_site.server")
    for n in ("a.wav", "a.mp3", "a.m4a", "a.ogg", "a.opus", "a.flac", "a.aac"):
        assert ss.mime_allowed(n), n
    assert ss.guess_mime("a.m4a") == "audio/mp4"
    assert not ss.mime_allowed("a.exe")


def test_when_quiet_ends_a_conversation(client):
    assert client.get("/api/voice/voices").json()["quiet_min"] == voice.QUIET_MIN
    client.post("/api/voice/voice", json={"voice": "af_heart"})
    for n in (30, 0):
        assert client.post("/api/voice/quiet", json={"minutes": n}).json() == {"ok": True, "quiet_min": n}
        assert client.get("/api/voice/voices").json()["quiet_min"] == n
        with client.websocket_connect("/api/voice/stream") as ws:
            assert ws.receive_json()["quiet_min"] == n
    assert json.loads(voice.SETTINGS_FILE.read_text()) == {"tts_voice": "af_heart", "conversation_quiet_min": 0}
    assert stat.S_IMODE(voice.SETTINGS_FILE.stat().st_mode) == 0o600
    for bad in ({"minutes": -1}, {"minutes": "5"}, {"minutes": True}, {"minutes": voice.QUIET_MAX + 1}, {}, []):
        assert client.post("/api/voice/quiet", json=bad).status_code == 400
    for saved in ("lots", None, [1]):          # written by hand, and wrong
        voice.SETTINGS_FILE.write_text(json.dumps({"conversation_quiet_min": saved}))
        assert voice.quiet_min() == voice.QUIET_MIN
