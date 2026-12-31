"""Config → Another Alice, server side: only the owner, only from the page, and what is passed on."""
from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
pytest.importorskip("fastapi")

from tests.test_alice_console_security import LOCAL, _local_client, _login, auth, main  # noqa: E402, F401

ORIGIN = {"origin": LOCAL}
VIEW = {"on": True, "partners": [], "invitation": None}


@pytest.fixture
def world(auth, monkeypatch):  # noqa: F811
    c = _local_client()
    assert _login(c).status_code == 200
    c.asked, c.answer = [], (200, VIEW)
    monkeypatch.setattr(main, "_daemon_context_call", lambda payload: c.asked.append(payload) or c.answer)
    return c


def test_what_the_owner_does_goes_to_the_daemon(world, caplog):
    caplog.set_level(logging.INFO)
    assert world.get("/api/links").json() == VIEW
    r = world.post("/api/links", json={"do": "join", "name": "Ann", "code": "alice1-secret", "action": "delete", "x": 1}, headers=ORIGIN)
    assert r.json() == VIEW
    assert world.asked == [{"action": "link", "do": "view"}, {"action": "link", "do": "join", "name": "Ann", "code": "alice1-secret"}]
    assert "alice1-secret" not in caplog.text


def test_who_and_from_where(world):
    stranger = _local_client()
    assert stranger.get("/api/links").status_code == stranger.post("/api/links", json={"do": "switch", "on": True}, headers=ORIGIN).status_code == 401
    for headers in ({}, {"origin": "https://elsewhere.example"}, {**ORIGIN, "sec-fetch-site": "cross-site"}):
        assert world.post("/api/links", json={"do": "switch", "on": True}, headers=headers).status_code == 403
    for body in ({}, [], {"do": "view"}, {"do": "rm"}, {"do": 1}):
        assert world.post("/api/links", json=body, headers=ORIGIN).status_code == 400
    for method in ("GET", "POST"):
        assert not main._principals.route_allowed({"p": "x", "role": "household"}, method, "/api/links")
    assert world.asked == []


@pytest.mark.parametrize("answer,status,says", [
    ((409, {"error": "The code isn't valid any more"}), 409, "isn't valid any more"),
    ((503, {"error": "x"}), 503, "isn't running"),
    ((400, {"error": "unknown action"}), 502, "updated or restarted"),        # an older Alice
    ((200, {"ok": True}), 502, "updated or restarted"),
])
def test_when_it_doesnt_work_the_owner_reads_why(world, answer, status, says):
    world.answer = answer
    r = world.post("/api/links", json={"do": "confirm", "id": "link_x"}, headers=ORIGIN)
    assert r.status_code == status and says in r.json()["detail"]
