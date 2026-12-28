"""alice-console speaker ID: enrollment, identification policy, and the
speaker reaching the chat row / Alice's prompt / status-site surface.

Fake embedder only (spectral fingerprint: a 220 Hz tone and a 660 Hz tone
are two "speakers"); the ERes2Net model is never loaded.
"""
from __future__ import annotations

import importlib
import io
import json
import math
import stat
import struct
import sys
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))

pytest.importorskip("numpy")  # speaker ID math; CI gets it from the dev group

try:
    main = importlib.import_module("backend.main")
    voice = importlib.import_module("backend.voice")
    speaker = importlib.import_module("backend.speaker")
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)


def tone(hz: float, secs: float = 2.5, amp: float = 0.3, rate: int = 16000, lead: float = 0.0) -> bytes:
    n = int(rate * secs)
    pad = int(rate * lead)
    samples = [0] * pad + [int(amp * 32767 * math.sin(2 * math.pi * hz * i / rate)
                                * (1 + 0.3 * math.sin(2 * math.pi * 3 * i / rate)) / 1.3)
                           for i in range(n)]
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return buf.getvalue()


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(voice, "VOICE_BACKEND", "fake")
    monkeypatch.setattr(voice, "_ENGINES", {"stt": voice.FakeSTT(), "tts": voice.FakeTTS()})
    monkeypatch.setattr(voice, "VOICE_DIR", tmp_path / "cache")
    monkeypatch.setattr(speaker, "SPEAKERS_FILE", tmp_path / "cfg" / "speakers.json")
    monkeypatch.setattr(speaker, "SCORES_LOG", tmp_path / "cfg" / "speaker-scores.jsonl")
    monkeypatch.setattr(speaker, "_EMB", {})
    monkeypatch.setattr(speaker, "_tokens", {})
    monkeypatch.setattr(voice._vad, "_VAD", {})        # another test may have loaded the real one: tones aren't speech
    return tmp_path


@pytest.fixture
def client(env):
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    try:
        with TestClient(main.app) as c:
            yield c
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)


def enroll(client, name, hz, n=5):
    files = [("clips", (f"c{i}.wav", tone(hz * (1 + 0.004 * i)), "audio/wav")) for i in range(n)]
    return client.put(f"/api/voice/speakers/{name}", files=files)


def transcribe(client, wav):
    return client.post("/api/voice/transcribe", files={"audio": ("voice.wav", wav, "audio/wav")})


# ─── routes + storage ────────────────────────────────────────────────────

def test_speaker_routes_require_session(env):
    with TestClient(main.app) as c:
        assert c.get("/api/voice/speakers").status_code == 401
        assert c.put("/api/voice/speakers/katie", files=[("clips", ("a.wav", tone(220), "audio/wav"))]).status_code == 401
        assert c.delete("/api/voice/speakers/katie").status_code == 401


def test_enroll_stores_mode_600_and_never_serves_embeddings(client, env):
    r = enroll(client, "katie", 220)
    assert r.status_code == 200, r.text
    assert r.json()["clips"] == 5
    f = speaker.SPEAKERS_FILE
    assert f.parent == env / "cfg"  # next to auth.json / passkeys.json
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    stored = json.loads(f.read_text())["speakers"]["katie"]
    assert len(stored["embedding"]) == 48 and stored["clips"] == 5
    listing = client.get("/api/voice/speakers")
    j = listing.json()
    assert "embedding" not in listing.text
    assert [s["name"] for s in j["speakers"]] == ["katie"]
    assert j["defaults"] == ["jason", "katie"] and len(j["prompts"]) == 5
    assert stat.S_IMODE(speaker.SCORES_LOG.stat().st_mode) == 0o600


def test_any_name_with_display(client):
    files = [("clips", (f"c{i}.wav", tone(330 * (1 + 0.004 * i)), "audio/wav")) for i in range(5)]
    r = client.put("/api/voice/speakers/junie", files=files, data={"display": "Junie"})
    assert r.status_code == 200
    rows = client.get("/api/voice/speakers").json()["speakers"]
    assert rows == [{"name": "junie", "display": "Junie", "clips": 5,
                     "enrolled_at": rows[0]["enrolled_at"], "stale": False}]
    j = transcribe(client, tone(331)).json()
    assert j["speaker"]["speaker"] == "junie" and j["speaker"]["display"] == "Junie"
    bad = client.put("/api/voice/speakers/x", files=files, data={"display": "<b>"})
    assert bad.status_code == 400


def test_reenroll_replaces_and_delete_forgets(client):
    enroll(client, "katie", 220)
    first = json.loads(speaker.SPEAKERS_FILE.read_text())["speakers"]["katie"]["embedding"]
    assert enroll(client, "katie", 660).status_code == 200
    second = json.loads(speaker.SPEAKERS_FILE.read_text())["speakers"]["katie"]["embedding"]
    assert first != second
    assert client.delete("/api/voice/speakers/katie").status_code == 200
    assert client.get("/api/voice/speakers").json()["speakers"] == []
    assert client.delete("/api/voice/speakers/katie").status_code == 404


def test_enroll_rejects_short_inconsistent_and_bad_names(client):
    files = [("clips", (f"c{i}.wav", tone(220, secs=0.8 if i == 2 else 2.5), "audio/wav")) for i in range(5)]
    r = client.put("/api/voice/speakers/katie", files=files)
    assert r.status_code == 422 and "clip 3" in r.json()["detail"]
    files = [("clips", (f"c{i}.wav", tone(1800 if i == 4 else 220), "audio/wav")) for i in range(5)]
    r = client.put("/api/voice/speakers/katie", files=files)
    assert r.status_code == 422 and "clip 5" in r.json()["detail"]
    assert client.put("/api/voice/speakers/katie", files=files[:2]).status_code == 400
    assert enroll(client, "../x", 220).status_code in (400, 404)
    assert enroll(client, "Bad Name", 220).status_code == 400
    assert not speaker.SPEAKERS_FILE.exists()


# ─── identification policy ───────────────────────────────────────────────

def test_no_enrollment_means_id_off(client):
    j = transcribe(client, tone(220)).json()
    assert "speaker" not in j and "voice_token" not in j


def test_identifies_enrolled_speaker_and_unknown(client):
    enroll(client, "katie", 220)
    enroll(client, "jason", 660)
    j = transcribe(client, tone(221)).json()
    assert j["speaker"]["speaker"] == "katie" and j["speaker"]["display"] == "Katie"
    assert j["text"] and j["voice_token"]
    assert transcribe(client, tone(655)).json()["speaker"]["speaker"] == "jason"
    assert transcribe(client, tone(1500)).json()["speaker"]["speaker"] == "unknown"
    log = [json.loads(line) for line in speaker.SCORES_LOG.read_text().splitlines()]
    ident = [r for r in log if r["kind"] == "identify"]
    assert len(ident) == 3 and set(ident[0]["scores"]) == {"katie", "jason"}
    assert all("text" not in r for r in log)


def test_short_clip_is_not_identified(client):
    enroll(client, "katie", 220)
    j = transcribe(client, tone(220, secs=0.7, lead=0.5)).json()
    assert j["speaker"]["speaker"] == "short"
    assert "score" not in j["speaker"]


def test_quiet_hands_free_clip_is_not_short(client):
    """2026-12-20: hands-free phone audio peaks around -42 dBFS (frame RMS
    < 0.01). Every such clip, 14 s ones included, came back "short" (0.0 s of
    speech), so conversation mode held each one. Speech length comes from the
    VAD now, and a long quiet clip gets a real verdict."""
    enroll(client, "katie", 220)
    j = transcribe(client, tone(220, secs=3.0, amp=0.012)).json()
    assert not j.get("noise")
    assert j["speaker"]["speaker"] != "short"
    assert j["speaker"]["speech_s"] >= 2.5


def test_identify_takes_vad_speech_length(env):
    np = pytest.importorskip("numpy")
    x = (0.005 * np.sin(2 * np.pi * 200 * np.arange(16000 * 3) / 16000)).astype("float32")
    assert speaker.speech_seconds(x) >= 2.5          # quiet, but speech
    who = speaker.identify(x, speech_s=2.9)
    assert who is not None and who["speech_s"] == 2.9 and who["speaker"] != "short"


def test_speech_seconds_ignores_silence():
    np = pytest.importorskip("numpy")
    x = np.zeros(16000 * 3, dtype="float32")
    x[16000:16000 + 8000] = 0.2
    assert 0.45 <= speaker.speech_seconds(x) <= 0.55
    assert speaker.speech_seconds(np.zeros(100, dtype="float32")) == 0.0


def test_decide_threshold_and_short():
    assert speaker.decide({"katie": 0.9, "jason": 0.2}, 2.0, 0.5) == "katie"
    assert speaker.decide({"katie": 0.4, "jason": 0.2}, 2.0, 0.5) == "unknown"
    assert speaker.decide({"katie": 0.9}, 0.6, 0.5) == "short"
    assert speaker.decide({}, 2.0, 0.5) == "unknown"


def test_speaker_failure_never_costs_the_transcript(client, monkeypatch):
    enroll(client, "katie", 220)

    def boom(x):
        raise RuntimeError("model gone")

    monkeypatch.setattr(speaker, "identify", boom)
    r = transcribe(client, tone(220))
    assert r.status_code == 200 and r.json()["text"]
    assert r.json()["speaker"]["speaker"] == "unknown"


def test_tokens_single_use_and_expire(env, monkeypatch):
    t = speaker.issue_token({"speaker": "katie"})
    assert speaker.consume_token(t) == {"speaker": "katie"}
    assert speaker.consume_token(t) is None
    t2 = speaker.issue_token({"speaker": "katie"})
    monkeypatch.setattr(speaker.time, "time", lambda: 10 ** 12)
    assert speaker.consume_token(t2) is None
    assert speaker.consume_token("forged") is None


# ─── the speaker reaches the chat row + Alice ────────────────────────────

def test_podman_prompt_carries_speaker_note():
    p = main._podman_prompt("lights off", None, voice=True, speaker="katie")
    assert "(Speaker: Katie, identified by voice.)" in p and p.endswith("lights off")
    assert "unrecognized voice" in main._podman_prompt("hi", None, voice=True, speaker="unknown")
    assert "Speaker" not in main._podman_prompt("hi", None, voice=True, speaker=None)
    # Attachments no longer drop the voice / speaker notes.
    att = main._podman_prompt("see this", [{"path": "/tmp/x.png", "name": "x.png", "bytes": 3}],
                              voice=True, speaker="jason")
    assert "Jason, identified by voice" in att and "Attachments" in att


def test_chat_speaker_resolves_token_server_side(env):
    assert speaker.chat_speaker(False, "x") is None
    assert speaker.chat_speaker(True, None) is None  # ID off: nothing enrolled
    speaker.save_speaker("katie", [1.0] + [0.0] * 47, 5, 0.9)
    assert speaker.chat_speaker(True, None) == "unknown"   # ID on, no proof
    assert speaker.chat_speaker(True, "made-up") == "unknown"
    t = speaker.issue_token({"speaker": "katie"})
    assert speaker.chat_speaker(True, t) == "katie"


def test_statussite_payload_carries_speaker(client, monkeypatch):
    enroll(client, "katie", 220)
    tok = transcribe(client, tone(220)).json()["voice_token"]
    sent = []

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
    r = client.post("/api/chat", json={"text": "turn on the porch light", "input": "voice",
                                       "voice_token": tok})
    assert r.status_code == 200
    assert sent[0]["speaker"] == "katie" and sent[0]["input"] == "voice"
    # A forged / replayed token can't claim anyone.
    client.post("/api/chat", json={"text": "again", "input": "voice", "voice_token": tok})
    assert sent[1]["speaker"] == "unknown"
    client.post("/api/chat", json={"text": "typed", "voice_token": tok})
    assert "speaker" not in sent[2]


def test_status_site_surface_and_record():
    import types

    ss = importlib.import_module("status_site.server")
    cfg = types.SimpleNamespace(page_url=lambda page="": f"http://status.local/?p={page}")
    doc = ss.render_chat_surface(cfg, text="lights off", prior=[], voice=True, speaker="katie")
    assert "speaker: katie" in doc and "(Speaker: Katie, identified by voice.)" in doc
    doc = ss.render_chat_surface(cfg, text="lights off", prior=[], voice=True, speaker="unknown")
    assert "unrecognized voice" in doc
    assert "speaker:" not in ss.render_chat_surface(cfg, text="x", prior=[], voice=True)
    assert ss.chat_speaker("Katie") == "katie"
    assert ss.chat_speaker("<script>") is None
    shim = importlib.import_module("status_site.sources.chat_shim")
    out = shim.translate_send_body({"text": "x", "input": "voice", "speaker": "katie"})
    assert out["speaker"] == "katie"
    assert "speaker" not in shim.translate_send_body({"text": "x", "speaker": "katie"})


# ─── conversation mode: one message stitched from several clips ──────────

def test_chat_voice_multi_combines_and_inherits(env, monkeypatch):
    monkeypatch.setattr(speaker, "_recent", [])
    monkeypatch.setattr(speaker, "enrolled", lambda: {"jason": {}, "katie": {}})
    tok = lambda who, clip: speaker.issue_token({"speaker": who, "clip_id": clip})  # noqa: E731
    # Two clips of one utterance, both Jason → Jason.
    a, b = tok("jason", "c1"), tok("jason", "c2")
    assert speaker.chat_voice_multi(True, [{"token": a}, {"token": b}]) == ("jason", "c1")
    # Jason + a too-short clip → still Jason; + an unmatched clip → probably Jason.
    a, b = tok("jason", "c3"), tok("short", "c4")
    assert speaker.chat_voice_multi(True, [{"token": a}, {"token": b}])[0] == "jason"
    a, b = tok("jason", "c5"), tok("unknown", "c6")
    assert speaker.chat_voice_multi(True, [{"token": a}, {"token": b}])[0] == "probably:jason"
    # Two enrolled voices in one message: no single name.
    a, b = tok("jason", "c7"), tok("katie", "c8")
    assert speaker.chat_voice_multi(True, [{"token": a}, {"token": b}])[0] == "unknown"
    # Inheritance: a short clip right after a confident Jason clip (already sent).
    tok("jason", "c9")
    s = tok("short", "c10")
    assert speaker.chat_voice_multi(True, [{"token": s, "inherit": "c9"}]) == ("probably:jason", "c10")
    # …refused when another voice came in between,
    tok("jason", "c11")
    tok("katie", "c12")
    s = tok("short", "c13")
    assert speaker.chat_voice_multi(True, [{"token": s, "inherit": "c11"}])[0] == "short"
    # …when the claimed source wasn't a confident enrolled verdict,
    tok("unknown", "c14")
    s = tok("short", "c15")
    assert speaker.chat_voice_multi(True, [{"token": s, "inherit": "c14"}])[0] == "short"
    # …or it's too old (server clock).
    tok("jason", "c16")
    real = speaker.time.time
    monkeypatch.setattr(speaker.time, "time", lambda: real() + speaker.INHERIT_S + 5)
    s = tok("short", "c17")
    assert speaker.chat_voice_multi(True, [{"token": s, "inherit": "c16"}])[0] == "short"
    # Not voice → nothing; a forged token → unknown.
    assert speaker.chat_voice_multi(False, [{"token": "x"}]) == (None, None)
    assert speaker.chat_voice_multi(True, [{"token": "forged"}, {"token": "x"}])[0] == "unknown"


def test_chat_post_voice_tokens_reach_the_row(env, monkeypatch):
    import asyncio

    class Req:
        headers = {"content-type": "application/json"}

        async def json(self):
            return {"text": "Thanks.", "input": "voice",
                    "voice_tokens": [{"token": "t1", "inherit": "c0"}, {"bad": 1}]}

    async def go():   # same task as _chat_post: the ContextVar is visible after the await
        out = await main._parse_chat_post(Req())
        return out, main._VOICE_TOKENS.get()

    out, toks = asyncio.run(go())
    assert out[0] == "Thanks." and out[4] is True
    assert toks == [{"token": "t1", "inherit": "c0"}]
