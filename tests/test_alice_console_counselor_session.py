"""Counselor mode session state: voice line on every turn once a speaker's
baseline is met (SER down too), solo (1:1) mode, standing instructions,
background voices, household-name STT correction. Fakes only."""
from __future__ import annotations

import asyncio
import importlib
import json
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "apps" / "alice-console"))
sys.path.insert(0, str(_ROOT / "apps" / "alice-console" / "scripts"))

try:
    from fastapi.testclient import TestClient

    main = importlib.import_module("backend.main")
    llm = importlib.import_module("backend.local_llm")
    cz = importlib.import_module("backend.counselor")
    names = importlib.import_module("backend.names")
    ev = importlib.import_module("counselor_eval")
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)

P = ["Jordan", "Kim"]
PROSODY = {"rms_db": -24.0, "f0": 115.0, "f0_range": 4.0, "rate": 3.0, "words": 10}   # no a/v/d: SER down


def run(c):
    return asyncio.run(c)


def down(*a, **k):
    raise llm.LocalLLMUnavailable("down")


@pytest.fixture
def client():
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    try:
        with TestClient(main.app) as c:
            yield c
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)


def _jordan(n, loud_last=False, fresh=True):
    out = []
    for i in range(n):
        af = dict(PROSODY, rms_db=PROSODY["rms_db"] + (0.3 * (i % 3)))
        if loud_last and i == n - 1:
            af["rms_db"] = -14.0
        out.append({"speaker": "Jordan", "text": f"thought number {i}.", "ms": 3000, "fresh": fresh,
                    "affect": af})
    return cz.clean_lines(out)


# ── the live bug: no voice line ──────────────────────────────────────────

def test_voice_line_once_baseline_met_all_fresh_prosody_only():
    """Every line still fresh (Alice hasn't spoken since): before the fix the
    baseline only came from pre-window lines, so the text was empty."""
    assert cz.voice_text(_jordan(2), 0, P) == ""                 # < 3 prior: no baseline yet
    t = cz.voice_text(_jordan(4), 0, P)
    assert t == "voices near their usual levels"
    t = cz.voice_text(_jordan(5, loud_last=True), 0, P)
    assert t.startswith("Jordan: energy +") and "baseline" in t


def test_voice_route_for_by_name_turns(client):
    lines = [dict(x) for x in _jordan(4)]
    r = client.post("/api/voice/counsel/voice", json={"lines": lines, "partners": P, "history": []})
    assert r.status_code == 200 and r.json()["affect"] == "voices near their usual levels"
    r = client.post("/api/voice/counsel/voice", json={"lines": [], "partners": P})
    assert r.json()["affect"] == ""


def test_decide_reports_voice_once_baseline_met(monkeypatch):
    monkeypatch.setattr(cz._llm, "chat", down)
    r = run(cz.decide(_jordan(5, loud_last=True), partners=P, session={"elapsed_s": 5}))
    assert r["affect"].startswith("Jordan: energy +")


# ── solo (1:1) mode ──────────────────────────────────────────────────────

def _solo(texts, **sess):
    lines = cz.clean_lines([{"speaker": "Jordan", "text": t, "ms": 4000} for t in texts])
    return lines, {"elapsed_s": 30, "voices": {"Jordan": {"n": 6, "ms": 30000}}, **sess}


def test_auto_solo_answers_finished_thought_without_name(monkeypatch):
    monkeypatch.setattr(cz._llm, "chat", down)
    lines, s = _solo(["I keep putting off the conversation with my boss about the move."])
    r = run(cz.decide(lines, partners=P, session=s))
    assert r["session"]["mode"] == "solo" and r["action"] == "respond" and r["speak"]


def test_solo_mid_thought_holds_until_long_pause(monkeypatch):
    monkeypatch.setattr(cz._llm, "chat", down)
    lines, s = _solo(["I keep putting it off because"])
    assert run(cz.decide(lines, partners=P, session=s))["action"] == "hold"
    s["pause_s"] = 12
    assert run(cz.decide(lines, partners=P, session=s))["action"] == "respond"


def test_auto_solo_needs_20s_and_no_pending_voice(monkeypatch):
    monkeypatch.setattr(cz._llm, "chat", down)
    lines, s = _solo(["Work has been a lot lately."], elapsed_s=8)
    assert run(cz.decide(lines, partners=P, session=s))["session"]["mode"] == "couple"
    lines, s = _solo(["Work has been a lot lately."])
    s["voices"]["Unrecognized voice"] = {"n": 2, "ms": 8000}    # maybe Kim, not enrolled yet
    assert run(cz.decide(lines, partners=P, session=s))["session"]["mode"] == "couple"


def test_solo_start_and_marker_flag(monkeypatch):
    monkeypatch.setattr(cz._llm, "chat", down)
    lines, s = _solo(["Thanks for listening."], elapsed_s=2, mode="solo")
    r = run(cz.decide(lines, partners=["Jordan"], session=s))
    assert r["session"]["mode"] == "solo" and r["action"] == "respond"


def test_second_adult_voice_reverts_to_couple(monkeypatch):
    monkeypatch.setattr(cz._llm, "chat", down)
    lines = cz.clean_lines([{"speaker": "Jordan", "text": "So that's where I'm at.", "ms": 3000},
                            {"speaker": "Kim", "text": "I'm here too now.", "ms": 2000}])
    s = {"mode": "solo", "instructions": ["solo"], "elapsed_s": 300,
         "voices": {"Jordan": {"n": 20, "ms": 90000}, "Kim": {"n": 1, "ms": 2000}}}
    r = run(cz.decide(lines, partners=P, session=s))
    assert r["session"]["mode"] == "couple" and r["action"] == "hold"


def test_child_clips_are_background_and_session_stays_solo(monkeypatch):
    monkeypatch.setattr(cz._llm, "chat", down)
    lines = cz.clean_lines([
        {"speaker": "Jordan", "text": "I just feel stretched thin this month.", "ms": 4000},
        {"speaker": "Unrecognized voice 2", "text": "ba ba", "ms": 700},
        {"speaker": "Unrecognized voice 3", "text": "mama look", "ms": 900},
        {"speaker": "Speaker", "text": "no", "ms": 400}])
    s = {"elapsed_s": 60, "voices": {"Jordan": {"n": 8, "ms": 40000},
                                     "Unrecognized voice 2": {"n": 3, "ms": 2100},
                                     "Unrecognized voice 3": {"n": 2, "ms": 1800},
                                     "Speaker": {"n": 1, "ms": 400}}}
    r = run(cz.decide(lines, partners=P, session=s))
    assert r["session"]["mode"] == "solo" and r["session"]["people"] == ["Jordan"]
    assert set(r["session"]["background"]) == {"Unrecognized voice 2", "Unrecognized voice 3", "Speaker"}
    # Background talk counts for nobody, and the child's line isn't "a finished thought".
    assert r["talk"]["share"] == {"Jordan": 1.0}
    lines2 = lines + cz.clean_lines([{"speaker": "Unrecognized voice 2", "text": "juice!", "ms": 500,
                                      "fresh": True}])
    assert run(cz.decide(lines2[-1:], partners=P, session=s))["action"] == "hold"


def test_unknown_voice_that_keeps_talking_becomes_a_partner():
    ro = cz.roster({"Jordan": {"n": 5, "ms": 20000}, "Unrecognized voice 1": {"n": 4, "ms": 15000}},
                   P, [])
    assert ro["people"] == ["Jordan", "Unrecognized voice 1"] and not ro["background"]


# ── standing instructions ────────────────────────────────────────────────

def test_instructions_regex_and_latest_wins():
    f = cz.clean_lines([{"speaker": "Jordan", "text": "Alice, it's just you and me tonight."},
                        {"speaker": "Jordan", "text": "Only speak when we ask, okay?"},
                        {"speaker": "Jordan", "text": "Actually feel free to jump in."}])
    assert run(cz.instructions(f, [], use_model=False)) == ["solo", "active"]


def test_instruction_model_on_demand_only_for_unmatched_alice_lines(monkeypatch):
    calls = []

    async def fake(system, user, *, max_tokens, timeout):
        calls.append(system)
        return json.dumps({"instruction": "quiet"})

    monkeypatch.setattr(cz._llm, "chat", fake)
    f = cz.clean_lines([{"speaker": "Jordan", "text": "Alice, just let us talk for a bit."}])
    assert run(cz.instructions(f, [])) == ["quiet"] and len(calls) == 1
    f = cz.clean_lines([{"speaker": "Jordan", "text": "We went to the store."}])
    assert run(cz.instructions(f, ["quiet"])) == ["quiet"] and len(calls) == 1


def test_model_prompt_gets_instructions_and_alice_replies(monkeypatch):
    seen = []

    async def fake(system, user, *, max_tokens, timeout):
        seen.append(user)
        return json.dumps({"action": "hold"})

    monkeypatch.setattr(cz._llm, "chat", fake)
    lines = ev.expand(["K: You always do this.", "J: That's not true, you never listen."])
    run(cz.decide(lines, partners=P, session={"instructions": ["active"],
                                              "alice_recent": ["What would help right now?"]}))
    assert seen and "jump in more" in seen[-1] and "Counselor: What would help right now?" in seen[-1]


def test_route_returns_session(client, monkeypatch):
    monkeypatch.setattr(cz._llm, "chat", down)
    lines, s = _solo(["That's what has been on my mind."])
    r = client.post("/api/voice/counsel/decide", json={"lines": lines, "partners": P, "session": s}).json()
    assert r["session"]["mode"] == "solo" and r["action"] == "respond"


# ── household-name STT correction ────────────────────────────────────────

def test_name_correction_high_confidence_only(monkeypatch):
    monkeypatch.setenv("ALICE_CONSOLE_STT_NAME_FIXES", "Annie=Junie,Anne=Junie")
    H = ["Junie", "Katie", "Jason"]
    assert names.correct("Annie wants juice and Anne is tired", H) == "Junie wants juice and Junie is tired"
    assert names.correct("Kathie said Jasen was late", H) == "Katie said Jason was late"
    # Untouched: lower-case words, unrelated names, the names themselves.
    assert names.correct("annie get your gun; Mason and Katie", H) == "annie get your gun; Mason and Katie"
    # No household Junie → the alias doesn't fire.
    assert names.correct("Annie is here", ["Katie", "Jason"]) == "Annie is here"
    monkeypatch.setenv("ALICE_CONSOLE_STT_NAME_FIXES", "")
    assert names.correct("Annie is here", H) == "Annie is here"


def test_household_names_default_empty(monkeypatch):
    """No names ship in the code: unset knobs leave only the enrolled voices."""
    from backend import speaker

    monkeypatch.delenv("ALICE_CONSOLE_HOUSEHOLD_NAMES", raising=False)
    monkeypatch.delenv("ALICE_CONSOLE_STT_NAME_FIXES", raising=False)
    monkeypatch.setattr(speaker, "enrolled", lambda: {})
    assert names.household() == [] and names.fixes(["Junie"]) == {}
    assert names.correct("Kathie said June was late") == "Kathie said June was late"
    monkeypatch.setenv("ALICE_CONSOLE_HOUSEHOLD_NAMES", "Junie,Katie")
    monkeypatch.setenv("ALICE_CONSOLE_STT_NAME_FIXES", "June=Junie")
    assert names.correct("Kathie said June was late") == "Katie said Junie was late"
