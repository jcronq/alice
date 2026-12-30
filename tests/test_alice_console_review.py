"""Review pages in the console, against the real status site on a private
status dir: sign-in, files with byte ranges, and one surface per answer."""
from __future__ import annotations

import base64
import json
import secrets
import sys
import threading
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps/alice-console"))

main = pytest.importorskip("backend.main")
sec = pytest.importorskip("backend.security")
from status_site import review_items  # noqa: E402
from status_site.server import Config, make_server  # noqa: E402

PASSWORD = "correct horse battery"
AUDIO = bytes(range(256)) * 40


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("ALICE_MIND", str(tmp_path / "nomind"))
    cfg = Config(status_dir=tmp_path / "status", surface_dir=tmp_path / "surface",
                 upload_dir=tmp_path / "up", key="site-key", port=0, host="127.0.0.1")
    cfg.status_dir.mkdir()
    (tmp_path / "one.mp3").write_bytes(AUDIO)
    (tmp_path / "plan.pdf").write_bytes(b"%PDF-1.4 x")
    review_items.save(cfg.status_dir, "voice", {
        "title": "Hear her", "summary": "The shopkeeper has a new voice. Two of her lines.",
        "ask": "Is this her?", "approve_does": "She stays.",
        "files": [{"path": str(tmp_path / "one.mp3"), "caption": "Greeting"}, {"path": str(tmp_path / "plan.pdf")}],
    }, new=True)
    srv = make_server(cfg)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    salt = secrets.token_bytes(16)
    (tmp_path / "auth.json").write_text(json.dumps({
        "username": "jason", "hash": _b64(main._scrypt(PASSWORD, salt)), "salt": _b64(salt),
        "session_key": _b64(secrets.token_bytes(32))}))
    (tmp_path / "key").write_text("site-key\n")
    monkeypatch.setattr(main, "AUTH_FILE", tmp_path / "auth.json")
    monkeypatch.setattr(main, "STATUS_KEY_FILE", tmp_path / "key")
    monkeypatch.setattr(main, "STATUS_SITE_URL", f"http://127.0.0.1:{srv.server_address[1]}")
    monkeypatch.setattr(main, "_CHAT_CLIENT", None)
    main.app.dependency_overrides.pop(main.require_session, None)
    sec.LIMITER.reset()
    sec.PRINCIPAL_LIMITER.reset()
    yield cfg
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def client(cfg):
    with TestClient(main.app, client=("127.0.0.1", 40000)) as c:   # one event loop for the shared httpx client
        yield c


@pytest.fixture
def signed_in(client):
    assert client.post("/login", data={"username": "jason", "password": PASSWORD}).status_code == 200
    return client


def surfaces(cfg):
    return sorted(cfg.surface_dir.glob("*.md")) if cfg.surface_dir.is_dir() else []


def file_url(cfg, i=0):
    return f"/api/review/voice/file/{review_items.load(cfg.status_dir, 'voice')['files'][i]['id']}"


def test_signed_out_gets_the_login_page_and_nothing_else(cfg, client):
    r = client.get("/review/voice", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/login?next=/review/voice"
    assert client.get("/?m=r7", follow_redirects=False).headers["location"] == "/login?next=/%3Fm%3Dr7%23chat"
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"
    # Known or not, the answer is the same.
    assert client.get("/review/nothing-here", follow_redirects=False).status_code == 302
    for path in ("/api/review/voice", file_url(cfg)):
        r = client.get(path, headers={"Range": "bytes=0-9"})
        assert r.status_code == 401 and "Hear her" not in r.text
    r = client.post("/api/review/voice/answer", json={"action": "approve", "rev": 1})
    assert r.status_code == 401 and surfaces(cfg) == []


def test_the_key_goes_along_and_stays_here(signed_in, cfg, tmp_path):
    r = signed_in.get("/api/review/voice")
    assert r.status_code == 200 and "site-key" not in r.text
    (tmp_path / "key").write_text("another\n")          # the status site gives it only to who has its key
    r = signed_in.get("/api/review/voice")
    assert r.status_code == 502 and "Hear her" not in r.text


def test_page_and_payload(signed_in, cfg):
    page = signed_in.get("/review/voice")
    assert page.status_code == 200 and 'id="reviewPage"' in page.text and "/review.js?v=" in page.text
    assert signed_in.get("/review/a%2e%2e%2fb").status_code == 404
    d = signed_in.get("/api/review/voice").json()
    assert (d["title"], d["status"], len(d["files"])) == ("Hear her", "open", 2)
    assert "site-key" not in json.dumps(d)
    assert signed_in.get("/api/review/nope").status_code == 404
    assert signed_in.get("/api/review/No_Such").status_code == 404


def test_files_answer_byte_ranges(signed_in, cfg):
    url = file_url(cfg)
    r = signed_in.get(url)
    assert (r.status_code, r.content, r.headers["content-type"]) == (200, AUDIO, "audio/mpeg")
    assert r.headers["accept-ranges"] == "bytes" and "private" in r.headers["cache-control"]
    assert "sandbox" in r.headers["content-security-policy"]
    r = signed_in.get(url, headers={"Range": "bytes=0-1"})       # Safari's first request
    assert (r.status_code, r.content, r.headers["content-range"]) == (206, AUDIO[:2], f"bytes 0-1/{len(AUDIO)}")
    r = signed_in.get(url, headers={"Range": "bytes=5000-"})
    assert (r.status_code, r.content) == (206, AUDIO[5000:])
    assert signed_in.get(url, headers={"Range": "bytes=999999-"}).status_code == 416
    pdf = signed_in.get(file_url(cfg, 1))
    assert pdf.headers["content-type"] == "application/pdf" and "inline" in pdf.headers["content-disposition"]
    assert "sandbox" not in pdf.headers["content-security-policy"]   # Chrome shows no PDF in a sandbox
    for bad in ("1-01-other.mp3", "item.json", "..%2f..%2fitem.json", "1-01-%252e%252e%252fitem.json"):
        assert signed_in.get(f"/api/review/voice/file/{bad}").status_code == 404


def test_an_answer_makes_one_surface(signed_in, cfg):
    def answer(**body):
        return signed_in.post("/api/review/voice/answer", json=body)

    assert answer(action="reject", rev=1).status_code == 400
    assert answer(action="modify", rev=1, notes=" ").status_code == 400
    assert answer(action="approve", rev=7).status_code == 409
    assert surfaces(cfg) == []
    assert answer(action="modify", rev=1, notes="slower").status_code == 200
    again = answer(action="approve", rev=1)
    assert again.status_code == 409 and "settled" in again.json()["detail"]
    (surface,) = surfaces(cfg)
    assert "type: status-review-modify" in surface.read_text() and "slower" in surface.read_text()
    assert signed_in.get("/api/review/voice").json()["status"] == "changes"
    r = signed_in.post("/api/review/voice/answer", json={"action": "approve"}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403


def test_household_accounts_get_no_reviews():
    from backend.principals import route_allowed
    s = {"role": "household", "p": "sam"}
    assert not route_allowed(s, "GET", "/api/review/voice")
    assert not route_allowed(s, "GET", "/api/review/voice/file/1-01-a.mp3")
    assert not route_allowed(s, "POST", "/api/review/voice/answer")


def test_status_site_down(signed_in, monkeypatch):
    monkeypatch.setattr(main, "_CHAT_CLIENT", httpx.AsyncClient(base_url="http://127.0.0.1:9"))
    assert signed_in.get("/api/review/voice").status_code == 502
    assert signed_in.post("/api/review/voice/answer", json={"action": "approve"}).status_code == 502
