"""alice-voice-gpu: the separation service (apps/alice-console/gpu_voice/server.py)
and the console's client (backend/gpu_voice.py).

No GPU, no model: the server runs a fake worker process that speaks the
same stdin/stdout protocol, and the client talks to a fake service via
httpx.MockTransport.
"""
from __future__ import annotations

import base64
import importlib
import importlib.util
import io
import json
import sys
import textwrap
import wave
from pathlib import Path

import pytest

_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))

try:
    import httpx
    from fastapi.testclient import TestClient

    gv = importlib.import_module("backend.gpu_voice")
    _spec = importlib.util.spec_from_file_location("alice_voice_gpu_server",
                                                   _CONSOLE_DIR / "gpu_voice" / "server.py")
    server = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(server)
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)

TOKEN = "t" * 43


def wav(seconds: float = 0.1, sr: int = 8000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(b"\0\0" * int(seconds * sr))
    return buf.getvalue()


# ─── server, with a fake worker process ─────────────────────────────────

FAKE_WORKER = textwrap.dedent("""
    import base64, io, json, os, sys, wave
    def wav():
        b = io.BytesIO()
        with wave.open(b, "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000); w.writeframes(b"\\0\\0" * 80)
        return base64.b64encode(b.getvalue()).decode()
    with open(os.environ["FAKE_LOG"], "a") as f:
        f.write(json.dumps({"argv": sys.argv[1:], "gpu": os.environ.get("CUDA_VISIBLE_DEVICES")}) + "\\n")
    print(json.dumps({"ready": True, "sr": 8000, "load_s": 0.01}), flush=True)
    for line in sys.stdin:
        req = json.loads(line)
        if os.environ.get("FAKE_OOM"):
            print(json.dumps({"error": "OutOfMemoryError: x", "oom": True}), flush=True)
        elif req.get("op") == "emotion":
            segs = req.get("segments") or [[0, 1]]
            print(json.dumps({"done": True, "sr": 16000, "gen_s": 0.003, "scores":
                [None if b - a < 0.4 else {"a": 0.6, "v": 0.3, "d": 0.5} for a, b in segs]}), flush=True)
        elif req.get("op") == "laughter":
            print(json.dumps({"done": True, "sr": 16000, "gen_s": 0.004, "laughter": {
                "spans": [{"s": 1.0, "e": 2.5, "p": 0.41, "kind": {"giggle": 0.3, "belly": 0.05}}],
                "max_p": 0.41, "speech_p": 0.2, "windows": 5}}), flush=True)
        else:
            print(json.dumps({"done": True, "sr": 8000, "gen_s": 0.002, "stems": [wav(), wav()]}), flush=True)
""")


@pytest.fixture
def srv(monkeypatch, tmp_path):
    tok = tmp_path / "token"
    tok.write_text(TOKEN + "\n")
    tok.chmod(0o600)
    worker = tmp_path / "fake_worker.py"
    worker.write_text(FAKE_WORKER)
    log = tmp_path / "spawns.jsonl"
    log.touch()
    monkeypatch.setenv("FAKE_LOG", str(log))
    monkeypatch.setattr(server, "TOKEN_FILE", tok)
    monkeypatch.setattr(server, "_TOKEN", None)
    monkeypatch.setattr(server, "WORKER", worker)
    monkeypatch.setattr(server, "PYTHON", sys.executable)
    monkeypatch.setattr(server, "gpu_free_mb", lambda gpu=server.GPU: 6000)
    monkeypatch.setattr(server, "proc_vram_mb", lambda pid: 1376)
    monkeypatch.setattr(server, "SEP", server.Worker("sepformer", 2000))
    monkeypatch.setattr(server, "SER", server.Worker("ser", 2500))
    monkeypatch.setattr(server, "EVENTS", server.Worker("events", 1500))
    with TestClient(server.app) as c:
        c.spawns = lambda: [json.loads(x) for x in log.read_text().splitlines()]
        yield c


AUTH = {"Authorization": f"Bearer {TOKEN}"}


def test_every_route_needs_the_token(srv):
    assert srv.get("/health").status_code == 401
    assert srv.get("/health", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert srv.post("/separate", files={"audio": ("a.wav", wav())}).status_code == 401
    assert srv.spawns() == []  # nothing loaded for an unauthenticated caller


def test_health_before_and_after_lazy_load(srv):
    h = srv.get("/health", headers=AUTH).json()
    assert h["ok"] and h["loaded"] == {} and h["jobs_running"] == 0 and h["free_mb"] == 6000
    assert srv.spawns() == []  # lazy: health doesn't load the model

    r = srv.post("/separate", headers=AUTH, files={"audio": ("a.wav", wav(2.0))})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["sr"] == 8000 and j["cold"] is True and j["duration_s"] == 2.0
    assert [base64.b64decode(s)[:4] for s in j["stems"]] == [b"RIFF", b"RIFF"]

    r2 = srv.post("/separate", headers=AUTH, files={"audio": ("a.wav", wav(2.0))})
    assert r2.json()["cold"] is False
    assert srv.spawns() == [{"argv": ["sepformer"], "gpu": server.GPU}]  # one process, reused

    h = srv.get("/health", headers=AUTH).json()
    assert h["loaded"]["separate"]["vram_mb"] == 1376


def test_unloads_after_idle_and_reloads_on_demand(srv, monkeypatch):
    srv.post("/separate", headers=AUTH, files={"audio": ("a.wav", wav())})
    assert server.SEP.alive
    monkeypatch.setattr(server, "IDLE_S", 0.0)
    srv.portal.call(server.SEP.reap_if_idle)
    assert not server.SEP.alive
    assert srv.get("/health", headers=AUTH).json()["loaded"] == {}
    assert srv.post("/separate", headers=AUTH, files={"audio": ("a.wav", wav())}).json()["cold"]
    assert len(srv.spawns()) == 2


def test_busy_when_vram_short(srv, monkeypatch):
    monkeypatch.setattr(server, "gpu_free_mb", lambda gpu=server.GPU: 900)
    r = srv.post("/separate", headers=AUTH, files={"audio": ("a.wav", wav())})
    assert r.status_code == 503 and r.json()["detail"].startswith("busy")
    assert srv.spawns() == []  # never started a model on a full card


def test_oom_mid_job_is_busy(srv, monkeypatch):
    monkeypatch.setenv("FAKE_OOM", "1")
    r = srv.post("/separate", headers=AUTH, files={"audio": ("a.wav", wav())})
    assert r.status_code == 503 and "out of memory" in r.json()["detail"]


def test_rejects_bad_and_long_clips(srv):
    assert srv.post("/separate", headers=AUTH, files={"audio": ("a.wav", b"not audio")}).status_code == 400
    long = wav(server.MAX_AUDIO_S + 1)
    assert srv.post("/separate", headers=AUTH, files={"audio": ("a.wav", long)}).status_code == 413
    assert srv.spawns() == []


def test_emotion_per_segment_own_worker(srv):
    assert srv.post("/emotion", files={"audio": ("a.wav", wav())}).status_code == 401
    r = srv.post("/emotion", headers=AUTH, files={"audio": ("a.wav", wav(3.0, 16000))},
                 data={"segments": json.dumps([[0, 1.5], [1.5, 1.7]])})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["scores"] == [{"a": 0.6, "v": 0.3, "d": 0.5}, None] and j["cold"] is True
    assert "audeering" in j["model"]
    assert srv.spawns() == [{"argv": ["ser"], "gpu": server.GPU}]   # not the separation model
    h = srv.get("/health", headers=AUTH).json()
    assert set(h["loaded"]) == {"emotion"} and h["endpoints"] == ["separate", "emotion", "laughter"]
    assert h["need_mb"]["emotion"] == 2500
    bad = srv.post("/emotion", headers=AUTH, files={"audio": ("a.wav", wav())}, data={"segments": "x"})
    assert bad.status_code == 400
    assert srv.post("/emotion", headers=AUTH, files={"audio": ("a.wav", wav(31, 8000))}).status_code == 413


def test_client_emotion(cfg):
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/emotion" and b'name="segments"' in req.content
        return httpx.Response(200, json={"scores": [{"a": 0.7, "v": 0.2, "d": 0.6}, None]})
    out = gv.emotion(wav(), [(0, 1), (1, 1.1)], transport=httpx.MockTransport(handler))
    assert out == [{"a": 0.7, "v": 0.2, "d": 0.6}, None]
    with pytest.raises(gv.GpuVoiceUnavailable):   # count mismatch
        gv.emotion(wav(), [(0, 1)], transport=httpx.MockTransport(handler))
    with pytest.raises(gv.GpuVoiceUnavailable) as e:
        gv.emotion(wav(), transport=fake_service(503))
    assert e.value.busy


def test_loose_token_file_refused(tmp_path):
    p = tmp_path / "token"
    p.write_text(TOKEN)
    p.chmod(0o644)
    with pytest.raises(SystemExit, match="600"):
        server.read_token(p)


# ─── console client, against a fake service ─────────────────────────────


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    tok = tmp_path / "gpu-voice.token"
    tok.write_text(TOKEN + "\n")
    tok.chmod(0o600)
    monkeypatch.setenv("ALICE_CONSOLE_GPU_VOICE_URL", "http://10.200.0.2:8790/")
    monkeypatch.setenv("ALICE_CONSOLE_GPU_VOICE_TOKEN_FILE", str(tok))
    return tok


def fake_service(status: int = 200, body: dict | None = None, seen: list | None = None):
    def handler(req: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(req)
        if req.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401, json={"detail": "unauthorized"})
        if req.url.path == "/health":
            return httpx.Response(200, json={"ok": True, "gpu": 0, "free_mb": 6000})
        if status != 200:
            return httpx.Response(status, json={"detail": "busy: gpu 0 has 900 MB free"})
        stems = [base64.b64encode(wav()).decode()] * 2
        return httpx.Response(200, json=body if body is not None else {"sr": 8000, "stems": stems})
    return httpx.MockTransport(handler)


def test_client_separate_returns_two_wavs(cfg):
    seen: list = []
    stems = gv.separate(wav(2.0), transport=fake_service(seen=seen))
    assert len(stems) == 2 and all(s[:4] == b"RIFF" for s in stems)
    (req,) = seen
    assert str(req.url) == "http://10.200.0.2:8790/separate"
    assert b'name="audio"' in req.content


def test_client_health_reports_rtt(cfg):
    h = gv.health(transport=fake_service())
    assert h["ok"] and isinstance(h["rtt_ms"], float)


def test_client_busy_is_flagged(cfg):
    with pytest.raises(gv.GpuVoiceUnavailable) as e:
        gv.separate(wav(), transport=fake_service(503))
    assert e.value.busy


@pytest.mark.parametrize("body", [{"sr": 8000}, {"stems": ["!!"]},
                                  {"stems": [base64.b64encode(b"junk").decode()] * 2}])
def test_client_bad_reply(cfg, body):
    with pytest.raises(gv.GpuVoiceUnavailable) as e:
        gv.separate(wav(), transport=fake_service(body=body))
    assert not e.value.busy


def test_client_unreachable(cfg):
    def down(req):
        raise httpx.ConnectError("no route", request=req)
    with pytest.raises(gv.GpuVoiceUnavailable, match="unreachable"):
        gv.separate(wav(), transport=httpx.MockTransport(down))


def test_client_off_when_unconfigured(monkeypatch):
    monkeypatch.delenv("ALICE_CONSOLE_GPU_VOICE_URL", raising=False)
    assert not gv.configured()
    with pytest.raises(gv.GpuVoiceUnavailable, match="not configured"):
        gv.separate(wav())


def test_client_refuses_loose_token(cfg):
    cfg.chmod(0o644)
    with pytest.raises(gv.GpuVoiceUnavailable, match="600"):
        gv.health(transport=fake_service())


def test_client_wrong_token_is_not_busy(cfg):
    cfg.write_text("wrong")
    with pytest.raises(gv.GpuVoiceUnavailable, match="401") as e:
        gv.separate(wav(), transport=fake_service())
    assert not e.value.busy


# ─── laughter (AST on the GPU box) ───────────────────────────────────────

def test_laughter_own_worker(srv):
    assert srv.post("/laughter", files={"audio": ("a.wav", wav())}).status_code == 401
    r = srv.post("/laughter", headers=AUTH, files={"audio": ("a.wav", wav(3.0, 16000))})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["spans"] == [{"s": 1.0, "e": 2.5, "p": 0.41, "kind": {"giggle": 0.3, "belly": 0.05}}]
    assert j["max_p"] == 0.41 and j["cold"] is True and "ast" in j["model"]
    assert srv.spawns() == [{"argv": ["events"], "gpu": server.GPU}]
    h = srv.get("/health", headers=AUTH).json()
    assert set(h["loaded"]) == {"laughter"} and h["need_mb"]["laughter"] == 1500
    assert srv.post("/laughter", headers=AUTH, files={"audio": ("a.wav", wav(31, 8000))}).status_code == 413
    assert srv.post("/laughter", headers=AUTH, files={"audio": ("a.wav", b"nope")}).status_code == 400


def test_client_laughter(cfg):
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/laughter"
        return httpx.Response(200, json={"spans": [
            {"s": 0.5, "e": 1.5, "p": 0.3, "kind": {"snicker": 0.2, "bogus": 9}},
            {"s": 2, "e": 1, "p": 0.5},            # backwards: dropped
            {"s": 0, "e": 1, "p": "x"},            # junk: dropped
            {"s": 3, "e": 4, "p": 0.9}]})
    out = gv.laughter(wav(), transport=httpx.MockTransport(handler))
    assert out == [{"s": 0.5, "e": 1.5, "p": 0.3, "kind": {"snicker": 0.2}},
                   {"s": 3.0, "e": 4.0, "p": 0.9, "kind": {}}]
    with pytest.raises(gv.GpuVoiceUnavailable):
        gv.laughter(wav(), transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"x": 1})))
    with pytest.raises(gv.GpuVoiceUnavailable) as e:
        gv.laughter(wav(), transport=fake_service(503))
    assert e.value.busy


def test_worker_merges_laugh_windows_into_spans():
    """worker.py's span merge (pure; importing it has no fd side effects)."""
    spec = importlib.util.spec_from_file_location("alice_voice_gpu_worker", _CONSOLE_DIR / "gpu_voice" / "worker.py")
    w = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(w)
    assert w._OUT is sys.stdout
    wins = [(0.0, 1.0), (0.5, 1.5), (1.0, 2.0), (1.5, 2.5), (2.0, 3.0), (2.5, 3.5)]
    best = [0.05, 0.2, 0.4, 0.1, 0.16, 0.02]
    lp = [[b, b / 2] for b in best]
    spans = w.laugh_spans(wins, best, lp, ["", "giggle"], 0.15)
    assert spans == [{"s": 0.5, "e": 3.0, "p": 0.4, "kind": {"giggle": 0.2}}]   # touching windows merge
    best = [0.2, 0.0, 0.0, 0.0, 0.0, 0.3]
    spans = w.laugh_spans(wins, best, [[b, b] for b in best], ["", "belly"], 0.15)
    assert [(x["s"], x["e"], x["p"]) for x in spans] == [(0.0, 1.0, 0.2), (2.5, 3.5, 0.3)]
    assert w.laugh_spans(wins, [0.0] * 6, [[0, 0]] * 6, ["", "giggle"], 0.15) == []
    assert set(w.ENGINES) == {"sepformer", "ser", "events"}
