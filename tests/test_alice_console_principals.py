"""alice-console multi-user auth: principals.yaml, per-principal credentials,
lossless migration of the original single user, server-side role gate,
initial-password rules, and per-principal chat threads.

Security-sensitive: every test here is a property that must hold, not a
snapshot of today's behaviour."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

main = pytest.importorskip("backend.main")
sec = pytest.importorskip("backend.security")
pr = pytest.importorskip("backend.principals")

JASON_PW = "correct horse battery"
KATIE_NEW_PW = "katie's own passphrase"
LAN = ("10.20.30.50", 40000)
PUBLIC_IP = ("203.0.113.9", 40000)
LOOPBACK = ("127.0.0.1", 40000)


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _auth_doc(username: str, password: str, **extra) -> dict:
    salt = secrets.token_bytes(16)
    return {
        "username": username,
        "hash": _b64(main._scrypt(password, salt)),
        "salt": _b64(salt),
        "session_key": _b64(secrets.token_bytes(32)),
        **extra,
    }


def _legacy_cookie(auth: dict, **override) -> str:
    """A cookie exactly as the pre-multi-user console minted it."""
    now = int(time.time())
    payload = {"u": auth["username"], "iat": now, "exp": now + 3600, "nonce": "abc", **override}
    return main._sign_session(_b64d(auth["session_key"]), payload)


PRINCIPALS_YAML = """principals:
  jason:
    role: owner
    primary: true
    display_name: Jason
  katie:
    role: household
    display_name: Katie
"""


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Jason's pre-existing single-user install + a passkey, then Katie
    added the supported way (scripts/add_principal.py)."""
    d = tmp_path / "cfg"
    d.mkdir()
    jason = _auth_doc("jason", JASON_PW, password_changed="2026-12-19T21:10:00+00:00")
    (d / "auth.json").write_text(json.dumps(jason))
    (d / "passkeys.json").write_text(json.dumps({
        "user_id": _b64(b"j" * 32),
        "credentials": [{"id": "JASONCRED", "public_key": "x", "sign_count": 3,
                         "rp_id": "console.jcronq.com", "label": "Jason's iPhone",
                         "created": "2026-12-20", "last_used": None}],
    }))
    os.chmod(d / "auth.json", 0o600)
    os.chmod(d / "passkeys.json", 0o600)
    before = {n: (d / n).read_bytes() for n in ("auth.json", "passkeys.json")}
    monkeypatch.setattr(main, "AUTH_FILE", d / "auth.json")
    monkeypatch.delenv("ALICE_CONSOLE_PRINCIPALS", raising=False)
    main.app.dependency_overrides.pop(main.require_session, None)
    pr.REGISTRY.clear()
    sec.LIMITER.reset()
    sec.CHALLENGES.clear()
    yield {"dir": d, "jason": jason, "before": before}
    pr.REGISTRY.clear()
    sec.LIMITER.reset()
    sec.CHALLENGES.clear()


def _add_katie(d: Path, *extra: str) -> str:
    out = subprocess.run(
        [sys.executable, str(_CONSOLE_DIR / "scripts" / "add_principal.py"), "katie",
         "--display-name", "Katie", "--auth", str(d / "auth.json"), *extra],
        capture_output=True, text=True, timeout=60,
    )
    assert out.returncode == 0, out.stderr
    pr.REGISTRY.clear()
    return next(l.split(":", 1)[1].strip() for l in out.stdout.splitlines() if l.startswith("password"))


def _client(peer=LAN, base="http://10.20.30.177:8089") -> TestClient:
    return TestClient(main.app, base_url=base, client=peer)


def _login(c, user, pw, **kw):
    return c.post("/login", data={"username": user, "password": pw}, **kw)


def _katie_session(home) -> TestClient:
    """Katie after first sign-in on the LAN and setting her own password."""
    pw = _add_katie(home["dir"])
    c = _client()
    assert _login(c, "katie", pw).status_code == 200
    r = c.post("/api/account/password", json={"current": pw, "new": KATIE_NEW_PW})
    assert r.status_code == 200, r.text
    return c


# ─── 1. lossless migration of the original user ──────────────────────


def test_jason_legacy_cookie_still_accepted_without_and_with_principals_file(home):
    cookie = _legacy_cookie(home["jason"])
    c = _client()
    c.cookies.set(main.SESSION_COOKIE, cookie)
    assert c.get("/api/me").json()["role"] == "owner"
    _add_katie(home["dir"])
    c2 = _client()
    c2.cookies.set(main.SESSION_COOKIE, cookie)
    me = c2.get("/api/me").json()
    assert me["principal"] == "jason" and me["role"] == "owner" and me["must_change_password"] is False
    # Jason's original files: byte-for-byte untouched by adding Katie.
    for n, b in home["before"].items():
        assert (home["dir"] / n).read_bytes() == b, n


def test_jason_password_and_owner_routes_unchanged_after_adding_katie(home):
    _add_katie(home["dir"])
    c = _client()
    r = _login(c, "jason", JASON_PW)
    assert r.status_code == 200 and r.json()["redirect"] == "/"
    me = c.get("/api/me").json()
    assert me["role"] == "owner" and me["username"] == "jason"
    # Owner-only routes: not refused by the role gate.
    for path in ("/api/config", "/api/credentials"):
        assert c.get(path).status_code != 403, path
    assert c.get("/api/account/passkeys").json()["passkeys"][0]["label"] == "Jason's iPhone"


def test_legacy_cookie_without_p_only_checked_against_primary(home):
    pw = _add_katie(home["dir"])
    katie = json.loads((home["dir"] / "users/katie/auth.json").read_text())
    # A p-less cookie signed with Katie's key: legacy cookies were only
    # ever the primary's, so this must not verify as anyone.
    forged = main._sign_session(_b64d(katie["session_key"]),
                                {"u": "katie", "iat": 1, "exp": int(time.time()) + 99, "nonce": "n"})
    c = _client()
    c.cookies.set(main.SESSION_COOKIE, forged)
    assert c.get("/api/me").status_code == 401
    assert pw  # (used)


# ─── 2. cross-principal forgery ───────────────────────────────────────


def test_cookie_claims_cannot_cross_principals(home):
    _add_katie(home["dir"])
    katie = json.loads((home["dir"] / "users/katie/auth.json").read_text())
    jason = home["jason"]
    exp = int(time.time()) + 99
    cases = [
        # Katie's key, claims to be Jason.
        main._sign_session(_b64d(katie["session_key"]), {"u": "jason", "p": "jason", "exp": exp}),
        # Katie's key, p=katie but u=jason (privilege via username).
        main._sign_session(_b64d(katie["session_key"]), {"u": "jason", "p": "katie", "exp": exp}),
        # Jason's key, p=katie (would make Jason "Katie": must not verify).
        main._sign_session(_b64d(jason["session_key"]), {"u": "katie", "p": "katie", "exp": exp}),
        # Unknown principal.
        main._sign_session(_b64d(jason["session_key"]), {"u": "jason", "p": "mike", "exp": exp}),
        # Non-string p.
        main._sign_session(_b64d(jason["session_key"]), {"u": "jason", "p": ["jason"], "exp": exp}),
    ]
    for cookie in cases:
        c = _client()
        c.cookies.set(main.SESSION_COOKIE, cookie)
        assert c.get("/api/me").status_code == 401, cookie
        assert c.get("/api/config").status_code == 401


def test_sessions_are_per_principal(home):
    kc = _katie_session(home)
    jc = _client(("10.20.30.60", 1))
    assert _login(jc, "jason", JASON_PW).status_code == 200
    # Katie signs out everywhere: Jason is unaffected, and vice versa.
    assert kc.post("/api/account/sessions/revoke").status_code == 200
    assert jc.get("/api/me").status_code == 200 and kc.get("/api/me").status_code == 200
    assert jc.post("/api/account/sessions/revoke").status_code == 200
    assert kc.get("/api/me").json()["principal"] == "katie"
    # Katie's password change never touches Jason's auth.json.
    assert json.loads((home["dir"] / "auth.json").read_text())["hash"] == home["jason"]["hash"]


# ─── 3. initial password: LAN only, once, expires, change-password only ──


def test_initial_password_lan_only(home):
    pw = _add_katie(home["dir"])
    tunnel = _client(PUBLIC_IP, base="https://console.jcronq.com")
    assert _login(tunnel, "katie", pw).status_code == 401
    via_cf_headers = _client(LOOPBACK)
    assert _login(via_cf_headers, "katie", pw, headers={"cf-ray": "x", "cf-connecting-ip": "203.0.113.9"}).status_code == 401
    lan_host_but_public_ip = _client(PUBLIC_IP)
    assert _login(lan_host_but_public_ip, "katie", pw).status_code == 401
    sec.LIMITER.reset()
    lan = _client()
    r = _login(lan, "katie", pw)
    assert r.status_code == 200 and r.json()["redirect"] == "/#account"


def test_initial_password_session_can_only_change_password(home):
    pw = _add_katie(home["dir"])
    c = _client()
    _login(c, "katie", pw)
    me = c.get("/api/me").json()
    assert me["must_change_password"] is True and me["role"] == "household"
    for method, path in [("GET", "/api/chat"), ("GET", "/api/chat/stream"),
                         ("GET", "/api/account/passkeys"), ("POST", "/api/account/sessions/revoke"),
                         ("POST", "/api/account/passkeys/register/options"), ("GET", "/api/config")]:
        assert c.request(method, path).status_code == 403, path
    old_cookie = c.cookies.get(main.SESSION_COOKIE)
    assert c.post("/api/account/password", json={"current": pw, "new": KATIE_NEW_PW}).status_code == 200
    assert c.get("/api/me").json()["must_change_password"] is False
    assert c.get("/api/account/passkeys").status_code == 200
    stored = json.loads((home["dir"] / "users/katie/auth.json").read_text())
    assert "initial_password" not in stored
    # The initial-password cookie is dead; the initial password is dead.
    stale = _client()
    stale.cookies.set(main.SESSION_COOKIE, old_cookie)
    assert stale.get("/api/me").status_code == 401
    assert _login(_client(), "katie", pw).status_code == 401
    # Her own password now works through the tunnel too (Access in front).
    sec.LIMITER.reset()
    assert _login(_client(PUBLIC_IP, base="https://console.jcronq.com"), "katie", KATIE_NEW_PW).status_code == 200


def test_initial_password_expires(home):
    pw = _add_katie(home["dir"])
    f = home["dir"] / "users/katie/auth.json"
    doc = json.loads(f.read_text())
    doc["initial_password"]["expires"] = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    f.write_text(json.dumps(doc))
    assert _login(_client(), "katie", pw).status_code == 401


def test_add_principal_files_and_refusals(home):
    d = home["dir"]
    pw = _add_katie(d)
    assert len(pw) >= 12
    for f in (d / "users/katie/auth.json",):
        assert (f.stat().st_mode & 0o077) == 0
    assert (d / "users").stat().st_mode & 0o077 == 0
    ps = pr.parse((d / "principals.yaml").read_text(), "jason")
    assert ps["jason"].primary and ps["jason"].is_owner and ps["katie"].role == "household"
    script = str(_CONSOLE_DIR / "scripts" / "add_principal.py")
    for args in (["katie"], ["jason"], ["Katie"], ["../x"]):
        r = subprocess.run([sys.executable, script, *args, "--auth", str(d / "auth.json")],
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 2, args
    # --reset: new password + new session key, role kept, Jason untouched.
    before = json.loads((d / "users/katie/auth.json").read_text())
    pw2 = _add_katie(d, "--reset")
    after = json.loads((d / "users/katie/auth.json").read_text())
    assert pw2 != pw and after["session_key"] != before["session_key"]
    assert pr.parse((d / "principals.yaml").read_text(), "jason")["katie"].role == "household"
    for n, b in home["before"].items():
        assert (d / n).read_bytes() == b


# ─── 4. role gate (server-side) ───────────────────────────────────────

OWNER_ONLY = [
    ("GET", "/api/config"), ("GET", "/api/config/model.yml"), ("POST", "/api/config/model.yml/apply"),
    ("GET", "/api/config/principals/structured"), ("POST", "/api/config/principals/apply"),
    ("GET", "/api/services"), ("POST", "/api/services/alice/restart"), ("POST", "/api/alice/restart"),
    ("GET", "/api/credentials"), ("POST", "/api/credentials/GH_TOKEN"),
    ("GET", "/api/inference/state"), ("GET", "/api/inference/history"), ("GET", "/api/inference/cache"),
    ("GET", "/api/models"), ("GET", "/api/model-options"),
    ("GET", "/api/nav/tasks"), ("GET", "/api/nav/activity"), ("GET", "/api/nav/pages"),
    ("GET", "/api/nav/about"), ("GET", "/api/nav/usage"),
    ("POST", "/api/chat/mutate"), ("POST", "/api/chat/cancel-queued"),
    ("GET", "/api/voice/speakers"), ("PUT", "/api/voice/speakers/katie"), ("DELETE", "/api/voice/speakers/jason"),
    ("GET", "/api/voice/clips"), ("DELETE", "/api/voice/clips"), ("GET", "/api/voice/clusters"),
    ("GET", "/api/voice/transcripts"), ("POST", "/api/voice/voice"), ("GET", "/api/voice/voices"),
    ("POST", "/api/voice/counsel/decide"), ("POST", "/api/voice/table/classify"),
    ("GET", "/api/push/subscriptions"), ("POST", "/api/push/subscribe"), ("POST", "/api/push/test"),
    ("GET", "/api/chat/"), ("GET", "/api/me/"), ("GET", "/api/some-future-route"),
]


def test_household_refused_everything_owner_only(home):
    c = _katie_session(home)
    for method, path in OWNER_ONLY:
        r = c.request(method, path)
        assert r.status_code == 403, (method, path, r.status_code)


def test_household_allowed_routes_reach_handlers(home):
    c = _katie_session(home)
    assert c.get("/api/me").json() | {} and c.get("/api/me").json()["role"] == "household"
    assert c.get("/api/account/passkeys").status_code == 200
    assert c.get("/api/voice/status").status_code == 200


def test_route_allowed_table():
    owner = {"role": "owner"}
    hh = {"role": "household"}
    ic = {"role": "owner", "ic": 1}
    assert pr.route_allowed(owner, "POST", "/api/config/model.yml/apply")
    assert not pr.route_allowed(hh, "POST", "/api/config/model.yml/apply")
    assert pr.route_allowed(hh, "POST", "/api/chat") and pr.route_allowed(hh, "HEAD", "/api/chat")
    assert not pr.route_allowed(hh, "DELETE", "/api/chat")
    assert not pr.route_allowed(hh, "POST", "/api/chat/mutate")
    assert not pr.route_allowed(hh, "GET", "/api/chat/attachments/")
    assert not pr.route_allowed(ic, "GET", "/api/config")  # ic wins even for an owner
    assert pr.route_allowed(ic, "POST", "/api/account/password")
    assert not pr.route_allowed(None, "GET", "/api/me")
    assert not pr.route_allowed({"role": "admin"}, "GET", "/api/config")


def test_principals_file_validation():
    ok = pr.parse(PRINCIPALS_YAML, "jason")
    assert ok["katie"].chat_thread == "katie" and ok["jason"].chat_thread == ""
    bad = [
        "principals: {}",
        "principals:\n  jason: {role: owner}\n",                                   # no primary
        "principals:\n  a: {role: owner, primary: true}\n  b: {role: owner, primary: true}\n",
        "principals:\n  jason: {role: household, primary: true}\n",              # primary not owner
        "principals:\n  jason: {role: root, primary: true}\n",
        "principals:\n  Jason: {role: owner, primary: true}\n",
        "principals:\n  owner: {role: owner, primary: true}\n  jason: {role: household}\n",  # shadows login
        "principals:\n  j: {role: owner, primary: 'yes'}\n",
        "- not a mapping",
        "{{{",
    ]
    for text in bad:
        with pytest.raises(pr.PrincipalsError):
            pr.parse(text, "jason")


def test_broken_principals_file_fails_safe_to_primary_only(home):
    pw = _add_katie(home["dir"])
    (home["dir"] / "principals.yaml").write_text("principals:\n  katie: {role: owner, primary: true}\n  x: [\n")
    pr.REGISTRY.clear()
    assert _login(_client(), "katie", pw).status_code == 401
    sec.LIMITER.reset()
    c = _client()
    assert _login(c, "jason", JASON_PW).status_code == 200
    assert c.get("/api/me").json()["role"] == "owner"


def test_demotion_and_removal_take_effect_without_restart(home):
    c = _katie_session(home)
    f = home["dir"] / "principals.yaml"
    f.write_text(PRINCIPALS_YAML.replace("katie:\n    role: household", "katie:\n    role: household"))
    assert c.get("/api/me").status_code == 200
    time.sleep(0.01)
    f.write_text("principals:\n  jason: {role: owner, primary: true}\n# katie removed\n")
    assert c.get("/api/me").status_code == 401


def test_unknown_user_same_response(home):
    _add_katie(home["dir"])
    a = _login(_client(), "nobody", "x" * 12)
    b = _login(_client(("10.20.30.61", 1)), "katie", "x" * 12)
    assert a.status_code == b.status_code == 401 and a.json() == b.json()


# ─── 5. passkeys are per principal ───────────────────────────────────


def test_passkey_stores_are_per_principal(home):
    c = _katie_session(home)
    assert c.get("/api/account/passkeys").json()["passkeys"] == []
    assert c.post("/api/account/passkeys/JASONCRED/delete").status_code == 404
    assert (home["dir"] / "passkeys.json").read_bytes() == home["before"]["passkeys.json"]


try:
    import webauthn  # noqa: F401
    from test_alice_console_security import SoftAuthenticator
except Exception:  # pragma: no cover
    SoftAuthenticator = None


@pytest.mark.skipif(SoftAuthenticator is None, reason="py_webauthn not installed")
def test_katie_passkey_registers_to_her_and_logs_in_as_her(home):
    base = "http://localhost:8189"
    _katie_session(home)
    c = _client(LOOPBACK, base=base)
    assert _login(c, "katie", KATIE_NEW_PW).status_code == 200
    a = SoftAuthenticator()
    opts = c.post("/api/account/passkeys/register/options").json()
    assert opts["user"]["name"] == "katie"
    r = c.post("/api/account/passkeys/register/verify", json={"credential": a.create(opts, base), "label": "Katie's phone"})
    assert r.status_code == 200, r.text
    kstore = json.loads((home["dir"] / "users/katie/passkeys.json").read_text())
    assert [x["label"] for x in kstore["credentials"]] == ["Katie's phone"]
    assert (home["dir"] / "passkeys.json").read_bytes() == home["before"]["passkeys.json"]
    fresh = _client(LOOPBACK, base=base)
    lo = fresh.post("/login/passkey/options").json()
    assert fresh.post("/login/passkey/verify", json=a.get(lo, base)).status_code == 200
    assert fresh.get("/api/me").json()["principal"] == "katie"
    assert fresh.get("/api/config").status_code == 403


@pytest.mark.skipif(SoftAuthenticator is None, reason="py_webauthn not installed")
def test_register_challenge_bound_to_principal(home):
    base = "http://localhost:8189"
    _katie_session(home)
    jc = _client(LOOPBACK, base=base)
    kc = _client(("::1", 1), base=base)
    assert _login(jc, "jason", JASON_PW).status_code == 200
    assert _login(kc, "katie", KATIE_NEW_PW).status_code == 200
    a = SoftAuthenticator()
    opts = jc.post("/api/account/passkeys/register/options").json()
    # Katie's session finishing Jason's ceremony: refused.
    r = kc.post("/api/account/passkeys/register/verify", json={"credential": a.create(opts, base)})
    assert r.status_code == 400


# ─── 6. chat: Katie's own thread, never Jason's ──────────────────────


class _FakeStatusSite:
    def __init__(self, rows=None):
        self.calls = []
        self.rows = rows or []

    async def post(self, path, json=None, data=None, files=None, params=None, **kw):
        self.calls.append(("POST", path, json if json is not None else dict(data or {}), params))
        r = MagicMock()
        r.content, r.status_code = b'{"ok":true}', 200
        return r

    async def get(self, path, params=None, **kw):
        self.calls.append(("GET", path, None, dict(params or {})))
        r = MagicMock()
        r.raise_for_status = lambda: None
        rows = self.rows if (params or {}).get("thread") == "katie" else [
            {"from": "jason", "text": "JASON PRIVATE", "at": "2026-12-21T00:00:00+00:00"}]
        r.json = lambda: {"messages": json_copy(rows)}
        return r


def json_copy(x):
    return json.loads(json.dumps(x))


@pytest.fixture
def fake_site(monkeypatch):
    site = _FakeStatusSite([
        {"from": "katie", "text": "hi", "at": "2026-12-21T01:00:00+00:00",
         "attachments": [{"name": "a.jpg", "path": "/srv/uploads/chat/2026-12-21/111-abc-a.jpg"}]},
        {"from": "alice", "text": "hello Katie", "at": "2026-12-21T01:00:05+00:00"},
    ])
    monkeypatch.setattr(main, "_chat_client", AsyncMock(return_value=site))
    monkeypatch.setattr(main, "_status_key", lambda: "test-key")
    monkeypatch.setattr(main, "CHAT_MODE", "statussite")
    main._HISTORY_INFLIGHT.clear()
    return site


def test_katie_chat_is_her_thread(home, fake_site):
    c = _katie_session(home)
    r = c.post("/api/chat", json={"text": "can you dim the nursery?"})
    assert r.status_code == 200, r.text
    method, path, body, _ = fake_site.calls[-1]
    assert path == "/api/chat" and body["thread"] == "katie" and body["text"].startswith("can you")
    msgs = c.get("/api/chat").json()["messages"]
    assert all("JASON PRIVATE" not in m["text"] for m in msgs)
    assert [m["from"] for m in msgs] == ["user", "alice"]
    assert all(call[3].get("thread") == "katie" for call in fake_site.calls if call[0] == "GET")


def test_jason_chat_unchanged(home, fake_site):
    _add_katie(home["dir"])
    c = _client()
    _login(c, "jason", JASON_PW)
    assert c.post("/api/chat", json={"text": "hey"}).status_code == 200
    _, _, body, _ = fake_site.calls[-1]
    assert "thread" not in body
    msgs = c.get("/api/chat").json()["messages"]
    assert msgs[0]["text"] == "JASON PRIVATE" and msgs[0]["from"] == "jason"
    assert all("thread" not in (call[3] or {}) for call in fake_site.calls if call[0] == "GET")


def test_katie_attachments_only_her_own(home, fake_site, monkeypatch):
    c = _katie_session(home)
    # Not in her thread (e.g. a guessed name from Jason's): 404, never forwarded.
    r = c.get("/api/chat/attachments/2026-12-21/222-def-secret.jpg")
    assert r.status_code == 404
    assert not any(call[1].startswith("/chat-upload") for call in fake_site.calls)


def test_katie_reply_label_not_jason(home, fake_site):
    c = _katie_session(home)
    c.post("/api/chat", json={"text": "yes", "reply_to": "2026-12-21T01:00:00+00:00",
                              "reply_quote": "hi", "reply_label": "Jason, 9:48 PM"})
    _, _, body, _ = fake_site.calls[-1]
    assert body.get("reply_label") == "Katie, 9:48 PM"


def test_katie_stream_never_proxies_status_events(home, monkeypatch):
    c = _katie_session(home)
    seen = {}

    class FakeStream:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def aiter_bytes(self):
            yield b'data: {"type": "chat.message", "row": {"from": "katie", "text": "x"}}\n\n'

    class FakeAsyncClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, method, path, params=None):
            seen["path"], seen["params"] = path, params
            return FakeStream()

    monkeypatch.setattr(main.httpx, "AsyncClient", FakeAsyncClient)
    monkeypatch.setattr(main, "_status_key", lambda: "test-key")
    monkeypatch.setattr(main, "CHAT_MODE", "statussite")
    r = c.get("/api/chat/stream")
    assert seen["path"] == "/api/chat/stream" and seen["params"]["thread"] == "katie"
    assert '"from": "user"' in r.text


def test_katie_chat_refused_on_podman_host(home, monkeypatch):
    c = _katie_session(home)
    monkeypatch.setattr(main, "CHAT_MODE", "podman-exec")
    assert c.get("/api/chat").status_code == 403
    assert c.post("/api/chat", json={"text": "x"}).status_code == 403


# ─── 7. LAN detection ────────────────────────────────────────────────


def test_is_lan_request():
    from starlette.requests import Request

    def req(host, peer, headers=()):
        hs = [(b"host", host.encode())] + [(k.encode(), v.encode()) for k, v in headers]
        return Request({"type": "http", "method": "POST", "path": "/login", "headers": hs,
                        "client": peer, "scheme": "http", "query_string": b""})

    assert sec.is_lan_request(req("10.20.30.177:8089", ("10.20.30.50", 1)))
    assert sec.is_lan_request(req("console-home.jcronq.com", ("127.0.0.1", 1)))
    assert not sec.is_lan_request(req("console.jcronq.com", ("10.20.30.50", 1)))
    assert not sec.is_lan_request(req("10.20.30.177:8089", ("203.0.113.9", 1)))
    assert not sec.is_lan_request(req("10.20.30.177:8089", ("127.0.0.1", 1), [("cf-connecting-ip", "10.0.0.1")]))
    assert not sec.is_lan_request(req("10.20.30.177:8089", ("10.20.30.50", 1), [("cf-ray", "x")]))
