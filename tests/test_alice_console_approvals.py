"""Approvals through the console's own door: who gets in, what it answers, and the notification (backend/approvals.py)."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps" / "alice-console"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
main = pytest.importorskip("backend.main")
from fastapi.testclient import TestClient  # noqa: E402

from backend import approvals as there, task_alerts as ta  # noqa: E402
from core import approvals as core  # noqa: E402
from test_alice_console_principals import _add_katie, _cookie_for, home  # noqa: E402,F401
from test_alice_console_task_alerts import PHONE, MAC, House as Devices  # noqa: E402


@pytest.fixture
def world(home, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("ALICE_CONSOLE_APPROVALS_DIR", str(tmp_path / "approvals"))
    monkeypatch.setenv("ALICE_CONSOLE_APPROVALS_PUB", str(tmp_path / "ro/approvals.pub"))
    monkeypatch.setattr(main._APPROVALS, "_key", None)
    monkeypatch.setattr(main._TASK_ALERTS, "_read", None)
    main._APPROVALS.prepare()
    _add_katie(home["dir"])
    box = core.Box(tmp_path / "approvals", key=tmp_path / "ro/approvals.pub", writable=lambda p: False)

    def client(who):
        c = TestClient(main.app, base_url="http://10.20.30.177:8089", client=("10.20.30.50", 40000), follow_redirects=False)
        if who:
            c.cookies.set(main.SESSION_COOKIE, _cookie_for(home["dir"], who))
        return c

    page = tmp_path / "page.html"
    page.write_text("<script>alert(1)</script>")
    note = tmp_path / "note.txt"
    note.write_text("hello")
    return box, client, [page, note]


def test_the_way_through_the_door(world):
    box, client, files = world
    r = box.ask(kind="x", title="Send two files?", does="Kim gets them.", files=files, look_first=False)
    c = client("jason")
    assert [v["id"] for v in c.get("/api/approvals").json()["open"]] == [r.id]
    assert c.get("/api/nav/app").json()["yes"] == [{"id": r.id, "title": "Send two files?", "path": f"/approve/{r.id}"}]
    page = c.get(f"/api/approvals/{r.id}/file/01-page.html")
    assert page.headers["content-disposition"].startswith("attachment") and "sandbox" in page.headers["content-security-policy"]
    assert page.headers["content-type"] == "application/octet-stream"
    assert c.get(f"/api/approvals/{r.id}/file/02-note.txt").text == "hello"
    assert c.get(f"/api/approvals/{r.id}/file/..%2frequest.json").status_code == 404
    assert c.post(f"/api/approvals/{r.id}/answer", json={"action": "approve"}).status_code == 400
    assert c.post(f"/api/approvals/{r.id}/answer", json={"action": "approve", "digest": "0" * 64}).status_code == 409
    elsewhere = {"Origin": "https://evil.example"}
    assert c.post(f"/api/approvals/{r.id}/answer", json={"action": "approve", "digest": r.digest}, headers=elsewhere).status_code == 403
    assert box.state(r.id) == "open"
    assert c.post(f"/api/approvals/{r.id}/answer", json={"action": "approve", "digest": r.digest}).json()["state"] == "approved"
    assert c.post(f"/api/approvals/{r.id}/answer", json={"action": "decline", "digest": r.digest}).status_code == 409
    assert box.take(r.id, kind="x").by == "jason"
    assert c.get("/api/approvals").json()["open"] == []


def test_signed_out_and_somebody_else(world):
    box, client, files = world
    his, hers = box.ask(kind="x", title="His", does="d", files=files), box.ask(kind="x", title="Hers", does="d", for_="katie")
    for who, want in ((None, 401), ("katie", 404)):
        c = client(who)
        for method, path in (("GET", ""), ("GET", "/file/02-note.txt"), ("POST", "/answer"), ("POST", "/seen")):
            assert c.request(method, f"/api/approvals/{his.id}{path}", json={"action": "approve", "digest": his.digest} if method == "POST" else None).status_code == want
    k = client("katie")
    assert [v["title"] for v in k.get("/api/approvals").json()["open"]] == ["Hers"]
    assert k.post(f"/api/approvals/{hers.id}/answer", json={"action": "approve", "digest": hers.digest}).status_code == 200
    assert client("jason").get(f"/api/approvals/{hers.id}").status_code == 404
    assert box.state(his.id) == "open" and box.state(hers.id) == "approved"
    out = client(None).get(f"/approve/{his.id}")
    assert out.status_code == 302 and out.headers["location"] == f"/login?next=/approve/{his.id}"


def test_off_without_the_folder(world, monkeypatch):
    _box, client, _ = world
    monkeypatch.delenv("ALICE_CONSOLE_APPROVALS_DIR")
    assert client("jason").get("/api/approvals").json() == {"on": False, "open": []}
    assert client("jason").get("/api/nav/app").json()["yes"] == []


def test_opened_is_told(world):
    box, client, _ = world
    r = box.ask(kind="x", title="T", does="d")
    assert not box.told(r.id)
    client("jason").post(f"/api/approvals/{r.id}/seen", json={})
    assert box.told(r.id)


# -- the notification ---------------------------------------------------------------------


def ask(n=1, look=True, urgent=False):
    return there.Approvals.task({"id": f"20261228-{n:016x}", "title": "Send a file to Kim?", "does": "Kim gets “Plan.pdf”.", "digest": "ab" * 32,
                                 "look_first": look, "urgent": urgent, "night": False})


def tell(d, *tasks):
    d.alerts.update("jason", list(tasks), book=ta.YES, settle=0.0)
    asyncio.run(d.alerts.send("jason"))


def subscribe(d, endpoint, label):
    from test_alice_console_task_alerts import KEYS

    d.store.upsert("jason", {"endpoint": endpoint, "keys": KEYS}, label)


def test_a_request_is_told_at_once_also_as_the_first_thing_ever(tmp_path, monkeypatch):
    d = Devices(tmp_path, monkeypatch)
    subscribe(d, MAC, "Mac · Chrome")
    tell(d, ask())
    (endpoint, sent), = d.sent
    assert endpoint == MAC and sent["title"] == "Send a file to Kim?" and sent["digest"] == "ab" * 32 and sent["url"].startswith("/approve/")
    assert "Plan.pdf" not in json.dumps(sent), "what he has to look at first isn't on a locked screen"
    assert not d.alerts.reached("jason", ask().id), "a computer isn't a phone: Signal writes, too"
    subscribe(d, PHONE, "iPhone · home-screen app")
    d.now += 1
    tell(d, ask(), ask(2))
    assert d.alerts.reached("jason", ask(2).id)
    # What waits elsewhere, seen for the first time, is known and not told, as before.
    before = len(d.sent)
    d.alerts.update("jason", [ta.Task("review-map", "Look at the map", "/review/map")])
    d.now += 3600
    asyncio.run(d.alerts.send("jason"))
    assert len(d.sent) == before and d.alerts.view("jason")["badge"] == 3


def test_the_buttons_of_the_app(tmp_path, monkeypatch):
    d = Devices(tmp_path, monkeypatch)
    d.key()
    d.apps.register("jason", {"token": "ab" * 32, "topic": "com.example.alice", "team": "ABCDE12345", "sandbox": True})
    d.now += 1
    tell(d, ask(1, look=False), ask(2, look=True))
    one, two = (p for _, _, p in d.pushed)
    assert (one["aps"]["category"], two["aps"]["category"]) == ("ALICE_YES", "ALICE_LOOK")
    assert one["aps"]["alert"]["body"] == "Kim gets “Plan.pdf”." and one["digest"] == "ab" * 32
    assert d.alerts.reached("jason", ask(1).id)
    tell(d, ask(2))                                         # the first one is answered
    assert d.pushed[-1][2]["aps"] == {"badge": 1, "content-available": 1}
    assert [(a["id"], a["buttons"]) for a in d.alerts.view("jason")["alerts"]] == [(ask(2).id, False)]


def test_two_loops_at_once_tell_once(tmp_path, monkeypatch):
    d = Devices(tmp_path, monkeypatch)
    subscribe(d, PHONE, "iPhone · home-screen app")
    d.alerts.update("jason", [ask()], book=ta.YES, settle=0.0)

    async def both():
        await asyncio.gather(d.alerts.send("jason"), d.alerts.send("jason"))

    asyncio.run(both())
    assert len(d.sent) == 1


def test_at_night_only_what_is_urgent(tmp_path, monkeypatch):
    from test_alice_console_task_alerts import at

    d = Devices(tmp_path, monkeypatch)
    subscribe(d, PHONE, "iPhone · home-screen app")
    d.now = at(28, 23, 30)
    tell(d, ask(1), ask(2, urgent=True))
    assert len(d.sent) == 1
    d.now = at(29, 8, 1)
    tell(d, ask(1), ask(2, urgent=True))
    assert len(d.sent) == 2
