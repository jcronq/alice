"""Config → Background, server side: only the owner, only from the page, and what is said about costs."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
pytest.importorskip("fastapi")

from tests.test_alice_console_security import LOCAL, _client, _local_client, _login, auth, main  # noqa: E402, F401

ORIGIN = {"origin": LOCAL}
YML = "thinking:\n  harness: claude-code\n  backend: {}\n  model: {}\n"


@pytest.fixture
def world(auth, tmp_path, monkeypatch):  # noqa: F811
    config = tmp_path / "mind/config"
    config.mkdir(parents=True)
    (tmp_path / "mind/inner/notes").mkdir(parents=True)
    (tmp_path / "state").mkdir()
    (config / "model.yml").write_text(YML.format("subscription", "sonnet-latest"))
    monkeypatch.setattr(main, "ALICE_MIND", tmp_path / "mind")
    monkeypatch.setattr(main, "CONFIG_DIR", config)
    monkeypatch.setattr(main, "MODEL_YML", config / "model.yml")
    monkeypatch.setattr(main, "PI_MODELS_JSON", config / "pi-models.json")
    monkeypatch.setattr(main, "WORKER_STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(main, "REPO_ROOT", Path(__file__).resolve().parents[1])
    monkeypatch.setattr(main, "_service_action", lambda *a: pytest.fail("something was restarted"))
    c = _local_client()
    assert _login(c).status_code == 200
    return c


def parts(c) -> dict:
    return {p["id"]: p for p in c.get("/api/parts").json()["parts"]}


def test_on_and_off(world, tmp_path):
    now = parts(world)
    assert (now["thinking"]["on"], now["thinking"]["state"]) == (False, "off")
    assert now["memory"]["on"]
    r = world.post("/api/parts/thinking", json={"on": True}, headers=ORIGIN)
    assert r.status_code == 200 and (r.json()["on"], r.json()["state"]) == (True, "starting")
    assert "enabled: true" in (tmp_path / "mind/config/model.yml").read_text()
    assert world.post("/api/parts/memory", json={"on": False}, headers=ORIGIN).json()["state"] == "off"
    assert json.loads((tmp_path / "mind/config/alice.config.json").read_text()) == {"memory_worker": {"enabled": False}}
    # With memory off, thinking files the notes: another text than when nobody does.
    assert "Thinking files" in parts(world)["memory"]["off"]
    world.post("/api/parts/thinking", json={"on": False}, headers=ORIGIN)
    assert "aren't filed until you switch it on again" in parts(world)["memory"]["off"]


@pytest.mark.parametrize("backend, model, says", [
    ("subscription", "sonnet-latest", "Uses your subscription"),
    ("pi", "gpt-6.1-sol", "Uses your subscription"),
    ("pi", "openai-codex/gpt-6.1-sol", "Uses your subscription"),
    ("api", "sonnet-latest", "You pay for it"),
    ("pi", "llm-proxy/some-model", "Keeps the model llm-proxy/some-model busy"),
])
def test_what_thinking_costs(world, tmp_path, backend, model, says):
    (tmp_path / "mind/config/model.yml").write_text(YML.format(backend, model))
    assert parts(world)["thinking"]["costs"].startswith(says)


@pytest.mark.parametrize("stage_d, says", [
    ({"enabled": False}, "Nothing from your subscription"),
    ({}, "up to 48 times a day"),
    ({"max_per_day": 3}, "up to 3 times a day"),
    ({"max_per_day": 0}, "Nothing from your subscription"),
])
def test_what_memory_costs(world, tmp_path, stage_d, says):
    (tmp_path / "mind/config/alice.config.json").write_text(json.dumps({"memory_worker": {"stage_d": stage_d}}))
    assert says in parts(world)["memory"]["costs"]


def test_a_model_that_cannot_start_is_said_first(world, tmp_path):
    (tmp_path / "mind/config/model.yml").write_text(YML.format("pi", "litellm/nobody-knows"))
    (tmp_path / "mind/config/pi-models.json").write_text('{"providers": {}}')
    r = world.post("/api/parts/thinking", json={"on": True}, headers=ORIGIN)
    assert r.status_code == 409 and "isn't registered" in r.json()["detail"]
    assert "enabled" not in (tmp_path / "mind/config/model.yml").read_text()
    assert world.post("/api/parts/thinking", json={"on": False}, headers=ORIGIN).status_code == 200


def test_who_and_from_where(world, tmp_path):
    was = (tmp_path / "mind/config/model.yml").read_text()
    stranger = _local_client()
    assert stranger.get("/api/parts").status_code == 401
    assert stranger.post("/api/parts/thinking", json={"on": True}, headers=ORIGIN).status_code == 401
    for headers in ({}, {"origin": "https://elsewhere.example"}, {**ORIGIN, "sec-fetch-site": "cross-site"}):
        assert world.post("/api/parts/thinking", json={"on": True}, headers=headers).status_code == 403
    for body in ({}, {"on": "yes"}, {"on": 1}, []):
        assert world.post("/api/parts/thinking", json=body, headers=ORIGIN).status_code == 400
    assert world.post("/api/parts/speaking", json={"on": False}, headers=ORIGIN).status_code == 404
    household = {"p": "x", "role": "household"}
    for method, path in (("GET", "/api/parts"), ("POST", "/api/parts/thinking")):
        assert not main._principals.route_allowed(household, method, path)
    assert (tmp_path / "mind/config/model.yml").read_text() == was


def test_the_thinking_card_goes_by_the_same_default(world):
    assert main._structured_model_yml()["hemispheres"]["thinking"]["enabled"] is False
