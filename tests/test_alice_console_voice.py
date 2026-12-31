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


# ─── STT accuracy fixes (clip prep, transcript cleanup, engine choice) ─────


def test_clean_transcript_drops_non_english_noise():
    assert voice.clean_transcript("  Hello.  ") == "Hello."
    assert voice.clean_transcript(" . ") == ""
    assert voice.clean_transcript("Лав.") == ""          # multilingual Parakeet v3 on a clipped "hello"
    assert voice.clean_transcript("") == ""
    assert voice.clean_transcript("turn on\nthe lights") == "turn on the lights"


def test_prepare_clip_pads_speech_and_rejects_silence():
    np = pytest.importorskip("numpy")
    rate = voice.STT_RATE
    tone = (0.2 * np.sin(2 * np.pi * 300 * np.arange(rate // 2) / rate)).astype("float32")
    out = voice.prepare_clip(tone)
    pad = int(voice.PAD_S * rate)
    assert len(out) == len(tone) + 2 * pad
    assert not out[:pad].any() and not out[-pad:].any()
    assert voice.prepare_clip(np.zeros(rate, dtype="float32")) is None
    assert voice.prepare_clip(np.full(rate, 1e-4, dtype="float32")) is None   # room hiss
    assert voice.prepare_clip(np.zeros(0, dtype="float32")) is None


def test_silent_clip_never_reaches_the_model(tmp_path, monkeypatch):
    np = pytest.importorskip("numpy")
    for cls in (voice.ParakeetSTT, voice.FasterWhisperSTT):
        stt = cls()
        monkeypatch.setattr(voice, "load_clip", lambda p: np.zeros(16000, dtype="float32"))
        monkeypatch.setattr(stt, "_load", lambda: (_ for _ in ()).throw(AssertionError("model ran")))
        assert stt.transcribe(tmp_path / "x.wav") == ""


def test_parakeet_gets_padded_16k_audio(tmp_path, monkeypatch):
    np = pytest.importorskip("numpy")
    seen = {}

    class Model:
        def recognize(self, x, sample_rate):
            seen.update(n=len(x), rate=sample_rate)
            return " Hello. "

    clip = np.full(8000, 0.1, dtype="float32")
    monkeypatch.setattr(voice, "load_clip", lambda p: clip)
    stt = voice.ParakeetSTT()
    monkeypatch.setattr(stt, "_load", lambda: Model())
    assert stt.transcribe(tmp_path / "x.wav") == "Hello."
    assert seen == {"n": 8000 + 2 * int(voice.PAD_S * voice.STT_RATE), "rate": 16000}


def test_whisper_decodes_without_vad_and_drops_no_speech(tmp_path, monkeypatch):
    np = pytest.importorskip("numpy")
    from types import SimpleNamespace as NS
    kw = {}

    class Model:
        def transcribe(self, x, **k):
            kw.update(k)
            return iter([NS(text=" Hello.", no_speech_prob=0.1, avg_logprob=-0.2),
                         NS(text=" Thank you.", no_speech_prob=0.9, avg_logprob=-1.5)]), None

    monkeypatch.setattr(voice, "load_clip", lambda p: np.full(8000, 0.1, dtype="float32"))
    stt = voice.FasterWhisperSTT()
    monkeypatch.setattr(stt, "_load", lambda: Model())
    assert stt.transcribe(tmp_path / "x.wav") == "Hello."
    assert kw["vad_filter"] is False and kw["beam_size"] == 5
    assert kw["condition_on_previous_text"] is False and kw["language"] == "en"


@pytest.mark.parametrize("env,cls", [("parakeet", "ParakeetSTT"), ("whisper", "FasterWhisperSTT")])
def test_stt_engine_knob(monkeypatch, env, cls):
    monkeypatch.setattr(voice, "VOICE_BACKEND", "local")
    monkeypatch.setattr(voice, "STT_ENGINE", env)
    monkeypatch.setattr(voice, "_ENGINES", {})
    stt, _ = voice.engines()          # constructors are lazy: no model load
    assert type(stt).__name__ == cls


def test_default_stt_is_english_only_parakeet():
    # v3 is multilingual and answered a clipped "status update" in French.
    assert voice.PARAKEET_MODEL == "nemo-parakeet-tdt-0.6b-v2"
    assert voice.PARAKEET_MODEL_MULTI == "nemo-parakeet-tdt-0.6b-v3"
    src = (_CONSOLE_DIR / "backend" / "voice.py").read_text()
    assert 'os.environ.get("ALICE_CONSOLE_STT", "parakeet")' in src
    assert 'os.environ.get("ALICE_CONSOLE_STT_LANG", "en")' in src


# ─── transcription language (en: English-only model; es…: multilingual) ──


@pytest.fixture
def lang_file(monkeypatch, tmp_path):
    f = tmp_path / "voice.json"
    monkeypatch.setattr(voice, "SETTINGS_FILE", f)
    monkeypatch.setattr(voice, "_lang_cache", None)
    monkeypatch.setattr(voice, "STT_LANG", "en")
    return f


def _set_lang(f, lang, tick):
    import json
    import os
    f.write_text(json.dumps({"tts_voice": "af_heart", "stt_lang": lang}))
    os.utime(f, ns=(tick * 10 ** 9, tick * 10 ** 9))   # distinct mtime per write


def test_stt_lang_defaults_to_english(lang_file, monkeypatch):
    assert voice.stt_lang() == "en"                     # no voice.json
    lang_file.write_text('{"tts_voice": "af_heart"}')
    assert voice.stt_lang() == "en"                     # file without the key
    monkeypatch.setattr(voice, "STT_LANG", "es")
    assert voice.stt_lang() == "es"                     # env default applies
    lang_file.write_text("not json")
    monkeypatch.setattr(voice, "_lang_cache", None)
    assert voice.stt_lang() == "es"


def test_stt_lang_follows_voice_json_without_restart(lang_file):
    _set_lang(lang_file, "es", 1)
    assert voice.stt_lang() == "es"
    _set_lang(lang_file, "EN", 2)
    assert voice.stt_lang() == "en"
    _set_lang(lang_file, "french!", 3)                  # junk → English
    assert voice.stt_lang() == "en"


@pytest.mark.parametrize("engine,lang,cls,model", [
    ("parakeet", "en", "ParakeetSTT", "nemo-parakeet-tdt-0.6b-v2"),
    ("parakeet", "es", "ParakeetSTT", "nemo-parakeet-tdt-0.6b-v3"),
    ("whisper", "en", "FasterWhisperSTT", "small.en"),
    ("whisper", "es", "FasterWhisperSTT", "small"),
])
def test_language_picks_the_model(monkeypatch, lang_file, engine, lang, cls, model):
    monkeypatch.setattr(voice, "VOICE_BACKEND", "local")
    monkeypatch.setattr(voice, "STT_ENGINE", engine)
    monkeypatch.setattr(voice, "_ENGINES", {"tts": voice.FakeTTS()})
    _set_lang(lang_file, lang, 1)
    stt, _ = voice.engines()                            # constructors are lazy: no model load
    assert type(stt).__name__ == cls and stt._name == model
    assert stt._model is None
    if engine == "whisper":
        assert stt.language == lang


def test_second_language_model_is_built_only_when_picked(monkeypatch, lang_file):
    monkeypatch.setattr(voice, "VOICE_BACKEND", "local")
    monkeypatch.setattr(voice, "STT_ENGINE", "parakeet")
    monkeypatch.setattr(voice, "_ENGINES", {"tts": voice.FakeTTS()})
    en, _ = voice.engines()
    assert set(voice._ENGINES) == {"tts", "stt"}
    _set_lang(lang_file, "es", 1)
    es, _ = voice.engines()
    assert es is not en and es._name == voice.PARAKEET_MODEL_MULTI
    assert voice.stt_for("fr") is es                    # one multilingual Parakeet for all
    _set_lang(lang_file, "en", 2)
    assert voice.engines()[0] is en                     # switching back reuses the loaded one


def test_whisper_multilingual_is_told_the_language(tmp_path, monkeypatch):
    np = pytest.importorskip("numpy")
    from types import SimpleNamespace as NS
    kw = {}

    class Model:
        def transcribe(self, x, **k):
            kw.update(k)
            return iter([NS(text=" Hola.", no_speech_prob=0.1, avg_logprob=-0.2)]), None

    monkeypatch.setattr(voice, "load_clip", lambda p: np.full(8000, 0.1, dtype="float32"))
    stt = voice.FasterWhisperSTT(voice.WHISPER_MODEL_MULTI, "es")
    monkeypatch.setattr(stt, "_load", lambda: Model())
    assert stt.transcribe(tmp_path / "x.wav") == "Hola."
    assert kw["language"] == "es"


def test_transcribe_and_status_use_the_current_language(monkeypatch, lang_file):
    monkeypatch.setattr(voice, "VOICE_BACKEND", "fake")
    monkeypatch.setattr(voice, "_ENGINES", {})
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    try:
        with TestClient(main.app) as c:
            assert c.get("/api/voice/status").json() == {
                "enabled": True, "backend": "fake", "stt_lang": "en", "stt_model": "fake-en"}
            _set_lang(lang_file, "es", 1)
            assert c.get("/api/voice/status").json()["stt_model"] == "fake-es"
            r = c.post("/api/voice/transcribe", files={"audio": ("v.webm", b"x" * 100, "audio/webm")})
            assert r.status_code == 200 and r.json()["text"]
            assert voice._ENGINES["stt:es"].language == "es"
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)


def test_stt_lang_script_is_wired():
    sh = (_CONSOLE_DIR / "scripts" / "stt-lang.sh")
    assert sh.stat().st_mode & 0o111
    src = sh.read_text()
    assert '"stt_lang"' in src and "voice.json" in src and "aimax1" in src and "bazzite" in src


# ─── conversation mode: timing + voice marker ───────────────────────────


def test_transcribe_and_speak_report_model_time(client, engines):
    r = client.post("/api/voice/transcribe", files={"audio": ("v.wav", b"x" * 100, "audio/wav")})
    assert isinstance(r.json()["ms"], (int, float)) and r.json()["ms"] >= 0
    r = client.post("/api/voice/speak", json={"text": "Hello there."})
    assert float(r.headers["X-Voice-Ms"]) >= 0


def test_podman_voice_message_is_marked_and_prompt_warns(client, monkeypatch, tmp_path):
    monkeypatch.setattr(main, "CHAT_MODE", "podman-exec")
    monkeypatch.setattr(main, "CHAT_PODMAN_LOG", tmp_path / "chat.jsonl")
    prompts: list[str] = []
    monkeypatch.setattr(main, "_start_podman_turn", lambda p, *a, **k: prompts.append(p))
    r = client.post("/api/chat", json={"text": "turn off the lights", "input": "voice"})
    assert r.status_code == 202, r.text
    assert r.json()["user"]["input"] == "voice"
    assert prompts[0].startswith(main.CHAT_VOICE_NOTE) and prompts[0].endswith("turn off the lights")
    # Typed: no marker, prompt unchanged.
    r = client.post("/api/chat", json={"text": "typed"})
    assert "input" not in r.json()["user"] and prompts[1] == "typed"
    # Anything but exactly "voice" is ignored.
    r = client.post("/api/chat", json={"text": "x", "input": "VOICE!"})
    assert "input" not in r.json()["user"] and prompts[2] == "x"


def test_statussite_voice_message_forwards_marker(client, monkeypatch):
    sent: list[dict] = []

    class FakeResp:
        status_code = 200
        content = b'{"ok": true}'

    class FakeClient:
        async def post(self, url, json=None, **kw):
            sent.append(json)
            return FakeResp()

    async def fake_client():
        return FakeClient()

    monkeypatch.setattr(main, "CHAT_MODE", "statussite")
    monkeypatch.setattr(main, "_status_key", lambda: "k")
    monkeypatch.setattr(main, "_chat_client", fake_client)
    assert client.post("/api/chat", json={"text": "hi", "input": "voice"}).status_code == 200
    assert client.post("/api/chat", json={"text": "typed"}).status_code == 200
    assert sent[0]["input"] == "voice" and "input" not in sent[1]
    # A note left in the phone app: the status site takes "Note: " off, so that an older one still shows it.
    assert client.post("/api/chat", json={"text": "Note: hi", "input": "voice", "note": True}).status_code == 200
    assert client.post("/api/chat", json={"text": "Note: hi", "note": True}).status_code == 200
    assert (sent[2]["text"], sent[2]["note"]) == ("Note: hi", True) and "note" not in sent[3] and "note" not in sent[0]


def test_podman_note(client, monkeypatch, tmp_path):
    monkeypatch.setattr(main, "CHAT_MODE", "podman-exec")
    monkeypatch.setattr(main, "CHAT_PODMAN_LOG", tmp_path / "chat.jsonl")
    prompts: list[str] = []
    monkeypatch.setattr(main, "_start_podman_turn", lambda p, *a, **k: prompts.append(p))
    row = client.post("/api/chat", json={"text": "Note (said Tue Dec 30, 14:05): order paint", "input": "voice", "note": True}).json()["user"]
    assert (row["text"], row["note"]) == ("order paint", "said Tue Dec 30, 14:05")
    assert "let go (said Tue Dec 30, 14:05). " in prompts[0] and prompts[0].endswith("\norder paint") and main.CHAT_VOICE_NOTE not in prompts[0]


def test_a_note_with_several_voices_keeps_the_names(client, monkeypatch):
    """The names in it are believed because the server wrote them: "Note: " in front isn't an edit."""
    from backend import speaker

    lines = "Jason: buy milk\nKatie: and bread"
    tok = speaker.issue_token({"speaker": "multiple", "text": lines})
    seen = {}
    monkeypatch.setattr(main, "CHAT_MODE", "podman-exec")
    monkeypatch.setattr(main, "_chat_podman_append", seen.update)
    monkeypatch.setattr(main, "_start_podman_turn", lambda *a, **k: None)
    client.post("/api/chat", json={"text": "Note: " + lines, "input": "voice", "note": True, "voice_token": tok})
    assert seen["speaker"] == "multiple" and seen["text"] == lines


# ─── Parakeet int8 self-test / fp32 fallback ────────────────────────────


def test_selftest_clip_is_bundled_16k_mono():
    with wave.open(str(voice.SELFTEST_CLIP), "rb") as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, voice.STT_RATE)
        assert 1.0 < w.getnframes() / w.getframerate() < 5.0


def test_selftest_ok():
    assert voice.selftest_ok("Hello Alice, this is a voice test.")
    assert voice.selftest_ok("hello alice this is the voice test")
    assert not voice.selftest_ok("")
    assert not voice.selftest_ok("Yeah.")


def _parakeet_with(monkeypatch, heard: dict):
    """ParakeetSTT whose int8 / fp32 models 'hear' heard[q] on the self-test clip."""
    np = pytest.importorskip("numpy")
    opened = []

    class Model:
        def __init__(self, q):
            self.q = q

        def recognize(self, x, sample_rate):
            assert sample_rate == voice.STT_RATE and len(x) > 0
            return heard[self.q]

    monkeypatch.setattr(voice, "load_clip", lambda p: np.full(16000, 0.1, dtype="float32"))
    stt = voice.ParakeetSTT()
    monkeypatch.setattr(stt, "_open", lambda q: opened.append(q or "fp32") or Model(q or "fp32"))
    return stt, opened


def test_parakeet_keeps_int8_when_selftest_passes(monkeypatch):
    stt, opened = _parakeet_with(monkeypatch, {"int8": voice.SELFTEST_TEXT, "fp32": "x"})
    assert stt._load().q == "int8"
    assert opened == ["int8"] and stt.quantization == "int8"
    stt._load()
    assert opened == ["int8"]          # loaded once


def test_parakeet_falls_back_to_fp32_when_int8_hears_nothing(monkeypatch, caplog):
    # Bazzite (i9-9900K, AVX2 without VNNI): int8 encoder saturates → "".
    stt, opened = _parakeet_with(monkeypatch, {"int8": "", "fp32": voice.SELFTEST_TEXT})
    with caplog.at_level("INFO", logger="alice-console.voice"):
        assert stt._load().q == "fp32"
    assert opened == ["int8", "fp32"] and stt.quantization == "fp32"
    assert any(r.levelname == "ERROR" and "SELF-TEST FAILED" in r.message for r in caplog.records)


def test_parakeet_logs_loudly_when_fp32_also_fails(monkeypatch, caplog):
    stt, _ = _parakeet_with(monkeypatch, {"int8": "", "fp32": "Yeah."})
    with caplog.at_level("ERROR", logger="alice-console.voice"):
        assert stt._load().q == "fp32"    # still serves; the log says why it's wrong
    assert sum("SELF-TEST FAILED" in r.message for r in caplog.records) == 2


def test_parakeet_fp32_uses_its_own_cache_dir(monkeypatch, tmp_path):
    seen = []
    fake = type(sys)("onnx_asr")
    fake.load_model = lambda name, path, **kw: seen.append((path, kw["quantization"]))
    monkeypatch.setitem(sys.modules, "onnx_asr", fake)
    from types import SimpleNamespace as NS
    monkeypatch.setitem(sys.modules, "onnxruntime", NS(SessionOptions=lambda: NS(add_session_config_entry=lambda *_a: None)))
    monkeypatch.setattr(voice, "VOICE_DIR", tmp_path)
    stt = voice.ParakeetSTT()
    stt._open("int8")
    stt._open(None)
    base = tmp_path / "parakeet" / voice.PARAKEET_MODEL
    assert seen == [(str(base), "int8"), (str(base) + "-fp32", None)]


@pytest.mark.parametrize("text,said", [
    ("Write to anna.b@example.org.", "Write to the address in the chat."),
    ("It's at example.com/x?z=1, have a look.", "It's at the link in the chat, have a look."),
    ("It was a1b2c3d4e5f that broke it.", "It was the code in the chat that broke it."),
    ("The id is 0f8fad5b-d9cd-469f-a165-70867728950e.", "The id is the code in the chat."),
    # What one can say, or may be waiting for.
    ("Go to example.com for it.", None), ("Call 585 555 0100 or +15855550100.", None),
    ("The 30-year-old has a WH1000XM5 and a 1080p screen, since 2026-12-29 at 10:30.", None),
    ("…", ""), ("... .", ""),
])
def test_addresses_and_codes_are_not_spelled_out(text, said):
    assert voice.speech_text(text) == (text if said is None else said)


def test_dots_alone_are_no_sentence():
    from backend import speakable

    assert speakable.split_sentences("…") == [] and speakable.split_sentences("Well… … Yes.") == ["Well… Yes."]
