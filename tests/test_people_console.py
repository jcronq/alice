"""The console and the record of the people: who may come in, as what, and the owner's changes to it."""

from __future__ import annotations

import json
import time

import pytest

from tests.test_alice_console_principals import _add_katie, _client, _cookie_for, _home_client, home, main, pr, sec  # noqa: F401

bp = pytest.importorskip("backend.people")
core = bp.core()
edit = __import__("alice_console_people.edit", fromlist=["x"])

RECORD = {
    "owner": "jason",
    "people": {
        "jason": {"ring": "home admins", "home_admin": True, "ways_in": {"console": "jason", "signal": "+15550000001"}},
        "katie": {"ring": "home admins", "home_admin": True, "ways_in": {"console": "katie", "signal": "+15550000002"}},
    },
}
ORIGIN = {"origin": "https://console.jcronq.com"}


@pytest.fixture
def world(home, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(main, "ALICE_MIND", tmp_path / "mind")
    _add_katie(home["dir"])
    path = core.file_in(main.ALICE_MIND)
    path.parent.mkdir(parents=True)

    def write(mode, **changes):
        doc = json.loads(json.dumps(RECORD))
        for pid, body in changes.items():
            doc["people"][pid] = {**doc["people"].get(pid, {}), **body}
        path.write_text(json.dumps({"mode": mode, **doc}))
        core.at(main.ALICE_MIND).on_difference = lambda *a: write.told.append(a)

    write.told, write.dir, write.path = [], home["dir"], path
    return write


def signed_in(world, pid, at=None):
    c = _home_client()
    c.cookies.set(main.SESSION_COOKIE, _cookie_for(world.dir, pid, at))
    return c


def seen(world):
    return edit.digest(world.path.read_text())


@pytest.mark.parametrize("mode", [None, "off", "compare", "on"])
def test_with_a_record_that_says_the_same_nothing_changes(world, mode):
    if mode:
        world(mode)
    assert [signed_in(world, p).get("/api/me").json()["role"] for p in ("jason", "katie")] == ["owner", "household"]
    assert signed_in(world, "katie").get("/api/config").status_code == 403
    assert world.told == []


def test_removed_is_out_with_the_next_request(world):
    world("on")
    c = signed_in(world, "katie")
    assert c.get("/api/me").status_code == 200
    world("on", katie={"removed": "2030-01-01"})
    assert c.get("/api/me").status_code == 401
    assert main._signed_in("katie") is None and main._principal_for_username("katie") is None
    assert not pr.route_allowed({"role": bp.OUT, "p": "katie"}, "GET", "/api/me")
    assert signed_in(world, "jason").get("/api/me").status_code == 200


def test_a_closed_account_gets_no_session(world):
    world("on", jason={"ways_in": {"console": "jason"}}, katie={"blocked": True, "ways_in": {"console": "katie"}})
    p = main._principals_map()["katie"]
    with pytest.raises(main.HTTPException) as e:
        main._issue_session(type("R", (), {"cookies": {}, "headers": {}, "url": None})(), None, {}, p)
    assert e.value.status_code == 403


def test_on_compare_the_old_list_counts(world):
    world("compare", katie={"removed": "2030-01-01"})
    assert signed_in(world, "katie").get("/api/me").status_code == 200
    assert world.told == [("the account katie", "household", "out")]


def test_there_is_only_one_owner(world):
    (world.dir / "principals.yaml").write_text("principals:\n  jason: {role: owner, primary: true}\n  katie: {role: owner}\n")
    pr.REGISTRY.clear()
    c = signed_in(world, "katie")
    assert c.get("/api/me").json()["role"] == "owner"
    world("on")
    assert c.get("/api/me").json()["role"] == "household" and c.get("/api/people").status_code == 403


def test_with_a_broken_record_only_the_first_account_gets_in(world):
    world.path.write_text("mode: on\npeople: [")
    assert signed_in(world, "katie").get("/api/me").status_code == 401
    j = signed_in(world, "jason")
    assert j.get("/api/me").json()["role"] == "owner"
    assert j.get("/api/people").json()["broken"]


def test_a_host_without_the_folder_goes_by_its_own_list(world, monkeypatch):
    world("on", katie={"removed": "2030-01-01"})
    monkeypatch.setattr(bp, "core", lambda: None)
    assert signed_in(world, "katie").get("/api/me").status_code == 200


# -- the owner's changes ---------------------------------------------------------------------------


def test_the_owner_changes_it_after_a_fresh_sign_in(world):
    world("on")
    j = signed_in(world, "jason")
    got = j.get("/api/people").json()
    assert got["owner"] == "jason" and got["seen"] == seen(world) and "game player" in got["catalogue"]["roles"]
    r = j.post("/api/people/change", json={"seen": got["seen"], "do": "add", "id": "una", "fields": {"name": "Una", "roles": ["game player"]}}, headers=ORIGIN)
    assert r.status_code == 200 and r.json()["seen"] == seen(world)
    assert core.at(main.ALICE_MIND).record.people["una"].roles == ("game player",)
    assert j.post("/api/people/change", json={"seen": got["seen"], "do": "remove", "id": "una"}, headers=ORIGIN).status_code == 409
    assert j.post("/api/people/change", json={"seen": seen(world), "do": "remove", "id": "una"}, headers=ORIGIN).status_code == 200
    again = j.post("/api/people/change", json={"seen": seen(world), "do": "add", "id": "una"}, headers=ORIGIN)
    assert again.status_code == 400 and "never given again" in again.json()["detail"]
    assert j.post("/api/people/change", json={"seen": seen(world), "do": "mode", "mode": "off"}, headers=ORIGIN).status_code == 200
    assert core.at(main.ALICE_MIND).mode == "off"


def test_nobody_else_and_not_with_an_old_sign_in(world):
    world("on")
    before = world.path.read_bytes()
    what = {"seen": seen(world), "do": "remove", "id": "katie"}
    post = lambda c, headers=ORIGIN: c.post("/api/people/change", json=what, headers=headers).status_code  # noqa: E731
    assert signed_in(world, "katie").get("/api/people").status_code == 403 and post(signed_in(world, "katie")) == 403
    assert post(signed_in(world, "jason", at=time.time() - sec.FRESH_AUTH_S - 5)) == 403
    assert post(signed_in(world, "jason"), {}) == 403 and post(signed_in(world, "jason"), {"origin": "https://evil.example"}) == 403
    assert post(_home_client()) in (401, 403)
    lan = _client()                                    # plain http
    lan.cookies.set(main.SESSION_COOKIE, _cookie_for(world.dir, "jason"))
    assert post(lan, {"origin": "http://10.20.30.177:8089"}) == 403
    assert world.path.read_bytes() == before


def test_without_a_file_there_is_nothing_to_change(world):
    j = signed_in(world, "jason")
    assert j.get("/api/people").json() == {"there": False, "mode": "off"}
    assert j.post("/api/people/change", json={"do": "mode", "mode": "on"}, headers=ORIGIN).status_code == 404
