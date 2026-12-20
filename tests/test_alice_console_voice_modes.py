"""Table mode (rules classifier) + transcript mode (sessions, cleanup) +
backend/local_llm.py. Fake model only (monkeypatched), never a live LLM."""
from __future__ import annotations

import asyncio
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
    import httpx

    main = importlib.import_module("backend.main")
    llm = importlib.import_module("backend.local_llm")
    table = importlib.import_module("backend.table_mode")
    tx = importlib.import_module("backend.transcripts")
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)


class FakeLLM:
    """Stands in for local_llm.chat: records calls, replies from a queue
    (a str, or an exception to raise)."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls: list[tuple[str, str]] = []

    async def __call__(self, system, user, *, max_tokens, timeout):
        self.calls.append((system, user))
        r = self.replies.pop(0) if self.replies else llm.LocalLLMUnavailable("no more replies")
        if isinstance(r, BaseException):
            raise r
        return r


@pytest.fixture
def txdir(monkeypatch, tmp_path):
    d = tmp_path / "transcripts"
    monkeypatch.setattr(tx, "DIR", d)
    return d


@pytest.fixture
def client(txdir):
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    try:
        with TestClient(main.app) as c:
            yield c
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)


# ─── local_llm ──────────────────────────────────────────────────────────

def test_parse_json_object_tolerates_fences_and_chatter():
    assert llm.parse_json_object('```json\n{"rules": true, "why": "a {brace}"}\n```') == {
        "rules": True, "why": "a {brace}"}
    assert llm.parse_json_object('Sure! {"a": 1} trailing') == {"a": 1}
    with pytest.raises(llm.LocalLLMUnavailable):
        llm.parse_json_object("no json here")


def test_pick_model_prefers_swift():
    assert llm.pick_model(["qwen4-35b-a3b-abliterated", "swift-qwen4-35b-a3b-q5"]) == "swift-qwen4-35b-a3b-q5"
    assert llm.pick_model(["only-one"]) == "only-one"
    assert llm.pick_model([]) == ""


def test_chat_unconfigured_raises():
    llm.configure("", "")
    with pytest.raises(llm.LocalLLMUnavailable):
        asyncio.run(llm.chat("s", "u", max_tokens=5, timeout=1))


def test_chat_against_fake_proxy(monkeypatch):
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "big"}, {"id": "swift-small"}]})
        body = json.loads(req.content)
        seen.update(body)
        seen["auth"] = req.headers.get("authorization")
        return httpx.Response(200, json={"choices": [{"message": {"content": "<think>x</think> hi"}}]})

    real = httpx.AsyncClient
    monkeypatch.setattr(llm.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    llm.configure("http://fake:4100/", "k1")
    try:
        assert asyncio.run(llm.chat("sys", "usr", max_tokens=7, timeout=2)) == "hi"
        assert seen["model"] == "swift-small" and seen["max_tokens"] == 7
        assert seen["chat_template_kwargs"] == {"enable_thinking": False}
        assert seen["auth"] == "Bearer k1"
    finally:
        llm.configure("", "")


def test_chat_http_error_becomes_unavailable(monkeypatch):
    real = httpx.AsyncClient
    monkeypatch.setattr(llm.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(lambda r: httpx.Response(503))))
    llm.configure("http://fake:4100", "")
    try:
        with pytest.raises(llm.LocalLLMUnavailable):
            asyncio.run(llm.chat("s", "u", max_tokens=5, timeout=1))
    finally:
        llm.configure("", "")


# ─── table mode ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("lines,game,want", [
    (["Jason: can I cast shield after I know it hits?"], "dnd5e", "weak"),
    (["Katie: is that even legal?"], "dnd5e", "strong"),
    (["Jason: how does overwatch work"], "w40k10", "strong"),
    (["Jason: I don't think you can use a stratagem twice"], "w40k10", "weak"),
    (["Katie: pass the chips", "Jason: I love this map"], "dnd5e", ""),
    (["Jason: whose turn is it"], "dnd5e", "weak"),
    (["Jason: nice roll"], "w40k10", ""),
    ([], "dnd5e", ""),
])
def test_rules_cue(lines, game, want):
    assert table.rules_cue(lines, game) == want


def test_classify_no_cue_never_calls_model(monkeypatch):
    fake = FakeLLM('{"rules": true}')
    monkeypatch.setattr(table._llm, "chat", fake)
    out = asyncio.run(table.classify(["Katie: pass the chips"], "dnd5e", "D&D 5e"))
    assert out == {"rules": False, "via": "prefilter", "cue": ""}
    assert fake.calls == []


def test_classify_cue_asks_model(monkeypatch):
    fake = FakeLLM('{"rules": false, "why": "banter"}', '{"rules": "yes", "why": "reaction timing"}')
    monkeypatch.setattr(table._llm, "chat", fake)
    lines = ["Jason: can I cast shield as a reaction?"]
    assert asyncio.run(table.classify(lines, "dnd5e", "D&D 5e"))["rules"] is False
    out = asyncio.run(table.classify(lines, "dnd5e", "D&D 5e"))
    assert out["rules"] is True and out["via"] == "llm" and out["why"] == "reaction timing"
    assert "D&D 5e" in fake.calls[0][1] and lines[0] in fake.calls[0][1]


def test_classify_model_down_falls_back_to_strong_cues_only(monkeypatch):
    monkeypatch.setattr(table._llm, "chat", FakeLLM(llm.LocalLLMUnavailable("down"), llm.LocalLLMUnavailable("down")))
    weak = asyncio.run(table.classify(["Jason: can I get advantage on that?"], "dnd5e", ""))
    strong = asyncio.run(table.classify(["Jason: is that allowed by the rules?"], "dnd5e", ""))
    assert (weak["rules"], weak["via"]) == (False, "heuristic")
    assert (strong["rules"], strong["via"]) == (True, "heuristic")


def test_classify_route(client, monkeypatch):
    monkeypatch.setattr(table._llm, "chat", FakeLLM('{"rules": true, "why": "x"}'))
    r = client.post("/api/voice/table/classify", json={
        "game": "w40k10", "game_label": "Warhammer 40k 10th ed",
        "lines": [{"speaker": "Jason", "text": "does lethal hits auto wound?"}, "junk", 3]})
    assert r.status_code == 200 and r.json()["rules"] is True
    assert client.post("/api/voice/table/classify", content="nope",
                       headers={"content-type": "application/json"}).status_code == 400


def test_voice_mode_routes_require_session(txdir):
    with TestClient(main.app) as c:
        assert c.post("/api/voice/table/classify", json={"lines": []}).status_code in (401, 303, 307)
        assert c.get("/api/voice/transcripts").status_code in (401, 303, 307)
        assert c.post("/api/voice/transcripts", json={}).status_code in (401, 303, 307)


# ─── transcripts ────────────────────────────────────────────────────────

GOOD = json.dumps({
    "clean": "**Jason:** We ship the table mode on Friday.\n\n**Katie:** I'll test it on my phone.",
    "notes": [{"kind": "decision", "text": "Ship Friday"}, {"kind": "action items", "text": "Katie tests on phone"},
              {"kind": "bogus", "text": "dropped"}],
    "summary": "Planning the table-mode release.",
})


def _lines(n0=0, n=2):
    sp = ["Jason", "Katie"]
    return [{"cid": f"c{i}", "at": "2026-12-20T15:00:00+00:00", "speaker": sp[i % 2],
             "text": f"uh so line number {i} about shipping the table mode on friday"} for i in range(n0, n0 + n)]


def test_session_lifecycle(client, monkeypatch, txdir):
    fake = FakeLLM(GOOD, '{"title": "Table mode release", "summary": "- Ship Friday\\n- Katie tests"}')
    monkeypatch.setattr(tx._llm, "chat", fake)
    doc = client.post("/api/voice/transcripts", json={}).json()
    sid = doc["id"]
    assert doc["status"] == "live" and doc["raw"] == []
    f = txdir / f"{sid}.json"
    assert stat.S_IMODE(f.stat().st_mode) == 0o600 and stat.S_IMODE(txdir.stat().st_mode) == 0o700

    r = client.post(f"/api/voice/transcripts/{sid}/lines", json={"lines": _lines()}).json()
    assert (r["added"], r["n"], r["cleaned"]) == (2, 2, 0)
    # A retried POST (same client ids) adds nothing.
    assert client.post(f"/api/voice/transcripts/{sid}/lines", json={"lines": _lines()}).json()["added"] == 0

    d = client.post(f"/api/voice/transcripts/{sid}/cleanup", json={}).json()
    assert len(d["chunks"]) == 1 and d["chunks"][0]["from"] == 0 and d["chunks"][0]["to"] == 2
    assert d["chunks"][0]["notes"] == [{"kind": "decision", "text": "Ship Friday"},
                                       {"kind": "action", "text": "Katie tests on phone"}]
    assert d["summary"] == "Planning the table-mode release."
    raw_before = d["raw"]

    client.post(f"/api/voice/transcripts/{sid}/lines", json={"lines": _lines(2, 1)})
    d = client.post(f"/api/voice/transcripts/{sid}/cleanup", json={"final": True}).json()
    # Final: the remaining line is cleaned (model ran out of replies → raw fallback),
    # then the wrap-up... which also has no reply left → rolling summary kept.
    assert d["status"] == "done" and d["ended"]
    assert d["raw"][:2] == raw_before and len(d["raw"]) == 3       # raw untouched, append-only
    assert d["chunks"][-1]["fallback"] is True and "line number 2" in d["chunks"][-1]["text"]
    assert d["summary"] == "Planning the table-mode release."
    lst = client.get("/api/voice/transcripts").json()["sessions"]
    assert [s["id"] for s in lst] == [sid] and lst[0]["lines"] == 3 and lst[0]["status"] == "done"

    md = client.get(f"/api/voice/transcripts/{sid}/markdown?download=1")
    assert md.status_code == 200 and "attachment" in md.headers["content-disposition"]
    text = md.text
    for want in ("## Summary", "### Decisions", "- Ship Friday", "## Transcript (cleaned)",
                 "## Raw transcript", "line number 0", "line number 2", "**Katie:**"):
        assert want in text, want


def test_final_pass_writes_title_and_summary(client, monkeypatch):
    monkeypatch.setattr(tx._llm, "chat", FakeLLM(GOOD, '{"title": "Release planning", "summary": "- Ship Friday"}'))
    sid = client.post("/api/voice/transcripts", json={}).json()["id"]
    client.post(f"/api/voice/transcripts/{sid}/lines", json={"lines": _lines()})
    d = client.post(f"/api/voice/transcripts/{sid}/cleanup", json={"final": True}).json()
    assert d["title"] == "Release planning" and d["summary"] == "- Ship Friday" and d["final"] is True


def test_model_down_keeps_raw_as_chunk(client, monkeypatch):
    monkeypatch.setattr(tx._llm, "chat", FakeLLM(llm.LocalLLMUnavailable("down")))
    sid = client.post("/api/voice/transcripts", json={}).json()["id"]
    client.post(f"/api/voice/transcripts/{sid}/lines", json={"lines": _lines(0, 3)})
    d = client.post(f"/api/voice/transcripts/{sid}/cleanup", json={}).json()
    c = d["chunks"][0]
    assert c["fallback"] is True and c["notes"] == [] and d["summary"] == ""
    assert c["text"].count("**Jason:**") == 2 and "**Katie:**" in c["text"]


def test_implausible_cleanup_is_not_trusted(client, monkeypatch):
    monkeypatch.setattr(tx._llm, "chat", FakeLLM(json.dumps({"clean": "ok", "notes": [], "summary": "s"})))
    sid = client.post("/api/voice/transcripts", json={}).json()["id"]
    client.post(f"/api/voice/transcripts/{sid}/lines", json={"lines": _lines(0, 6)})
    d = client.post(f"/api/voice/transcripts/{sid}/cleanup", json={}).json()
    assert d["chunks"][0]["fallback"] is True and "line number 5" in d["chunks"][0]["text"]


def test_lines_after_done_reopen_session(client, monkeypatch):
    monkeypatch.setattr(tx._llm, "chat", FakeLLM())
    sid = client.post("/api/voice/transcripts", json={}).json()["id"]
    client.post(f"/api/voice/transcripts/{sid}/lines", json={"lines": _lines()})
    assert client.post(f"/api/voice/transcripts/{sid}/cleanup", json={"final": True}).json()["status"] == "done"
    client.post(f"/api/voice/transcripts/{sid}/lines", json={"lines": _lines(5, 1)})
    assert client.get(f"/api/voice/transcripts/{sid}").json()["status"] == "live"


def test_bad_ids_and_bodies(client):
    assert client.get("/api/voice/transcripts/../../etc").status_code == 404
    assert client.get("/api/voice/transcripts/tx-20260101-000000-abcdef").status_code == 404
    sid = client.post("/api/voice/transcripts", json={}).json()["id"]
    assert client.post(f"/api/voice/transcripts/{sid}/lines", json={"lines": "x"}).status_code == 400
    r = client.post(f"/api/voice/transcripts/{sid}/lines",
                    json={"lines": [{"text": "  "}, {"text": "kept", "speaker": "A" * 200}, 7]}).json()
    assert r["added"] == 1
    assert len(client.get(f"/api/voice/transcripts/{sid}").json()["raw"][0]["speaker"]) == 60


def test_cleanup_batches_and_final_cleans_everything(client, monkeypatch):
    monkeypatch.setattr(tx, "MAX_BATCH", 2)
    monkeypatch.setattr(tx._llm, "chat", FakeLLM())
    sid = client.post("/api/voice/transcripts", json={}).json()["id"]
    client.post(f"/api/voice/transcripts/{sid}/lines", json={"lines": _lines(0, 5)})
    d = client.post(f"/api/voice/transcripts/{sid}/cleanup", json={}).json()
    assert [(c["from"], c["to"]) for c in d["chunks"]] == [(0, 2)]
    d = client.post(f"/api/voice/transcripts/{sid}/cleanup", json={"final": True}).json()
    assert [(c["from"], c["to"]) for c in d["chunks"]] == [(0, 2), (2, 4), (4, 5)]
