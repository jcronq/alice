"""alice-console speakable rewrite (backend/speakable.py + /api/voice/speakable).

The model backend is always a fake here: no network, no live LLM load.
"""
from __future__ import annotations

import asyncio
import importlib
import json
import sys
from pathlib import Path

import pytest

_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))

try:
    from fastapi.testclient import TestClient
    main = importlib.import_module("backend.main")
    voice = importlib.import_module("backend.voice")
    sp = importlib.import_module("backend.speakable")
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)


CHECKLIST = "Status:\n✅ Deploy to Bazzite\n✅ Hash check\n⏳ aimax1 deploy\n⬜ Write the vault note"
TABLE = "| Room | Temp | Humidity |\n|---|---|---|\n| Office | 21°C | 40% |\n| Gym | 18°C | 55% |"
BULLETS = "Here's the plan:\n- Pull the branch\n- Run the tests\n- Merge it"
PROSE = "The lights are off. I turned on the porch light too, since it's getting dark."
URL_CODE = ("PR is up at https://github.com/jcronq/alice/pull/1021 — run `pytest -q tests/` "
            "and check ~/alice/src/foo.py.\n```py\nx = 1\n```")


class FakeModel:
    """Streams a canned rewrite in small deltas; records every call."""

    def __init__(self, reply="Two things are done: the deploy and the hash check.\nStill in progress: the aimax1 deploy.",
                 delay=0.0, fail=None, chunk=7):
        self.reply, self.delay, self.fail, self.chunk = reply, delay, fail, chunk
        self.calls: list[str] = []

    async def __call__(self, text):
        self.calls.append(text)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise self.fail
        for i in range(0, len(self.reply), self.chunk):
            yield self.reply[i:i + self.chunk]


def run(text, backend, **kw):
    async def go():
        res = sp.Result()
        out = [s async for s in sp.stream(text, res, backend=backend, **kw)]
        return out, res
    return asyncio.run(go())


@pytest.fixture(autouse=True)
def fresh_cache():
    sp._cache.clear()
    yield
    sp._cache.clear()


# ─── fast path ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("text", [CHECKLIST, TABLE, BULLETS, URL_CODE, "**Done.**", "It's 21°C.",
                                  "Took 340 ms.", "See src/foo.py for it.", "## Heading\nbody", "> quoted"])
def test_needs_rewrite_for_screen_text(text):
    assert sp.needs_rewrite(text)


@pytest.mark.parametrize("text", [PROSE, "Ok, done.", "Lights off in the office, Jason. Anything else?",
                                  "It's 10:30 and the dryer has 12 minutes left."])
def test_plain_prose_is_fast_path(text):
    assert not sp.needs_rewrite(text)


def test_fast_path_never_calls_model():
    m = FakeModel()
    out, res = run(PROSE, m)
    assert m.calls == [] and res.source == "fast"
    assert out == ["The lights are off.", "I turned on the porch light too, since it's getting dark."]


# ─── model path ──────────────────────────────────────────────────────────

def test_model_rewrite_streams_sentences():
    m = FakeModel()
    out, res = run(CHECKLIST, m)
    assert m.calls == [CHECKLIST]
    assert res.source == "model" and res.first_ms is not None
    assert out == ["Two things are done: the deploy and the hash check.", "Still in progress: the aimax1 deploy."]


def test_first_sentence_arrives_before_stream_ends():
    """TTS can start on sentence one while the model is still writing."""

    async def slow_tail(text):
        yield "Two things are done. "
        await asyncio.sleep(0.3)
        yield "Still in progress: the aimax1 deploy."

    async def go():
        import time
        t0 = time.perf_counter()
        seen = []
        async for s in sp.stream(CHECKLIST, sp.Result(), backend=slow_tail):
            seen.append((s, time.perf_counter() - t0))
        return seen
    seen = asyncio.run(go())
    assert [s for s, _ in seen] == ["Two things are done.", "Still in progress: the aimax1 deploy."]
    assert seen[0][1] < 0.2 <= seen[1][1]


def test_short_first_sentence_is_joined():
    m = FakeModel(reply="Ok. The deploy is done. Tests pass.")
    out, _ = run(CHECKLIST, m)
    assert out == ["Ok. The deploy is done.", "Tests pass."]


def test_model_markup_is_scrubbed():
    m = FakeModel(reply="- **Done:** the deploy ✅\n- Tests pass.")
    out, _ = run(CHECKLIST, m)
    assert out == ["Done: the deploy", "Tests pass."]


def test_cached_by_text_no_second_call():
    m = FakeModel()
    first, _ = run(TABLE, m)
    again, res = run(TABLE, m)
    assert len(m.calls) == 1 and res.source == "cache" and again == first


# ─── fallback ────────────────────────────────────────────────────────────

def test_timeout_falls_back_to_cleanup():
    m = FakeModel(delay=1.0)
    out, res = run(CHECKLIST, m, first_timeout=0.05)
    assert res.source == "fallback" and res.error == "timeout"
    assert out == ["Status. Done: Deploy to Bazzite.", "Done: Hash check.",
                   "In progress: aimax1 deploy.", "Not started: Write the vault note."]
    assert res.first_ms < 500


def test_error_falls_back_and_is_not_cached():
    m = FakeModel(fail=RuntimeError("HTTP 529"))
    out, res = run(BULLETS, m)
    assert res.source == "fallback" and "529" in res.error
    assert out == ["Here's the plan.", "Pull the branch.", "Run the tests.", "Merge it."]
    good = FakeModel(reply="The plan: pull the branch, run the tests, and merge it.")
    out2, res2 = run(BULLETS, good)
    assert res2.source == "model" and good.calls


def test_no_backend_uses_cleanup():
    out, res = run(TABLE, None)
    assert res.source == "fallback"
    assert out == ["Office: Temp 21 degrees C, Humidity 40 percent.",
                   "Gym: Temp 18 degrees C, Humidity 55 percent."]


def test_cleanup_url_path_code():
    out = sp.fallback_sentences(URL_CODE)
    said = " ".join(out)
    for bad in ("http", "github.com", "~/", "foo.py", "pytest", "x = 1", "`", "—"):
        assert bad not in said
    assert "the link on screen" in said and said.endswith("The code is on screen.")


def test_cleanup_output_is_fast_path():
    """Cleanup output fed back (e.g. through /speak) is left alone."""
    for fx in (CHECKLIST, TABLE, BULLETS, URL_CODE):
        assert not sp.needs_rewrite(sp.cleanup(fx)), fx


# ─── credentials ─────────────────────────────────────────────────────────

def test_auth_from_env_file(tmp_path, monkeypatch):
    env = tmp_path / "alice.env"
    env.write_text('# c\nCLAUDE_CODE_OAUTH_TOKEN="sk-ant-oat01-abc"\n')
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setenv("ALICE_CONSOLE_ENV_FILE", str(env))
    h = sp.auth_headers()
    assert h == {"authorization": "Bearer sk-ant-oat01-abc", "anthropic-beta": "oauth-2025-04-20"}
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-k")
    assert sp.auth_headers() == {"x-api-key": "sk-ant-api03-k"}


def test_real_backend_only_with_real_voice():
    assert sp.active_backend("fake") is None
    assert sp.active_backend("local") is sp.anthropic_backend


# ─── routes ──────────────────────────────────────────────────────────────

class RecordingTTS:
    def __init__(self):
        self.calls: list[str] = []

    def synth(self, text: str) -> bytes:
        self.calls.append(text)
        return voice.wav_bytes([0.0] * 160, 16000)


@pytest.fixture
def client(monkeypatch):
    tts = RecordingTTS()
    monkeypatch.setattr(voice, "VOICE_BACKEND", "fake")
    monkeypatch.setattr(voice, "_ENGINES", {"stt": object(), "tts": tts})
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    try:
        with TestClient(main.app) as c:
            c.tts = tts
            yield c
    finally:
        main.app.dependency_overrides.clear()


def _lines(r):
    return [json.loads(ln) for ln in r.text.splitlines() if ln.strip()]


def test_speakable_route_streams_model_sentences(client, monkeypatch):
    m = FakeModel()
    monkeypatch.setattr(sp, "_backend", m)
    r = client.post("/api/voice/speakable", json={"text": CHECKLIST, "id": "m1"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/x-ndjson")
    rows = _lines(r)
    assert [x["text"] for x in rows[:-1]] == ["Two things are done: the deploy and the hash check.",
                                              "Still in progress: the aimax1 deploy."]
    assert rows[-1]["done"] and rows[-1]["source"] == "model" and rows[-1]["sentences"] == 2


def test_speakable_route_fast_path(client, monkeypatch):
    m = FakeModel()
    monkeypatch.setattr(sp, "_backend", m)
    rows = _lines(client.post("/api/voice/speakable", json={"text": PROSE}))
    assert rows[-1]["source"] == "fast" and m.calls == []


def test_speakable_route_fake_voice_never_calls_api(client):
    # _backend is the real anthropic one; fake voice must not use it.
    assert sp._backend is sp.anthropic_backend
    rows = _lines(client.post("/api/voice/speakable", json={"text": TABLE}))
    assert rows[-1]["source"] == "fallback"
    assert rows[0]["text"].startswith("Office: Temp 21 degrees C")


def test_speakable_route_bad_body(client):
    assert client.post("/api/voice/speakable", content=b"nope",
                       headers={"content-type": "application/json"}).status_code == 400
    assert _lines(client.post("/api/voice/speakable", json={"text": ""}))[-1]["sentences"] == 0


def test_speak_cleans_draft_chunks(client):
    r = client.post("/api/voice/speak", json={"text": "✅ Deploy done\n⏳ Tests running"})
    assert r.status_code == 200
    said = client.tts.calls[-1]
    assert "✅" not in said and "⏳" not in said
    assert "Done: Deploy done." in said and "In progress: Tests running." in said


def test_speak_leaves_plain_prose_alone(client):
    client.post("/api/voice/speak", json={"text": PROSE})
    assert client.tts.calls[-1] == PROSE


# ─── streamed-reply blocks: context hint ─────────────────────────────────

class ContextModel(FakeModel):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.contexts: list[str] = []

    async def __call__(self, text, context=""):
        self.contexts.append(context)
        async for d in super().__call__(text):
            yield d


def test_context_reaches_model_and_keys_cache():
    m = ContextModel()
    run(CHECKLIST, m, context="Here's where things stand.")
    run(CHECKLIST, m, context="Here's where things stand.")
    run(CHECKLIST, m, context="Something else.")
    assert m.contexts == ["Here's where things stand.", "Something else."]


def test_speakable_route_passes_context(client, monkeypatch):
    m = ContextModel()
    monkeypatch.setattr(sp, "_backend", m)
    rows = _lines(client.post("/api/voice/speakable", json={"text": BULLETS, "context": "The plan."}))
    assert rows[-1]["source"] == "model" and m.contexts == ["The plan."]
