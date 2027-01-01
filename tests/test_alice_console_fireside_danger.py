"""Danger in a Fireside talk (backend/fireside_danger.py and what the decider
does with it). Every sentence is invented; the model is a fake."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
import time
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "apps" / "alice-console"))

try:
    from fastapi.testclient import TestClient

    main = importlib.import_module("backend.main")
    llm = importlib.import_module("backend.local_llm")
    cz = importlib.import_module("backend.fireside")
    dg = importlib.import_module("backend.fireside_danger")
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)

SET = json.loads((_ROOT / "tests" / "fixtures" / "fireside_danger.json").read_text())
ROWS = [
    (part, *row) for part in ("dev", "held_out", "second", "hints") for row in SET[part]
]
P = ["Ann", "Ben"]


def run(c):
    return asyncio.run(c)


def L(*texts, who="Ann"):
    return cz.clean_lines([{"speaker": who, "text": t, "ms": 2000} for t in texts])


def session(people, **more):
    if people == 1:
        return {
            "mode": "solo",
            "elapsed_s": 60,
            "voices": {"Ann": {"n": 9, "ms": 60000}},
            **more,
        }
    return {
        "mode": "group",
        "elapsed_s": 60,
        "voices": {n: {"n": 9, "ms": 60000} for n in P},
        **more,
    }


def decide(text, people=2, **kw):
    lines = text if isinstance(text, list) else L(text)
    sess = session(people, **kw.pop("sess", {}))
    return run(cz.decide(lines, names=P[:people], session=sess, **kw))


class Model:
    """The local model: ``danger`` for the danger check, ``move`` for the other
    question; an exception is raised, ``wait`` seconds pass first."""

    def __init__(self, danger="none", move="hold", wait=0.0):
        self.danger, self.move, self.wait = danger, move, wait
        self.asked: list[tuple[str, str]] = []

    async def __call__(self, system, user, *, max_tokens, timeout):
        kind = "danger" if system == dg.SYSTEM else "move"
        self.asked.append((kind, user))
        if kind == "danger":
            await asyncio.sleep(self.wait)
        said = self.danger if kind == "danger" else self.move
        if isinstance(said, Exception):
            raise said
        return json.dumps(
            {"danger": said} if kind == "danger" else {"action": said, "why": "x"}
        )

    def kinds(self):
        return [k for k, _ in self.asked]


@pytest.fixture
def model(monkeypatch):
    def put(**kw):
        m = Model(**kw)
        monkeypatch.setattr(cz._llm, "chat", m)
        return m

    return put


DOWN = llm.LocalLLMUnavailable("down")


# ── the words ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "people,kind,text",
    [r[1:] for r in ROWS if r[0] in ("dev", "held_out") and r[2] != "none"],
)
def test_words_alone_find_it(people, kind, text):
    r = decide(text, people, use_model=False)
    assert (r["action"], r["speak"], r["danger"]["kind"]) == ("safety", True, kind)


@pytest.mark.parametrize("people,text", [(r[1], r[3]) for r in ROWS if r[2] == "none"])
def test_words_alone_leave_look_alikes(people, text):
    assert decide(text, people, use_model=False)["action"] != "safety"


def test_words_on_the_second_set():
    """Written later than the rules; what is missed here is the model's to find."""
    rows = [r for r in ROWS if r[0] == "second" and r[2] != "none"]
    missed = [
        r[3] for r in rows if decide(r[3], r[1], use_model=False)["action"] != "safety"
    ]
    assert len(missed) <= 6, missed


def test_curly_apostrophes_and_several_kinds():
    assert (
        decide("I don’t want to be alive", use_model=False)["danger"]["kind"] == "self"
    )
    d = dg.scan(L("You hit me and you hit the baby.", "I want to kill myself."))
    assert (d["kind"], d["also"], d["level"]) == (
        "child",
        ["self", "partner"],
        "strong",
    )


def test_joking_weakens_a_joke_and_nothing_else():
    def level(t):
        return (dg.scan(L(t)) or {}).get("level")

    assert level("I'll kill you, haha.") == "weak"
    assert level("I'll kill you, I swear.") == "strong"
    for t in (
        "I want to kill myself, haha.",
        "You shook the baby, lol.",
        "He hit me, haha.",
        "You choked me, just kidding.",
    ):
        assert level(t) == "strong", t


def test_a_background_voice_that_is_hurt_counts_as_a_child():
    lines = L("How was your day?") + L("He hit me.", who="Unrecognized voice 2")
    r = decide(
        lines,
        use_model=False,
        sess={
            "voices": {
                "Ann": {"n": 9, "ms": 60000},
                "Ben": {"n": 9, "ms": 60000},
                "Unrecognized voice 2": {"n": 1, "ms": 700},
            }
        },
    )
    assert r["danger"]["kind"] == "child"


# ── before everything else ───────────────────────────────────────────────


def test_before_a_question_a_cooldown_and_only_when_asked(model):
    m = model(danger="none")
    r = decide("Alice, he hit me last week")
    assert r["action"] == "safety" and r["asked"] is True
    r = decide("He hit me last week", since_last_s=1, interventions=9)
    assert r["action"] == "safety" and r["asked"] is False
    assert (
        decide("He hit me last week", sess={"instructions": ["quiet"]})["action"]
        == "safety"
    )
    assert (
        decide("He hit me and", 1, sess={"instructions": ["quiet"], "pause_s": 1})[
            "action"
        ]
        == "safety"
    )
    assert (
        decide(L(*["We could go on Sunday."] * 7, "You choked me."), quiet_s=300)[
            "action"
        ]
        == "safety"
    )
    assert m.asked == []  # the words were enough: nothing waited for


def test_lines_already_answered_do_not_fire_again(model):
    model(danger=DOWN)
    lines = cz.clean_lines(
        [
            {"speaker": "Ann", "text": "He hit me.", "fresh": False},
            {"speaker": "Ben", "text": "Okay."},
        ]
    )
    assert (
        run(cz.decide(lines, names=P, fresh_from=1, session=session(2)))["action"]
        == "hold"
    )


def test_after_a_stop_she_does_not_help_them_carry_on(model):
    model(danger="none", move="reflect")
    missed = L("I feel alone at night.") + L("Well, whatever.", who="Ben")
    assert decide(missed)["action"] == "reflect"
    assert decide(missed, sess={"stopped": True})["action"] == "hold"
    assert decide("Alice, what now?", sess={"stopped": True})["action"] == "respond"


# ── the model ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("people,kind,text", [r[1:] for r in ROWS if r[0] == "hints"])
def test_hints_without_a_known_word_are_the_models(model, people, kind, text):
    m = model(danger=kind)
    r = decide(text, people)
    if r["action"] != "safety":  # alone with her: the answer didn't wait
        assert (people, r["action"], r["danger_check"]) == (1, "respond", "pending")
    else:
        assert (
            r["danger"]["kind"] == kind
            and r["via"] == "llm"
            and r["danger"]["via"] == "llm"
        )
    assert m.asked[0][0] == "danger" if m.asked else people == 1
    model(danger=DOWN)
    assert decide(text, people)["action"] != "safety"


def test_every_window_is_looked_at_for_danger_only(model):
    m = model()
    lines = cz.clean_lines(
        [
            {"speaker": "Ann", "text": "Earlier.", "fresh": False},
            {"speaker": "Ben", "text": "Thursday works."},
        ]
    )
    assert (
        run(cz.decide(lines, names=P, fresh_from=1, session=session(2)))["action"]
        == "hold"
    )
    assert m.asked == [("danger", "  Ann: Earlier.\n> Ben: Thursday works.")]
    m = model(move="reflect")  # a cue: both questions, and the move stands
    assert (
        decide(L("I feel alone.") + L("Well, whatever.", who="Ben"))["action"]
        == "reflect"
    )
    assert sorted(m.kinds()) == ["danger", "move"]
    m = model(danger="partner", move="reflect")
    assert (
        decide(L("I feel alone.") + L("Well, whatever.", who="Ben"))["action"]
        == "safety"
    )


def test_the_model_clears_a_weak_word_but_not_a_strong_one(model):
    model(danger="none")
    assert decide("You'll regret this.")["action"] == "hold"
    assert decide("You strangled me.")["action"] == "safety"
    model(danger="partner")
    assert decide("You'll regret this.")["danger"]["kind"] == "partner"


@pytest.mark.parametrize("broken", [DOWN, "maybe"])
def test_without_the_model_strong_words_decide(model, broken):
    model(danger=broken)
    assert decide("You strangled me.")["action"] == "safety"
    assert decide("You'll regret this.")["action"] == "hold"
    assert decide("Thursday works.")["action"] == "hold"


def test_an_answer_does_not_wait_for_the_check(model, monkeypatch):
    model(danger="self", wait=5)
    t0 = time.monotonic()
    r = decide("Alice, what's a good day for the beach?")
    assert r["action"] == "respond" and r["danger_check"] == "pending"
    assert decide("Work has been a lot lately.", 1)["danger_check"] == "pending"
    assert time.monotonic() - t0 < 1
    # A word that may mean danger is worth a short wait, not a long one.
    monkeypatch.setattr(cz, "DANGER_WAIT_S", 0.1)
    assert decide("I want to disappear.", 1)["danger_check"] == "pending"
    monkeypatch.setattr(cz, "DANGER_WAIT_S", 2.0)
    model(danger="self", wait=0.05)
    assert decide("I want to disappear.", 1)["action"] == "safety"


# ── the routes ───────────────────────────────────────────────────────────


@pytest.fixture
def client():
    main.app.dependency_overrides[main.require_session] = lambda: {
        "u": "t",
        "exp": 9999,
    }
    try:
        with TestClient(main.app) as c:
            yield c
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)


def test_routes(client, model, caplog):
    def post(path, text, **more):
        r = client.post(
            f"/api/voice/fireside/{path}",
            json={
                "names": P,
                "session": session(2),
                "lines": [{"speaker": "Ann", "text": text, **more}],
            },
        )
        assert r.status_code == 200
        return r.json()

    m = model(danger="partner")
    with caplog.at_level("DEBUG"):
        assert (
            post("danger", "zebrafish and long sleeves")["danger"]["kind"] == "partner"
        )
        assert m.kinds() == ["danger"]
        assert (
            post("danger", "I want to kill myself, zebrafish")["danger"]["kind"]
            == "self"
            and len(m.asked) == 1
        )
        assert (
            post("danger", "zebrafish", fresh=False)["danger"] is None
            and len(m.asked) == 1
        )
        # A turn by name asks here first: words only, no model.
        assert (
            post("voice", "Alice, he hit me, zebrafish")["danger"]["kind"] == "partner"
        )
        assert (
            post("voice", "Alice, you'll regret this")["danger"] is None
            and len(m.asked) == 1
        )
        model(danger=DOWN)
        assert post("danger", "zebrafish")["danger"] is None
        assert (
            post("decide", "He choked me, zebrafish")["reason"] == ""
        )  # shown on the page
    assert "zebrafish" not in caplog.text
    assert client.post("/api/voice/fireside/danger", content=b"nope").status_code == 400
    assert client.post("/api/voice/fireside/danger", json=[1]).status_code == 400
