"""alice-console: a sign-out ends the session on the server (backend/ended.py).
Two browsers and a stream: test_alice_console_isolation_data.py."""
from __future__ import annotations

import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps" / "alice-console"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

main = pytest.importorskip("backend.main")
from starlette.testclient import TestClient  # noqa: E402

from backend import ended  # noqa: E402
from test_alice_console_principals import _add_katie, _b64, home, pr  # noqa: E402,F401

NAME = main.SESSION_COOKIE


@pytest.fixture
def house(home):  # noqa: F811
    _add_katie(home["dir"])
    pr.REGISTRY.clear()
    return home["dir"]


def cookie(d: Path, who: str, nonce: str, **claims) -> str:
    a = json.loads((d / "auth.json" if who == "jason" else d / f"users/{who}/auth.json").read_text())
    now = int(time.time())
    return main._sign_session(main._b64d(a["session_key"]),
                              {"u": a["username"], "p": who, "iat": now, "exp": now + 3600, "nonce": nonce, "at": now, **claims})


def browser(value: str | None = None) -> TestClient:
    c = TestClient(main.app, base_url="http://10.20.30.177:8089", client=("10.20.30.50", 40000), follow_redirects=False)
    if value:
        c.cookies.set(NAME, value)
    return c


def status(value: str) -> int:
    return browser(value).get("/api/me").status_code


def test_only_that_session_ends(house):
    mine, tablet, his = cookie(house, "katie", "a"), cookie(house, "katie", "b"), cookie(house, "jason", "a")
    r = browser(mine).post("/logout")
    assert r.status_code == 200 and f'{NAME}=""' in r.headers["set-cookie"]
    assert [status(x) for x in (mine, tablet, his)] == [401, 200, 200]      # his has the same nonce, and isn't hers
    assert stat.S_IMODE(ended.path(main.AUTH_FILE).stat().st_mode) == 0o600
    assert "katie" not in ended.path(main.AUTH_FILE).read_text()


def test_signing_out_without_a_session_writes_nothing(house):
    for value in (None, "x.y", cookie(house, "katie", "a", exp=1)):
        assert browser(value).post("/logout").status_code == 200
    assert not ended.path(main.AUTH_FILE).exists()


def _again(c: TestClient, who: str, monkeypatch) -> str:
    """Prove once more who it is, as before a delicate change: the browser gets a new cookie."""
    monkeypatch.setattr(main, "_password_ok", lambda auth, pw: pw == "right" and bool(auth.get("username")))
    r = c.post("/login", data={"username": who, "password": "right"})
    assert r.status_code == 200, r.text
    return r.cookies[NAME]


def test_a_renewed_cookie_is_the_same_session(house, monkeypatch):
    """Else the one from before the renewal, copied, would go on after the sign-out."""
    first = cookie(house, "katie", "a")
    c = browser(first)
    second = _again(c, "katie", monkeypatch)
    assert second != first and [status(first), status(second)] == [200, 200]
    assert browser(second).post("/logout").status_code == 200
    assert [status(first), status(second)] == [401, 401]
    third = _again(browser(second), "katie", monkeypatch)       # a new sign-in is a new session
    assert status(third) == 200 and [status(first), status(second)] == [401, 401]


def test_somebody_else_signing_in_there_ends_the_one_before(house, monkeypatch):
    hers = cookie(house, "katie", "a")
    his = _again(browser(hers), "jason", monkeypatch)
    assert [status(hers), status(his)] == [401, 200]


def test_the_list_forgets_what_has_run_out(house):
    f = ended.path(main.AUTH_FILE)
    f.write_text(json.dumps({"long ago": time.time() - 1, "not yet": time.time() + 1000}))
    browser(cookie(house, "katie", "a")).post("/logout")
    left = json.loads(f.read_text())
    assert "long ago" not in left and "not yet" in left and len(left) == 2
    assert max(left.values()) >= time.time() + main.SESSION_TTL_SECONDS - 60


@pytest.mark.parametrize("junk", ["", "[]", "{nonsense", '{"a": "b"}'])
def test_a_broken_list_lets_nobody_back_in_and_locks_nobody_out(house, junk):
    old, f = cookie(house, "katie", "a", iat=int(time.time()) - 100), ended.path(main.AUTH_FILE)
    f.write_text(junk)
    os.utime(f, (time.time() - 50, time.time() - 50))
    new = cookie(house, "katie", "b")
    assert [status(old), status(new)] == [401, 200]
    browser(new).post("/logout")                                # written anew
    assert [status(old), status(new), status(cookie(house, "katie", "c"))] == [401, 401, 200]


def test_a_sign_out_that_cant_be_written_says_so(house, monkeypatch):
    def full(*_a):
        raise OSError("no space")

    monkeypatch.setattr(main._security, "write_private_json", full)
    r = browser(cookie(house, "katie", "a")).post("/logout")
    assert r.status_code == 500 and f'{NAME}=""' in r.headers["set-cookie"]
