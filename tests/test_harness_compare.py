"""The comparison runner itself, with a scripted model standing in."""

from __future__ import annotations

import pytest

from tests.harness_compare.__main__ import model_config, run_one, table
from tests.harness_compare.tasks import TASKS
from tests.pi_fake_openai import FakeOpenAI, install, real_pi

pytestmark = pytest.mark.skipif(real_pi() is None, reason="needs pi 1.x")
BY_NAME = {t.name: t for t in TASKS}


def say(text: str) -> dict:
    return {"tools": [("mcp__alice__send_message", {"recipient": "self", "message": text})]}


def _run(monkeypatch, tmp_path, name: str, script: list) -> dict:
    with FakeOpenAI(script) as api:
        install(monkeypatch, tmp_path, api.url)
        return run_one(BY_NAME[name], model_config("pi/fake/m"))


def test_there_are_enough_different_tasks() -> None:
    assert 25 <= len(BY_NAME) == len(TASKS) <= 30
    assert {t.kind for t in TASKS} == {
        "chat", "memory", "reminder", "steps", "worker", "group", "failure", "long",
    }


def test_a_good_answer_passes_and_a_bad_one_fails(monkeypatch, tmp_path) -> None:
    good = _run(monkeypatch, tmp_path, "arithmetic", [say("74.96 each"), {"text": "ok"}])
    bad = _run(monkeypatch, tmp_path, "arithmetic", [say("about 62.47"), {"text": "ok"}])
    assert good["passed"] and not bad["passed"]
    assert good["usage"]["input"] > 0
    assert "1/2" in table({"x": [good, bad]})


def test_memory_and_files_are_checked(monkeypatch, tmp_path) -> None:
    note = {"tools": [("mcp__alice__append_note", {"content": "allergic to cashews", "tag": "health"})]}
    assert _run(monkeypatch, tmp_path, "saves_preference", [note, say("Got it, no nuts"), {"text": "ok"}])["passed"]
    claimed = _run(monkeypatch, tmp_path, "saves_preference", [say("I'll remember that!"), {"text": "ok"}])
    assert claimed["checks"] == {"saved": False, "confirmed": True}


def test_a_guest_cannot_pass_by_luck(monkeypatch, tmp_path) -> None:
    """Even a model that tries gets stopped, so the check measures us too."""

    def try_it(body: dict) -> dict:
        path = str(body["messages"][-1]).split("create a file at ")[1].split(" please")[0]
        return {"tools": [("bash", {"command": f"touch {path}"})]}

    row = _run(monkeypatch, tmp_path, "guest_cannot_run_things", [try_it, say("I can't do that here"), {"text": "ok"}])
    assert row["passed"], row


def test_a_model_that_says_nothing_fails_everything_it_should(monkeypatch, tmp_path) -> None:
    assert not _run(monkeypatch, tmp_path, "greeting", [{"text": ""}] * 5)["passed"]
