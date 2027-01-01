"""Pages in the app, server side: who may, what is refused, and the switch. Everything is invented."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
pytest.importorskip("fastapi")

from tests.test_alice_console_security import LOCAL, _client, _local_client, _login, auth, main  # noqa: E402, F401

from core import pages as core  # noqa: E402

ORIGIN = {"origin": LOCAL}
URL = "/api/pages"


@pytest.fixture
def world(auth, tmp_path, monkeypatch):  # noqa: F811
    """The routes got their folder when the app was loaded: a second app, with the test's."""
    from fastapi import FastAPI
    from types import SimpleNamespace

    from backend import nav, pages as documents
    from starlette.testclient import TestClient

    mind = tmp_path / "mind"
    (mind / "config").mkdir(parents=True)
    monkeypatch.setattr(main, "ALICE_MIND", mind)
    monkeypatch.setattr(main, "REPO_ROOT", Path(__file__).resolve().parents[1])
    fresh = FastAPI()
    docs = documents.Documents(Path(__file__).resolve().parents[1], mind)
    documents.register(fresh, main, main.FRONTEND_DIR, docs)
    old = [r for r in main.app.router.routes if getattr(r, "path", "").startswith(URL)]
    assert len(old) == 7
    at = main.app.router.routes.index(old[0])
    routes = [r for r in main.app.router.routes if r not in old]
    routes[at:at] = [r for r in fresh.router.routes if getattr(r, "path", "").startswith(URL)]
    monkeypatch.setattr(main.app.router, "routes", routes)
    c = _local_client()
    assert _login(c).status_code == 200
    # The list of everything and the old address, with no status site behind them.
    site = FastAPI()
    site.include_router(nav.build_router(lambda: {"role": "owner"}, mind, "http://127.0.0.1:9", lambda: "", docs=docs))
    return SimpleNamespace(c=c, mind=mind, pages=core.Pages(mind), old=TestClient(site))


def do(world, page, what, code=200, **body):
    r = world.c.post(f"{URL}/{page}/{what}", json=body, headers=ORIGIN)
    assert r.status_code == code, r.text
    return r.json()


def test_a_page_from_beginning_to_end(world):
    page = world.c.post(URL, json={"title": "Garden", "text": "Beds.\n\nWater."}, headers=ORIGIN).json()["id"]
    view = world.c.get(f"{URL}/{page}").json()
    assert world.c.get(f"{URL}/{page}", params={"tag": view["tag"]}).json()["same"]
    b = view["blocks"][0]
    after = do(world, page, "edit", block=b["id"], md="Two beds.", base=b["rev"], edit="go-at-it-1", done=True)
    assert after["result"] == {"saved": "here"} and after["page"]["version"] == 2 and "own" not in after["page"]["blocks"][0]
    do(world, page, "comment", text="Which?", key="k-123456", anchor={"parts": [{"block": "b1", "quote": "Two"}]})
    surface = next((world.mind / "inner/surface").glob("*.md")).read_text()
    assert "[b1] Two" in surface and '"version": 2' in surface
    do(world, page, "restore", version=1)
    log = world.c.get(f"{URL}/{page}/versions").json()["versions"]
    assert [(v["n"], v["why"]) for v in log] == [(3, "restore"), (2, "edit"), (1, "created")]
    assert world.c.get(f"{URL}/{page}/versions/2").json()["blocks"][0]["md"] == "Two beds."
    assert world.c.get(URL).json()["pages"][0]["waiting"] == 1


def test_the_agents_own_name(world):
    world.pages.create("Garden", "Beds.")
    assert world.c.get(URL).json()["agent"] == "Alice"
    (world.mind / "personae.yml").write_text("agent:\n  name: Juno\nuser:\n  name: Robin\n")
    assert world.c.get(URL).json()["agent"] == world.c.get(f"{URL}/garden").json()["agent"] == "Juno"
    (world.mind / "personae.yml").write_text("agent: [")
    assert world.c.get(URL).json()["agent"] == "Alice"


def test_what_makes_no_sense_is_refused(world):
    world.pages.create("Garden", "Beds.")
    for what, body, code in [
        ("edit", {"block": "b1", "md": "x", "base": "1", "edit": "go-at-it-1"}, 400), ("edit", {"block": "b1", "md": 5, "base": 1, "edit": "go-at-it-1"}, 400),
        ("edit", {"block": "../b1", "md": "x", "base": 1, "edit": "go-at-it-1"}, 400), ("edit", {"block": "b77", "md": "x", "base": 1, "edit": "go-at-it-1"}, 404),
        ("edit", {"block": "b1", "md": "x" * 50_000, "base": 1, "edit": "go-at-it-1"}, 400), ("comment", {"text": "x", "key": ""}, 400),
        ("seen", {"rev": 1, "ids": "b1"}, 400), ("restore", {"version": 9}, 404), ("unseen", {"key": "x"}, 409), ("offer", {"offer": "o1"}, 409),
        ("nonsense", {}, 404), ("reply", {"comment": "c1"}, 404),
    ]:
        do(world, "garden", what, code=code, **body)
    for path in ("nothing", "..%2f..%2fconfig", "garden/versions/9", "garden/files/..%2Fpage.json", "garden/files/page.json"):
        assert world.c.get(f"{URL}/{path}").status_code == 404, path
    assert world.pages.load("garden")["version"] == 1


def test_passwords_in_a_comment_dont_reach_her(world):
    world.pages.create("Garden", "Beds.")
    do(world, "garden", "comment", text="The password is: hunter2Blue99!", key="k-123456")
    for text in (next((world.mind / "inner/surface").glob("*.md")).read_text(), json.dumps(world.pages.load("garden"))):
        assert "hunter2Blue99" not in text


def test_a_picture_is_only_a_picture(world):
    world.pages.create("Garden", "Beds.")
    world.pages.picture("garden", "beds.png", b"\x89PNG\r\n\x1a\nxx")
    r = world.c.get(f"{URL}/garden/files/beds.png")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png" and "nosniff" in r.headers["x-content-type-options"]
    assert "default-src 'none'" in r.headers["content-security-policy"]
    (world.pages.folder("garden") / "files/beds.png").write_bytes(b"<script>alert(1)</script>")
    assert world.c.get(f"{URL}/garden/files/beds.png").status_code == 404


def test_the_switch(world):
    world.pages.create("Garden", "Beds.")
    (world.mind / "config/alice.config.json").write_text('{"speaking": {"pages": false}}')
    assert world.c.get(URL).json() == {"on": False, "pages": []}
    assert world.old.get("/api/nav/pages").json()["pages"] == []
    assert world.c.get(f"{URL}/garden").status_code == 404
    do(world, "garden", "rename", code=404, title="x")


def test_the_list_and_the_old_address_work_without_a_status_site(world):
    """Reading aloud and old links ask /api/nav/page/<slug>."""
    folder = world.mind / "inner/status"
    folder.mkdir(parents=True)
    (folder / "style.md").write_text("Short words.")
    (folder / "pages.json").write_text('[{"slug": "style", "title": "House style"}, {"slug": "secret", "title": "S", "hidden": true}]')
    (folder / "secret.md").write_text("x")
    world.pages.create("Garden", "Beds.")
    got = world.old.get("/api/nav/pages").json()["pages"]
    assert [(p["slug"], p["doc"]) for p in got] == [("garden", True), ("style", True)] and "hidden" not in got[0]
    assert world.old.get("/api/nav/page/style").json() == {"slug": "style", "markdown": "# House style\n\nShort words.", "doc": True}


def test_nobody_else(world):
    world.pages.create("Garden", "Beds.")
    out = _local_client()
    for path in (URL, f"{URL}/garden", f"{URL}/garden/versions", f"{URL}/garden/files/a.png"):
        assert out.get(path).status_code == 401
    assert out.post(f"{URL}/garden/rename", json={"title": "x"}, headers=ORIGIN).status_code == 401
    for origin in ("https://evil.example", "null"):
        assert world.c.post(f"{URL}/garden/rename", json={"title": "x"}, headers={"origin": origin}).status_code == 403
    assert world.c.post(f"{URL}/garden/rename", content='{"title": "x"}', headers={**ORIGIN, "content-type": "text/plain"}).status_code in (400, 415, 422)
    assert world.pages.load("garden")["title"] == "Garden"
