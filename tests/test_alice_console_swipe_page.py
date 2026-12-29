"""The swipe-keyboard page behind the console's sign-in."""
from __future__ import annotations

import base64
import json
import secrets
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps/alice-console"))
main = pytest.importorskip("backend.main")
sec = pytest.importorskip("backend.security")

PASSWORD = "correct horse battery"


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


@pytest.fixture
def client(tmp_path, monkeypatch):
    d = tmp_path / "swipe"
    (d / "decoder").mkdir(parents=True)
    (d / "index.html").write_text("<title>Swipe</title>")
    (d / "decoder/lm.js").write_text("export {}")
    (d / "personal.json").write_text('{"uni":[]}')
    (d / "notes.txt").write_text("no")
    (tmp_path / "secret.json").write_text("no")
    salt = secrets.token_bytes(16)
    (tmp_path / "auth.json").write_text(json.dumps({
        "username": "jason", "hash": _b64(main._scrypt(PASSWORD, salt)), "salt": _b64(salt),
        "session_key": _b64(secrets.token_bytes(32))}))
    monkeypatch.setattr(main, "AUTH_FILE", tmp_path / "auth.json")
    monkeypatch.setenv("ALICE_CONSOLE_SWIPE_DIR", str(d))
    main.app.dependency_overrides.pop(main.require_session, None)
    sec.LIMITER.reset()
    sec.PRINCIPAL_LIMITER.reset()
    with TestClient(main.app, client=("127.0.0.1", 40000)) as c:
        yield c


def test_signed_out_gets_the_login_page_and_no_files(client):
    r = client.get("/swipe/", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/login?next=/swipe/"
    for path in ("/swipe/personal.json", "/swipe/decoder/lm.js", "/swipe/nothing.js"):
        assert client.get(path, follow_redirects=False).status_code == 401


def test_signed_in(client):
    assert client.post("/login", data={"username": "jason", "password": PASSWORD}).status_code == 200
    r = client.get("/swipe/")
    assert r.status_code == 200 and "Swipe" in r.text and "script-src 'self'" in r.headers["content-security-policy"]
    r = client.get("/swipe/decoder/lm.js")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/javascript")
    assert client.get("/swipe/decoder/lm.js", headers={"If-None-Match": r.headers["etag"]}).status_code in (200, 304)
    for bad in ("notes.txt", "%2e%2e/secret.json", "..%2fsecret.json", "decoder/", "x/lm.js"):
        assert client.get(f"/swipe/{bad}").status_code == 404


def test_household_accounts_get_no_files():
    from backend.principals import route_allowed
    s = {"role": "household", "p": "sam"}
    assert not route_allowed(s, "GET", "/swipe/personal.json") and not route_allowed(s, "GET", "/swipe/lm.bin")


def test_the_movement_page_is_behind_the_same_door(client, tmp_path, monkeypatch):
    d = tmp_path / "move"
    d.mkdir()
    (d / "index.html").write_text("<title>How I move</title>")
    (d / "move.js").write_text("export {}")
    monkeypatch.setenv("ALICE_CONSOLE_MOVE_DIR", str(d))
    r = client.get("/move/", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/login?next=/move/"
    assert client.get("/move/move.js").status_code == 401
    assert client.post("/login", data={"username": "jason", "password": PASSWORD}).status_code == 200
    assert "How I move" in client.get("/move/").text
    assert client.get("/move/move.js").status_code == 200
    assert client.get("/move/personal.json").status_code == 404
