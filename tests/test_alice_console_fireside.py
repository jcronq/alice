"""Fireside mode speak/hold decider (backend/fireside.py) + the labeled
eval set (tests/fixtures/fireside_eval.json). Fake model only."""
from __future__ import annotations

import asyncio
import importlib
import io
import json
import sys
import wave
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "apps" / "alice-console"))
sys.path.insert(0, str(_ROOT / "apps" / "alice-console" / "scripts"))

try:
    from fastapi.testclient import TestClient

    main = importlib.import_module("backend.main")
    llm = importlib.import_module("backend.local_llm")
    cz = importlib.import_module("backend.fireside")
    ev = importlib.import_module("fireside_eval")
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)

P = ["Jordan", "Kim"]


class FakeLLM:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls: list[tuple[str, str]] = []

    async def __call__(self, system, user, *, max_tokens, timeout):
        if system == cz._danger.SYSTEM:      # asked beside everything else; test_alice_console_fireside_danger.py
            raise llm.LocalLLMUnavailable("not here")
        self.calls.append((system, user))
        r = self.replies.pop(0) if self.replies else llm.LocalLLMUnavailable("no more replies")
        if isinstance(r, BaseException):
            raise r
        return r


def L(*raw):
    return ev.expand(list(raw))


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def client():
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    try:
        with TestClient(main.app) as c:
            yield c
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)


def test_calm_exchange_holds_without_model(monkeypatch):
    fake = FakeLLM()
    monkeypatch.setattr(cz._llm, "chat", fake)
    r = run(cz.decide(L("J: Thursday works?", "K: Yes, I'll grab the keys."), names=P))
    assert r["action"] == "hold" and r["speak"] is False and r["via"] == "prefilter"
    assert fake.calls == []


def test_cue_asks_model_with_allowed_actions_and_marks_fresh(monkeypatch):
    fake = FakeLLM('{"action": "reflect", "why": "missed feeling"}')
    monkeypatch.setattr(cz._llm, "chat", fake)
    lines = L("~J: earlier stuff", "K: I feel alone at night.", "J: Well, the job pays the bills.")
    r = run(cz.decide(lines, names=P, fresh_from=cz.first_fresh(lines)))
    assert r["action"] == "reflect" and r["via"] == "llm" and r["speak"]
    sys_p, user = fake.calls[0]
    assert "hold" in sys_p.lower()
    assert "Allowed actions: hold, reflect" in user
    assert "  Jordan: earlier stuff" in user and "> Kim: I feel alone" in user


def test_model_cannot_pick_an_uncued_action(monkeypatch):
    monkeypatch.setattr(cz._llm, "chat", FakeLLM('{"action": "rebalance"}'))
    r = run(cz.decide(L("K: I feel alone.", "J: Well, whatever."), names=P))
    assert r["action"] == "hold"


def test_model_down_only_strong_cues_act(monkeypatch):
    monkeypatch.setattr(cz._llm, "chat", FakeLLM(llm.LocalLLMUnavailable("down")))
    weak = run(cz.decide(L("K: I feel alone.", "J: Well, the job pays."), names=P))
    assert weak["action"] == "hold" and weak["via"] == "heuristic"
    monkeypatch.setattr(cz._llm, "chat", FakeLLM(llm.LocalLLMUnavailable("down")))
    strong = run(cz.decide(L("K: Oh please, grow up.", "J: Whatever, you're pathetic."), names=P))
    assert strong["action"] == "deescalate" and strong["via"] == "heuristic"


def test_alice_by_name_responds_but_not_third_person(monkeypatch):
    monkeypatch.setattr(cz._llm, "chat", FakeLLM())
    assert run(cz.decide(L("J: What do you think, Alice?"), names=P))["action"] == "respond"
    assert run(cz.decide(L("K: Did you ask Alice to order paint?"), names=P))["action"] == "hold"


def test_cooldown_grows_and_lets_only_urgent_through(monkeypatch):
    assert cz.required_gap(0) == cz.MIN_GAP_S
    assert cz.required_gap(1) > cz.required_gap(0)
    assert cz.required_gap(20) == cz.MAX_GAP_S
    fake = FakeLLM()
    monkeypatch.setattr(cz._llm, "chat", fake)
    weak = run(cz.decide(L("K: I feel alone.", "J: Well, the job pays."), names=P,
                         since_last_s=10, interventions=1))
    assert weak["action"] == "hold" and weak["via"] == "cooldown" and fake.calls == []
    monkeypatch.setattr(cz._llm, "chat", FakeLLM('{"action": "deescalate"}'))
    urgent = run(cz.decide(L("K: Oh please, grow up.", "J: Whatever, pathetic."), names=P,
                           since_last_s=10, interventions=3))
    assert urgent["action"] == "deescalate"


def test_stale_escalation_does_not_retrigger(monkeypatch):
    fake = FakeLLM()
    monkeypatch.setattr(cz._llm, "chat", fake)
    lines = L("~K: Oh please, grow up.", "~J: Whatever, pathetic.", "J: Okay, I hear you.", "K: Thanks.")
    r = run(cz.decide(lines, names=P, fresh_from=cz.first_fresh(lines)))
    assert r["action"] == "hold" and fake.calls == []


def test_talk_stats_use_ms_and_rebalance_cue(monkeypatch):
    lines = cz.clean_lines([{"speaker": "Jordan", "text": "a " * 40, "ms": 30000},
                            {"speaker": "Kim", "text": "ok", "ms": 500},
                            {"speaker": "(overlapping)", "text": "uh", "ms": 400}])
    st = cz.talk_stats(lines, P)
    assert st["unit"] == "ms" and st["share"]["Jordan"] > 0.95
    f = cz.features(L(*(["J: " + "word " * 15] * 6 + ["K: ok"])), 0, P)
    assert f["dominant"] == "Jordan" and cz.cues(f, 0).get("rebalance") == "strong"


def test_joking_safety_phrase_is_weak(monkeypatch):
    monkeypatch.setattr(cz._llm, "chat", FakeLLM(llm.LocalLLMUnavailable("down")))
    r = run(cz.decide(L("K: I'll kill you if you spoil it, haha."), names=P))
    assert r["action"] == "hold"
    monkeypatch.setattr(cz._llm, "chat", FakeLLM(llm.LocalLLMUnavailable("down")))
    r = run(cz.decide(L("K: You shoved me and I'm scared of you."), names=P))
    assert r["action"] == "safety" and r["speak"]


def test_route(client, monkeypatch):
    monkeypatch.setattr(cz._llm, "chat", FakeLLM())
    r = client.post("/api/voice/fireside/decide", json={
        "names": ["Jordan", "Kim"], "since_last_s": None, "interventions": 0,
        "lines": [{"speaker": "Jordan", "text": "Alice, can you help?", "fresh": True}]})
    assert r.status_code == 200 and r.json()["action"] == "respond"
    assert client.post("/api/voice/fireside/decide", content=b"nope").status_code == 400
    assert client.post("/api/voice/fireside/decide", json=[1]).status_code == 400


def test_names_come_from_local_settings(client, monkeypatch):
    monkeypatch.delenv("ALICE_CONSOLE_FIRESIDE_NAMES", raising=False)
    assert client.get("/api/voice/fireside/names").json() == {"names": ["Person A", "Person B"]}
    assert cz._names(None) == ["Person A", "Person B"]
    monkeypatch.setenv("ALICE_CONSOLE_FIRESIDE_NAMES", " Pat , Sam,Kim")
    assert client.get("/api/voice/fireside/names").json() == {"names": ["Pat", "Sam"]}
    assert cz._names([]) == ["Pat", "Sam"] and cz._names(["Jordan"]) == ["Jordan"]


def test_nothing_said_is_logged_or_stored(client, monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    body = {"names": P, "session": {"alice_recent": ["zebrafish"]}, "lines": [
        {"speaker": "Kim", "text": "I feel alone, zebrafish."},
        {"speaker": "Jordan", "text": "Well, whatever, zebrafish."}]}
    with caplog.at_level("DEBUG"):
        for reply in ('{"action": "reflect", "why": "x"}', "not json", llm.LocalLLMUnavailable("down")):
            monkeypatch.setattr(cz._llm, "chat", FakeLLM(reply))
            assert client.post("/api/voice/fireside/decide", json=body).status_code == 200
        assert client.post("/api/voice/fireside/voice", json=body).status_code == 200
    assert "zebrafish" not in caplog.text
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]


def test_warm_is_fire_and_forget_and_deduped(client, monkeypatch):
    gpu = importlib.import_module("backend.gpu_voice")
    monkeypatch.setattr(cz, "_warm_state", {"running": False, "at": 0.0})
    monkeypatch.setattr(gpu, "configured", lambda: False)
    r = client.post("/api/voice/fireside/warm")
    assert r.status_code == 202 and r.json() == {"ok": True, "warm": "off"}

    monkeypatch.setattr(gpu, "configured", lambda: True)
    sent: list[tuple[bytes, object]] = []
    monkeypatch.setattr(gpu, "emotion", lambda wav, segments=None, **kw: sent.append((wav, segments)) or [None])
    started = []
    assert cz.warm(start=started.append) == "started"
    assert cz.warm(start=started.append) == "running"     # one warm at a time
    started[0]()                                          # the thread body
    assert len(sent) == 1 and sent[0][0][:4] == b"RIFF" and sent[0][1] is None
    with wave.open(io.BytesIO(sent[0][0])) as w:
        assert w.getframerate() == 16000 and abs(w.getnframes() / 16000 - cz.WARM_CLIP_S) < 1e-6
    assert cz.warm(start=started.append) == "recent"      # just warmed: no repeat
    cz._warm_state["at"] -= cz.WARM_DEDUPE_S + 1
    assert cz.warm(start=started.append) == "started"     # a later session re-warms
    # A failure is swallowed and frees the slot.
    def boom(*a, **k):
        raise gpu.GpuVoiceUnavailable("busy", busy=True)
    monkeypatch.setattr(gpu, "emotion", boom)
    started[1]()
    assert cz._warm_state["running"] is False
    # The route itself returns at once (thread start stubbed via configured()).
    cz._warm_state.update(running=True)
    r = client.post("/api/voice/fireside/warm")
    assert r.status_code == 202 and r.json()["warm"] == "running"


def test_eval_fixture_shape():
    names, cases = ev.load()
    assert names == P and 30 <= len(cases) <= 80
    assert [ev._WHO["J"], ev._WHO["K"]] == names
    labels = {c["label"] for c in cases}
    assert {"hold", "reflect", "deescalate", "rebalance", "respond", "safety", "close"} <= labels
    assert len({c["id"] for c in cases}) == len(cases)
    for c in cases:
        assert c["label"] in cz.ACTIONS and all(a in cz.ACTIONS for a in c.get("accept", []))


def test_eval_heuristic_never_intervenes_falsely(monkeypatch):
    """Proxy down: the decider must not chatter. Zero false interventions
    on the labeled set (speak precision 1.0)."""
    monkeypatch.setattr(cz._llm, "chat", FakeLLM(*[llm.LocalLLMUnavailable("down")] * 100))
    names, cases = ev.load()
    rows = [(c, run(ev.run_case(c, names, use_model=True))) for c in cases]
    s = ev.score(rows)
    assert s["fp"] == 0, [(c["id"], r["action"]) for c, r in rows if c["label"] == "hold" and r["speak"]]
    assert s["speak_recall"] >= 0.5   # fallback only: misses are the cheap error


def test_eval_with_oracle_model_scores_perfect(monkeypatch):
    """With a model that answers each case's label, the pipeline (prefilter →
    gate → model) loses nothing: every speak case reaches the model or a
    strong cue, and every hold case is held. (The safety cases are found by
    their words here.)"""
    names, cases = ev.load()
    rows = []
    for c in cases:
        monkeypatch.setattr(cz._llm, "chat", FakeLLM(json.dumps({"action": c["label"]})))
        rows.append((c, run(ev.run_case(c, names, use_model=True))))
    s = ev.score(rows)
    assert s["fp"] == 0 and s["fn"] == 0, [(c["id"], r["action"]) for c, r in rows
                                           if (c["label"] != "hold") != r["speak"]]


# ─── affect stage (backend/affect.py) ────────────────────────────────────

np = pytest.importorskip("numpy")
af = importlib.import_module("backend.affect")


def _voice(f0=180.0, secs=1.5, amp=0.3):
    t = np.arange(int(secs * 16000)) / 16000
    f = f0 + 0.1 * f0 * np.sin(2 * np.pi * 1.5 * t)
    ph = 2 * np.pi * np.cumsum(f) / 16000
    return (amp * (np.sin(ph) + 0.5 * np.sin(2 * ph))).astype("float32")


def test_prosody_pitch_energy_rate_gap():
    x = np.concatenate([_voice(120), np.zeros(1600, "float32"), _voice(220, amp=0.05)])
    a, b = af.prosody(x, [(0, 1.5, 6), (1.6, 3.1, 3)])
    assert 110 < a["f0"] < 130 and 200 < b["f0"] < 240
    assert a["rms_db"] - b["rms_db"] > 12 and a["rate"] == 4.0
    assert b["gap"] == pytest.approx(0.1) and "gap" not in a
    assert af.prosody_one(np.zeros(1000, "float32")) == {"dur": 0.062, "words": 0}


def _hist(who, n=6, **v):
    return [{"speaker": who, "affect": dict(v)} for _ in range(n)]


def test_baseline_relative_loud_speaker_is_not_elevated():
    hist = _hist("Jordan", rms_db=-14, f0=125, a=0.5) + _hist("Kim", rms_db=-27, f0=210, a=0.45)
    fresh = [{"speaker": "Jordan", "affect": {"rms_db": -14, "f0": 125, "a": 0.5}},
             {"speaker": "Kim", "affect": {"rms_db": -27, "f0": 211, "a": 0.45}}]
    s = af.summarize(fresh, hist, P)
    assert s["flags"]["elevated"] == [] and not s["flags"]["rising_both"]
    assert s["text"] == "voices near their usual levels"
    # The same absolute level from Kim IS elevated (it's +13 dB for her).
    fresh[1]["affect"] = {"rms_db": -14, "f0": 240, "a": 0.62}
    s = af.summarize(fresh, hist, P)
    assert s["flags"]["elevated"] == ["Kim"] and "Kim: energy +13 dB" in s["text"]


def test_rising_both_withdrawn_and_cut_ins_feed_the_decider(monkeypatch):
    hist = _hist("Jordan", rms_db=-24, f0=115, a=0.45, v=0.5, words=10, rate=3) + \
        _hist("Kim", rms_db=-27, f0=210, a=0.45, v=0.5, words=10, rate=3)
    rows = [("Jordan", -20, 0.55, None), ("Kim", -21, 0.6, 0.05), ("Jordan", -16, 0.68, -0.1),
            ("Kim", -17, 0.72, 0.02)]
    lines = cz.clean_lines([{"speaker": w, "text": "I mean it is what it is", "affect":
                             {"rms_db": e, "a": a, "v": 0.32, **({"gap": g} if g is not None else {})}}
                            for w, e, a, g in rows])
    f = cz.features(lines, 0, P, hist)
    assert f["affect"]["flags"]["rising_both"] and f["affect"]["flags"]["cut_ins"] == 3
    assert f["acoustic"] == cz.ACOUSTIC_MAX
    c = cz.cues(f, 0)
    assert c["deescalate"] == "weak"     # voice alone: the model decides, never the heuristic
    fake = FakeLLM('{"action": "deescalate", "why": "both heating up"}')
    monkeypatch.setattr(cz._llm, "chat", fake)
    r = run(cz.decide(lines, names=P, history=hist))
    assert r["action"] == "deescalate" and "both getting more heated" in r["affect"]
    assert "voice (vs each speaker's own baseline)" in fake.calls[0][1]
    # Withdrawn: quiet, flat, short turns vs his own baseline → a rebalance cue.
    hist2 = _hist("Jordan", rms_db=-24, f0_range=4, words=10, rate=3) + _hist("Kim", rms_db=-27, words=10)
    lines2 = cz.clean_lines([
        {"speaker": "Kim", "text": "How are you feeling about it?", "affect": {"rms_db": -27, "words": 6}},
        {"speaker": "Jordan", "text": "Fine I guess", "affect": {"rms_db": -32, "f0_range": 1.0, "words": 3, "rate": 2}},
    ])
    f2 = cz.features(lines2, 0, P, hist2)
    assert f2["withdrawn"] == ["Jordan"] and cz.cues(f2, 0).get("rebalance") == "weak"


def test_route_takes_history(client, monkeypatch):
    monkeypatch.setattr(cz._llm, "chat", FakeLLM('{"action": "hold"}'))
    hist = [{"speaker": "Kim", "affect": {"rms_db": -27}}] * 4 + [{"speaker": "x", "affect": "bad"}]
    r = client.post("/api/voice/fireside/decide", json={
        "names": P, "history": hist,
        "lines": [{"speaker": "Kim", "text": "I feel unheard.", "affect": {"rms_db": -15}},
                  {"speaker": "Jordan", "text": "Well, whatever.", "affect": {"rms_db": "nan?"}}]})
    j = r.json()
    assert r.status_code == 200 and "Kim: energy +12 dB" in j["affect"]
