"""Voice clip log (backend/clips.py): every /transcribe clip kept, mode 600,
behind the session, capped, outcome-tracked, delete-all."""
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
    clips = importlib.import_module("backend.clips")
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)


@pytest.fixture
def env(monkeypatch, tmp_path):
    d = tmp_path / "clips"
    monkeypatch.setenv("ALICE_CONSOLE_VOICE_CLIPS_DIR", str(d))
    monkeypatch.setattr(clips, "CLIPS_DIR", d)
    monkeypatch.setattr(voice, "VOICE_BACKEND", "fake")
    monkeypatch.setattr(voice, "_ENGINES", {"stt": voice.FakeSTT(), "tts": voice.FakeTTS()})
    return d


@pytest.fixture
def client(env):
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    try:
        with TestClient(main.app) as c:
            yield c
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)


WAV = voice.wav_bytes([0.1, -0.1] * 4000, 16000)


def test_clip_routes_require_session(env):
    with TestClient(main.app) as c:
        assert c.get("/api/voice/clips").status_code == 401
        assert c.delete("/api/voice/clips").status_code == 401
        assert c.post("/api/voice/clips/x/outcome", json={"outcome": "sent"}).status_code == 401


def test_transcribe_keeps_clip_with_meta_mode_600(client, env):
    meta = {"mode": "conv", "speech_ms": 1500, "preroll_ms": 500, "trail_ms": 300, "cut": "vad",
            "evil": "<x>", "total_ms": "nope"}
    r = client.post("/api/voice/transcribe", files={"audio": ("voice.wav", WAV, "audio/wav")},
                    data={"meta": json.dumps(meta)})
    j = r.json()
    cid = j["clip_id"]
    assert clips.ID_RE.match(cid)
    wav = next(env.glob(f"*/{cid}.wav"))
    rec = json.loads(wav.with_suffix(".json").read_text())
    assert wav.read_bytes() == WAV
    assert rec["text"] == j["text"] and rec["mode"] == "conv" and rec["speech_ms"] == 1500
    assert "evil" not in rec and "total_ms" not in rec
    for f in (wav, wav.with_suffix(".json")):
        assert stat.S_IMODE(f.stat().st_mode) == 0o600
    assert stat.S_IMODE(env.stat().st_mode) == 0o700
    assert stat.S_IMODE(wav.parent.stat().st_mode) == 0o700


def test_outcome_recorded(client, env):
    cid = client.post("/api/voice/transcribe", files={"audio": ("v.wav", WAV, "audio/wav")}).json()["clip_id"]
    assert client.post(f"/api/voice/clips/{cid}/outcome", json={"outcome": "held", "reason": "short"}).status_code == 200
    assert client.post(f"/api/voice/clips/{cid}/outcome", json={"outcome": "tap-sent"}).status_code == 200
    rec = json.loads(next(env.glob(f"*/{cid}.json")).read_text())
    assert rec["outcome"] == "tap-sent" and [o["outcome"] for o in rec["outcomes"]] == ["held", "tap-sent"]
    assert client.post(f"/api/voice/clips/{cid}/outcome", json={"outcome": "bogus"}).status_code == 404
    assert client.post("/api/voice/clips/../../x/outcome", json={"outcome": "sent"}).status_code == 404


def test_stats_and_delete_all(client, env):
    for _ in range(3):
        client.post("/api/voice/transcribe", files={"audio": ("v.wav", WAV, "audio/wav")})
    s = client.get("/api/voice/clips").json()
    assert s["count"] == 3 and s["bytes"] > 3 * len(WAV) and s["cap_bytes"] == 2 * 1024 ** 3
    assert "text" not in json.dumps(s)  # counts only
    assert client.delete("/api/voice/clips").json()["deleted"] == 3
    assert client.get("/api/voice/clips").json()["count"] == 0


def test_cap_drops_oldest_first(env):
    ids = [clips.save(WAV, {"text": str(i)}) for i in range(4)]
    clips._enforce_cap(cap=2 * (len(WAV) + 200))
    left = sorted(p.stem for p in env.glob("*/*.wav"))
    assert left == sorted(ids)[-2:]


def test_fake_backend_keeps_nothing_by_default(monkeypatch, tmp_path):
    monkeypatch.delenv("ALICE_CONSOLE_VOICE_CLIPS_DIR", raising=False)
    monkeypatch.setattr(voice, "VOICE_BACKEND", "fake")
    assert voice._clips_on() is False
    monkeypatch.setattr(voice, "VOICE_BACKEND", "local")
    assert voice._clips_on() is True


def test_the_routes_of_the_clip_log():
    """Each is about the caller's own folder: test_alice_console_isolation_data.py."""
    flat = []
    for r in main.app.routes:
        ctx = getattr(r, "effective_route_contexts", None)
        flat.extend(ctx() if callable(ctx) else [r])
    clip_routes = {(getattr(r, "path", ""), tuple(sorted(getattr(r, "methods", []) or [])))
                   for r in flat if (getattr(r, "path", "") or "").startswith("/api/voice/clips")}
    assert clip_routes == {("/api/voice/clips", ("GET",)), ("/api/voice/clips", ("DELETE",)),
                           ("/api/voice/clips/list", ("GET",)), ("/api/voice/clips/{clip_id}/audio", ("GET",)),
                           ("/api/voice/clips/{clip_id}", ("DELETE",)),
                           ("/api/voice/clips/{clip_id}/outcome", ("POST",)),
                           ("/api/voice/clips/{clip_id}/speaker", ("POST",))}  # relabel: takes a name, serves nothing


def test_a_route_that_doesnt_know_whose_reaches_nobodys(env):
    """Wired without main's _whose_recordings it must not end in the owner's folder."""
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(clips.router)
    clips.save(WAV, {"text": "x"})
    c = TestClient(app)
    assert {c.get(p).status_code for p in ("/api/voice/clips", "/api/voice/clips/list")} == {403}
    assert c.delete("/api/voice/clips").status_code == 403 and clips.stats()["count"] == 1
    for of in ("../clips", "", "a/b", "Sam"):
        if of:
            with pytest.raises(ValueError):
                clips.folder(of)
