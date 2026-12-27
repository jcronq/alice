"""alice-console multi-user auth: principals.yaml, per-principal credentials,
lossless migration of the original single user, server-side role gate,
setup links, passkey-only mode, and per-principal chat threads.

Security-sensitive: every test here is a property that must hold, not a
snapshot of today's behaviour."""
from __future__ import annotations

import base64
import json
import os
import secrets
import subprocess
import sys
import time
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
        "credentials": [{"id": "SkFTT05DUkVE", "public_key": "x", "sign_count": 3,  # id = b64url("JASONCRED")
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
    sec.PRINCIPAL_LIMITER.reset()
    sec.CHALLENGES.clear()
    yield {"dir": d, "jason": jason, "before": before}
    pr.REGISTRY.clear()
    sec.LIMITER.reset()
    sec.PRINCIPAL_LIMITER.reset()
    sec.CHALLENGES.clear()


def _add_katie(d: Path, *extra: str) -> str:
    """add_principal.py the supported way → her home setup-link token."""
    out = subprocess.run(
        [sys.executable, str(_CONSOLE_DIR / "scripts" / "add_principal.py"), "katie",
         "--display-name", "Katie", "--email", "Katie@Example.com", "--auth", str(d / "auth.json"), *extra],
        capture_output=True, text=True, timeout=60,
    )
    assert out.returncode == 0, out.stderr
    pr.REGISTRY.clear()
    url = next(ln for ln in out.stdout.splitlines() if ln.startswith("https://"))
    assert url.startswith("https://console.jcronq.com/setup#")
    return url.split("#", 1)[1]


def _cookie_for(d: Path, pid: str, at: float | None = None) -> str:
    f = d / "auth.json" if pid == "jason" else d / "users" / pid / "auth.json"
    a = json.loads(f.read_text())
    now = int(time.time())
    return main._sign_session(_b64d(a["session_key"]), {
        "u": a["username"], "p": pid, "iat": now, "exp": now + 3600, "nonce": "t",
        "at": int(time.time() if at is None else at)})


def _client(peer=LAN, base="http://10.20.30.177:8089") -> TestClient:
    return TestClient(main.app, base_url=base, client=peer)


class _OnSocket:
    """ASGI wrapper: the request arrived on this local socket (scope
    ``server``), the way uvicorn reports the listener it accepted on."""

    def __init__(self, app, server):
        self.app, self.server = app, server

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            scope = {**scope, "server": self.server}
        await self.app(scope, receive, send)


HOME_PROXY = ("127.0.0.1", 8088)


def _home_client(peer=LAN, base="https://console.jcronq.com") -> TestClient:
    """At home on the one address: UniFi local DNS → cozyhem-tls Caddy →
    the console's 127.0.0.1:8088 listener; ``peer`` = the client address
    uvicorn took from Caddy's X-Forwarded-For."""
    return TestClient(_OnSocket(main.app, HOME_PROXY), base_url=base, client=peer)


def _proxied_client(server, peer=LOOPBACK, base="http://127.0.0.1:8089") -> TestClient:
    """The real uvicorn proxy-header handling in front of the app (trusts
    X-Forwarded-* from 127.0.0.1 only), on a given listener."""
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    return TestClient(_OnSocket(ProxyHeadersMiddleware(main.app, trusted_hosts="127.0.0.1"), server),
                      base_url=base, client=peer)


def _login(c, user, pw, **kw):
    return c.post("/login", data={"username": user, "password": pw}, **kw)


def _katie_session(home, peer=LAN, base="http://10.20.30.177:8089", at=None) -> TestClient:
    """Katie signed in (a session exactly as the server mints one)."""
    if not (home["dir"] / "users/katie/auth.json").exists():
        _add_katie(home["dir"])
    c = _client(peer, base)
    c.cookies.set(main.SESSION_COOKIE, _cookie_for(home["dir"], "katie", at))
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
    assert me["principal"] == "jason" and me["role"] == "owner" and me["passkey_only"] is False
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
    _add_katie(home["dir"])
    katie = json.loads((home["dir"] / "users/katie/auth.json").read_text())
    # A p-less cookie signed with Katie's key: legacy cookies were only
    # ever the primary's, so this must not verify as anyone.
    forged = main._sign_session(_b64d(katie["session_key"]),
                                {"u": "katie", "iat": 1, "exp": int(time.time()) + 99, "nonce": "n"})
    c = _client()
    c.cookies.set(main.SESSION_COOKIE, forged)
    assert c.get("/api/me").status_code == 401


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
    # Nothing Katie does touches Jason's credentials.
    assert json.loads((home["dir"] / "auth.json").read_text())["hash"] == home["jason"]["hash"]


# ─── 3. setup links, passkey-only mode, freshness, limits ─────────────

HOME = "https://console-home.jcronq.com"
TUNNEL = "https://console.jcronq.com"


def test_katie_has_no_usable_password(home):
    _add_katie(home["dir"])
    a = json.loads((home["dir"] / "users/katie/auth.json").read_text())
    assert "initial_password" not in a and set(a) >= {"session_key", "hash", "salt"}
    assert _login(_client(), "katie", "").status_code in (401, 422)


@pytest.fixture
def soft():
    if SoftAuthenticator is None:
        pytest.skip("py_webauthn not installed")
    return SoftAuthenticator()


def _setup(c, token, a, origin, label="Katie's iPhone"):
    r = c.post("/setup/passkey/options", json={"token": token})
    if r.status_code != 200:
        return r
    return c.post("/setup/passkey/verify", json={"token": token, "credential": a.create(r.json(), origin), "label": label})


def test_home_setup_link_enrolls_passkey_and_signs_in(home, soft):
    token = _add_katie(home["dir"])
    c = _home_client(LAN)
    r = _setup(c, token, soft, TUNNEL)
    assert r.status_code == 200, r.text
    me = c.get("/api/me").json()
    assert me["principal"] == "katie" and me["role"] == "household" and me["lan"] is True
    store = json.loads((home["dir"] / "users/katie/passkeys.json").read_text())
    assert [x["rp_id"] for x in store["credentials"]] == ["console.jcronq.com"]
    assert (home["dir"] / "users/katie/passkeys.json").stat().st_mode & 0o077 == 0
    # Single use.
    again = _setup(_home_client(("10.20.30.70", 1)), token, SoftAuthenticator(), TUNNEL)
    assert again.status_code == 401
    # Her passkey now signs her in at home…
    fresh = _home_client(("10.20.30.71", 1))
    lo = fresh.post("/login/passkey/options").json()
    assert fresh.post("/login/passkey/verify", json=soft.get(lo, TUNNEL)).status_code == 200
    assert fresh.get("/api/me").json()["principal"] == "katie"
    # …and away, through the tunnel: same address, same RP, same passkey.
    away = _client(PUBLIC_IP, base=TUNNEL)
    lo = away.post("/login/passkey/options").json()
    assert away.post("/login/passkey/verify", json=soft.get(lo, TUNNEL)).status_code == 200
    me = away.get("/api/me").json()
    assert me["principal"] == "katie" and me["lan"] is False
    # Jason's files untouched throughout.
    for n, b in home["before"].items():
        assert (home["dir"] / n).read_bytes() == b


def test_home_setup_link_refused_off_lan_or_wrong_host(home, soft):
    token = _add_katie(home["dir"])
    cases = [
        _home_client(PUBLIC_IP),                               # public client IP via Caddy
        _client(PUBLIC_IP, base=TUNNEL),                       # the tunnel: same name, not home
        _client(LAN, base=TUNNEL),                             # main listener, tunnel host
        _client(LAN, base="http://console.jcronq.com"),        # plain http
        _client(LAN, base="http://10.20.30.177:8089"),         # LAN http
        _client(LAN, base=HOME),                               # break-glass name: other RP
        _home_client(LAN, base=HOME),
    ]
    for c in cases:
        assert c.post("/setup/passkey/options", json={"token": token}).status_code in (400, 403), c.base_url
    # A LAN request through Caddy carrying forged Cloudflare headers: not "home".
    for hdr in ({"cf-ray": "x"}, {"cf-access-jwt-assertion": "forged"},
                {"cf-access-authenticated-user-email": "katie@example.com", "cf-connecting-ip": "10.20.30.50"}):
        assert _home_client(LAN).post("/setup/passkey/options", json={"token": token},
                                      headers=hdr).status_code == 403, hdr
    # Still unused after all that.
    assert _setup(_home_client(LAN), token, soft, TUNNEL).status_code == 200


def test_break_glass_setup_link_still_works_at_home(home, soft):
    from backend import setup_links as sl

    _add_katie(home["dir"])
    token = sl.mint(main.AUTH_FILE, "katie", sec.HOME_RP_ID, 3600, "test")
    assert _client(PUBLIC_IP, base=HOME).post("/setup/passkey/options", json={"token": token}).status_code == 403
    assert _setup(_home_client(LAN, base=HOME), token, soft, HOME).status_code == 200


def test_legacy_link_entries_keep_their_meaning(home):
    from backend import setup_links as sl

    assert sl.link_via({"rp": "console.jcronq.com"}) == "away"
    assert sl.link_via({"rp": "console-home.jcronq.com"}) == "home"
    assert sl.link_via({"rp": "console.jcronq.com", "via": "home"}) == "home"
    with pytest.raises(ValueError):
        sl.mint(main.AUTH_FILE, "jason", sec.TUNNEL_RP_ID, 60, "test", via="anywhere")


def test_spoofed_forwarding_headers(home, soft):
    """Through uvicorn's real proxy-header handling: X-Forwarded-* only
    counts from 127.0.0.1, and the listener decides home vs tunnel."""
    token = _add_katie(home["dir"])
    # LAN client straight at :8089 pretending to be cloudflared/Caddy.
    direct = _proxied_client(("10.20.30.177", 8089), peer=LAN, base="http://console.jcronq.com")
    fake = {"x-forwarded-proto": "https", "x-forwarded-for": "127.0.0.1",
            "cf-access-authenticated-user-email": "katie@example.com"}
    assert direct.post("/setup/passkey/options", json={"token": token}, headers=fake).status_code == 400
    # An internet client via the tunnel claiming a LAN address: cloudflared
    # appends the real one; uvicorn takes the right-most; Cloudflare headers too.
    tunnel = _proxied_client(("127.0.0.1", 8089), base="http://console.jcronq.com")
    hdr = {"x-forwarded-proto": "https", "x-forwarded-for": "10.20.30.50, 203.0.113.9",
           "cf-ray": "x", "cf-connecting-ip": "203.0.113.9"}
    assert tunnel.post("/setup/passkey/options", json={"token": token}, headers=hdr).status_code == 403
    # Same claim without any Cloudflare header still isn't home: wrong listener.
    hdr = {"x-forwarded-proto": "https", "x-forwarded-for": "10.20.30.50"}
    assert tunnel.post("/setup/passkey/options", json={"token": token}, headers=hdr).status_code == 403
    # Caddy on the home listener with a public X-Forwarded-For: refused.
    caddy = _proxied_client(HOME_PROXY, base="http://console.jcronq.com")
    hdr = {"x-forwarded-proto": "https", "x-forwarded-for": "203.0.113.9"}
    assert caddy.post("/setup/passkey/options", json={"token": token}, headers=hdr).status_code == 403
    # Caddy on the home listener with the phone's LAN address: home.
    hdr = {"x-forwarded-proto": "https", "x-forwarded-for": "10.20.30.50"}
    assert _setup(_WithHeaders(caddy, hdr), token, soft, TUNNEL).status_code == 200


class _WithHeaders:
    def __init__(self, c, headers):
        self.c, self.h = c, headers

    def post(self, url, **kw):
        return self.c.post(url, headers={**self.h, **kw.pop("headers", {})}, **kw)


def test_tunnel_enrolled_passkey_signs_in_at_home(home, soft):
    """Jason's existing console.jcronq.com passkey (enrolled away) works on
    the home path unchanged: one RP, two routes."""
    from backend import setup_links as sl

    token = sl.mint(main.AUTH_FILE, "jason", sec.TUNNEL_RP_ID, 3600, "test")
    assert _setup(_home_client(LAN), token, soft, TUNNEL, "Jason iPhone").status_code == 200
    for c in (_home_client(("10.20.30.88", 1)), _client(PUBLIC_IP, base=TUNNEL)):
        lo = c.post("/login/passkey/options").json()
        assert lo["rpId"] == "console.jcronq.com"
        assert c.post("/login/passkey/verify", json=soft.get(lo, TUNNEL)).status_code == 200
        assert c.get("/api/me").json()["principal"] == "jason"


def test_bad_tokens_rate_limited_per_ip(home):
    _add_katie(home["dir"])
    c = _client(LAN, base=HOME)
    for _ in range(sec.LIMITER.per_ip):
        assert c.post("/setup/passkey/options", json={"token": "x" * 43}).status_code == 401
    assert c.post("/setup/passkey/options", json={"token": "x" * 43}).status_code == 429
    assert _client(("10.20.30.99", 1), base=HOME).post(
        "/setup/passkey/options", json={"token": "y" * 43}).status_code == 401


def test_expired_link_refused(home, soft, monkeypatch):
    from backend import setup_links as sl

    token = sl.mint(main.AUTH_FILE, "jason", sec.HOME_RP_ID, 60, "test")
    real = time.time
    monkeypatch.setattr(sl.time, "time", lambda: real() + 120)
    assert _client(LAN, base=HOME).post("/setup/passkey/options", json={"token": token}).status_code == 401


def test_jason_setup_link_adds_to_his_store_without_rewriting_existing(home, soft):
    from backend import setup_links as sl

    token = sl.mint(main.AUTH_FILE, "jason", sec.TUNNEL_RP_ID, 3600, "test")
    c = _home_client(LAN)
    assert _setup(c, token, soft, TUNNEL, "Jason home").status_code == 200
    store = json.loads((home["dir"] / "passkeys.json").read_text())
    old = json.loads(home["before"]["passkeys.json"])
    assert store["user_id"] == old["user_id"] and store["credentials"][0] == old["credentials"][0]
    assert store["credentials"][1]["rp_id"] == "console.jcronq.com"
    assert c.get("/api/me").json()["principal"] == "jason"


def test_remote_link_needs_fresh_home_session_and_matching_access_email(home, soft):
    _add_katie(home["dir"])
    stale = _katie_session(home, LAN, HOME, at=time.time() - 3600)
    assert stale.post("/api/account/setup-link/remote").status_code == 403
    off_home = _katie_session(home, PUBLIC_IP, TUNNEL)
    assert off_home.post("/api/account/setup-link/remote").status_code == 403
    lan_on_tunnel = _katie_session(home, LAN, TUNNEL)   # main listener: not home
    assert lan_on_tunnel.post("/api/account/setup-link/remote").status_code == 403
    c = _home_client(LAN)
    c.cookies.set(main.SESSION_COOKIE, _cookie_for(home["dir"], "katie"))
    r = c.post("/api/account/setup-link/remote")
    assert r.status_code == 200, r.text
    url = r.json()["url"]
    assert url.startswith("https://console.jcronq.com/setup#")
    token = url.split("#", 1)[1]
    # Through the tunnel: Access must say it's Katie.
    for hdr in ({}, {"cf-access-authenticated-user-email": "jason@example.com"}):
        t = _client(PUBLIC_IP, base=TUNNEL)
        assert t.post("/setup/passkey/options", json={"token": token}, headers=hdr).status_code == 403
    # Forged Access email on the home listener: no Cloudflare there, refused.
    forged = _home_client(LAN)
    assert forged.post("/setup/passkey/options", json={"token": token},
                       headers={"cf-access-authenticated-user-email": "katie@example.com"}).status_code == 403
    # Not for the break-glass name.
    assert _client(LAN, base=HOME).post("/setup/passkey/options", json={"token": token}).status_code == 400
    t = _client(PUBLIC_IP, base=TUNNEL)
    t.headers["cf-access-authenticated-user-email"] = "katie@example.com"
    assert _setup(t, token, soft, TUNNEL).status_code == 200
    assert t.get("/api/me").json()["principal"] == "katie"


def test_fresh_sign_in_required_for_delete_and_revoke(home):
    stale = _katie_session(home, at=time.time() - 3600)
    assert stale.post("/api/account/sessions/revoke").status_code == 403
    assert stale.post("/api/account/passkeys/anything/delete").status_code == 403
    legacy = _client()
    legacy.cookies.set(main.SESSION_COOKIE, _legacy_cookie(home["jason"]))  # no `at`: never fresh
    assert legacy.post("/api/account/sessions/revoke").status_code == 403
    assert legacy.get("/api/me").status_code == 200
    signed_in = time.time() - 60
    fresh = _katie_session(home, at=signed_in)
    r = fresh.post("/api/account/sessions/revoke")
    assert r.status_code == 200
    # The re-issued cookie keeps the old sign-in time (it doesn't refresh freshness).
    assert main._session_payload(r.cookies.get(main.SESSION_COOKIE))["at"] == int(signed_in)


def test_password_limits_are_per_ip_and_per_principal_not_global(home):
    # A spray at "jason" from many addresses locks Jason's *password* only…
    for i in range(sec.PRINCIPAL_LIMITER.per_ip):
        _login(_client((f"10.9.0.{i}", 1)), "jason", "wrong")
    assert _login(_client(("10.9.1.1", 1)), "jason", JASON_PW).status_code == 429
    # …not anyone else's, and there's no global bucket.
    _add_katie(home["dir"])
    assert _login(_client(("10.9.1.2", 1)), "katie", "wrong").status_code == 401
    for i in range(40):
        _login(_client((f"10.8.{i}.1", 1)), f"nobody{i}", "wrong")
    sec.PRINCIPAL_LIMITER.reset()
    assert _login(_client(("10.9.1.3", 1)), "jason", JASON_PW).status_code == 200


def test_challenge_pools_are_separate():
    for _ in range(200):
        sec.CHALLENGES.login.add(secrets.token_hex(8), "login", "x")
    sec.CHALLENGES.register.add("keep", "register:katie", "x")
    sec.CHALLENGES.setup.add("keep2", "setup:katie:h", "x")
    for _ in range(200):
        sec.CHALLENGES.login.add(secrets.token_hex(8), "login", "x")
    assert sec.CHALLENGES.register.take("keep", "register:katie", "x")
    assert sec.CHALLENGES.setup.take("keep2", "setup:katie:h", "x")
    sec.CHALLENGES.clear()


@pytest.fixture
def passkey_only(monkeypatch):
    monkeypatch.setenv("ALICE_CONSOLE_PASSKEY_ONLY", "1")


def test_passkey_only_no_password_anywhere(home, passkey_only):
    for c in (_client(LAN, base=HOME), _client(PUBLIC_IP, base=TUNNEL), _client(LOOPBACK, base="http://localhost:8189")):
        r = _login(c, "jason", JASON_PW)
        assert r.status_code == 403 and "set-cookie" not in r.headers
    j = _client(LAN, base=HOME)
    j.cookies.set(main.SESSION_COOKIE, _cookie_for(home["dir"], "jason"))
    assert j.post("/api/account/password", json={"current": JASON_PW, "new": "x" * 20}).status_code == 403
    page = _client(LAN, base=HOME).get("/login")
    assert 'data-passkey-only="1"' in page.text


def test_passkey_only_plain_http_redirects_never_logs_in(home, passkey_only):
    c = _client(LAN, base="http://10.20.30.177:8089")
    for path in ("/", "/login", "/api/me", "/setup"):
        r = c.get(path + "?x=1", follow_redirects=False)
        assert r.status_code == 308 and r.headers["location"] == TUNNEL + path + "?x=1", path
    assert c.post("/login", data={"username": "jason", "password": JASON_PW}).status_code == 403
    assert c.post("/login/passkey/options").status_code == 403
    # Even a valid cookie gets nothing over plain LAN http.
    c.cookies.set(main.SESSION_COOKIE, _cookie_for(home["dir"], "jason"))
    assert c.get("/api/me", follow_redirects=False).status_code == 308
    # Loopback http (deploy.sh hash checks, cloudflared/Caddy health) still answers; healthz everywhere.
    assert _client(LOOPBACK, base="http://127.0.0.1:8089").get("/login").status_code == 200
    assert c.get("/healthz").status_code == 200


def test_passkey_only_https_home_works(home, passkey_only, soft):
    token = _add_katie(home["dir"])
    c = _home_client(LAN)
    assert _setup(c, token, soft, TUNNEL).status_code == 200
    assert c.get("/api/me").json()["passkey_only"] is True


def test_add_principal_files_and_refusals(home):
    d = home["dir"]
    tok = _add_katie(d)
    assert len(tok) >= 40
    assert (d / "setup-links.json").stat().st_mode & 0o077 == 0
    assert tok not in (d / "setup-links.json").read_text()  # stored hashed only
    for f in (d / "users/katie/auth.json",):
        assert (f.stat().st_mode & 0o077) == 0
    assert (d / "users").stat().st_mode & 0o077 == 0
    ps = pr.parse((d / "principals.yaml").read_text(), "jason")
    assert ps["jason"].primary and ps["jason"].is_owner and ps["katie"].role == "household"
    assert ps["katie"].email == "katie@example.com"
    script = str(_CONSOLE_DIR / "scripts" / "add_principal.py")
    for args in (["katie"], ["jason"], ["Katie"], ["../x"]):
        r = subprocess.run([sys.executable, script, *args, "--auth", str(d / "auth.json")],
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 2, args
    # --reset: new link (old one dead) + new session key, role kept, Jason untouched.
    before = json.loads((d / "users/katie/auth.json").read_text())
    tok2 = _add_katie(d, "--reset")
    after = json.loads((d / "users/katie/auth.json").read_text())
    assert tok2 != tok and after["session_key"] != before["session_key"]
    from backend import setup_links as sl
    assert sl.lookup(d / "auth.json", tok) is None and sl.lookup(d / "auth.json", tok2) is not None
    # setup_link.py refuses unknown people.
    r = subprocess.run([sys.executable, str(_CONSOLE_DIR / "scripts" / "setup_link.py"), "mike",
                        "--auth", str(d / "auth.json")], capture_output=True, text=True, timeout=60)
    assert r.returncode == 2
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
    ("GET", "/api/nav/activity"), ("GET", "/api/nav/pages"),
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
    assert pr.route_allowed(owner, "POST", "/api/config/model.yml/apply")
    assert not pr.route_allowed(hh, "POST", "/api/config/model.yml/apply")
    assert pr.route_allowed(hh, "POST", "/api/chat") and pr.route_allowed(hh, "HEAD", "/api/chat")
    assert not pr.route_allowed(hh, "DELETE", "/api/chat")
    assert not pr.route_allowed(hh, "POST", "/api/chat/mutate")
    assert not pr.route_allowed(hh, "GET", "/api/chat/attachments/")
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
    kc = _katie_session(home)
    (home["dir"] / "principals.yaml").write_text("principals:\n  katie: {role: owner, primary: true}\n  x: [\n")
    pr.REGISTRY.clear()
    assert kc.get("/api/me").status_code == 401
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
    assert c.post("/api/account/passkeys/SkFTT05DUkVE/delete").status_code == 404
    assert (home["dir"] / "passkeys.json").read_bytes() == home["before"]["passkeys.json"]


try:
    import webauthn  # noqa: F401
    from test_alice_console_security import SoftAuthenticator
except Exception:  # pragma: no cover
    SoftAuthenticator = None


@pytest.mark.skipif(SoftAuthenticator is None, reason="py_webauthn not installed")
def test_katie_passkey_registers_to_her_and_logs_in_as_her(home):
    base = "http://localhost:8189"
    c = _katie_session(home, LOOPBACK, base)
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
    jc = _client(LOOPBACK, base=base)
    kc = _katie_session(home, ("::1", 1), base)
    assert _login(jc, "jason", JASON_PW).status_code == 200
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


COMMANDS = [{"verb": "status", "argument": "", "help": "See what Alice is doing"}]


def _commands_site(site, monkeypatch):
    async def get(path, params=None, **kw):
        site.calls.append(("GET", path, None, dict(params or {})))
        r = MagicMock()
        r.json = lambda: {"commands": COMMANDS}
        return r

    monkeypatch.setattr(site, "get", get)


def test_slash_commands_are_the_primary_owners(home, fake_site, monkeypatch, tmp_path):
    monkeypatch.setattr(main, "CHAT_ATTACH_DIR", tmp_path / "attachments")
    _commands_site(fake_site, monkeypatch)
    katie = _katie_session(home)
    assert katie.get("/api/chat/commands").status_code == 403
    # Claiming it in the request changes nothing.
    katie.post("/api/chat", json={"text": "/status", "commands": True, "thread": "jason"})
    body = fake_site.calls[-1][2]
    assert body["thread"] == "katie" and "commands" not in body

    jason = _client()
    _login(jason, "jason", JASON_PW)
    assert jason.get("/api/chat/commands").json() == {"commands": COMMANDS}
    jason.post("/api/chat", json={"text": "/status"})
    assert fake_site.calls[-1][2]["commands"] is True
    jason.post("/api/chat", data={"text": "/food lunch"}, files={"attachments": ("a.png", b"x", "image/png")})
    assert fake_site.calls[-1][2]["commands"] == "1"
    jason.post("/api/chat", json={"text": "hello", "commands": True})
    assert "commands" not in fake_site.calls[-1][2]


def test_second_owner_has_no_slash_commands(home, fake_site, monkeypatch):
    _commands_site(fake_site, monkeypatch)
    katie = _katie_session(home)
    f = home["dir"] / "principals.yaml"
    f.write_text(f.read_text().replace("role: household", "role: owner"))
    pr.REGISTRY.clear()
    assert katie.get("/api/chat/commands").json() == {"commands": []}
    katie.post("/api/chat", json={"text": "/status"})
    assert "commands" not in fake_site.calls[-1][2]


def test_no_slash_commands_on_a_podman_host(home, monkeypatch):
    monkeypatch.setattr(main, "CHAT_MODE", "podman-exec")
    monkeypatch.setattr(main, "_status_key", lambda: "test-key")
    jason = _client()
    _login(jason, "jason", JASON_PW)
    assert jason.get("/api/chat/commands").json() == {"commands": []}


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

    def req(host, peer, headers=(), server=("10.20.30.177", 8089), scheme="http"):
        hs = [(b"host", host.encode())] + [(k.encode(), v.encode()) for k, v in headers]
        return Request({"type": "http", "method": "POST", "path": "/login", "headers": hs,
                        "client": peer, "server": server, "scheme": scheme, "query_string": b""})

    home = dict(server=HOME_PROXY, scheme="https")
    tun = dict(server=("127.0.0.1", 8089), scheme="https")
    # Home path on the one name: the listener says home, the client address agrees.
    assert sec.is_lan_request(req("console.jcronq.com", ("10.20.30.50", 1), **home))
    assert sec.via_home_proxy(req("console.jcronq.com", ("10.20.30.50", 1), **home))
    assert not sec.via_tunnel(req("console.jcronq.com", ("10.20.30.50", 1), **home))
    assert not sec.is_lan_request(req("console.jcronq.com", ("203.0.113.9", 1), **home))
    assert not sec.is_lan_request(req("console.jcronq.com", ("10.20.30.50", 1), [("cf-access-jwt-assertion", "x")], **home))
    # The tunnel: main listener + https + the name. Never LAN, whatever address it claims.
    assert sec.via_tunnel(req("console.jcronq.com", ("203.0.113.9", 1), **tun))
    assert sec.via_tunnel(req("CONSOLE.jcronq.com.", ("203.0.113.9", 1), **tun))
    assert not sec.is_lan_request(req("console.jcronq.com", ("10.20.30.50", 1), **tun))
    assert not sec.via_tunnel(req("console.jcronq.com", ("10.20.30.50", 1)))  # plain http: not cloudflared
    # Home-proxy port must be loopback-bound to count.
    assert not sec.via_home_proxy(req("console.jcronq.com", ("10.20.30.50", 1), server=("10.20.30.177", 8088)))

    assert sec.is_lan_request(req("10.20.30.177:8089", ("10.20.30.50", 1)))
    assert sec.is_lan_request(req("console-home.jcronq.com", ("127.0.0.1", 1)))
    assert not sec.is_lan_request(req("console.jcronq.com", ("10.20.30.50", 1)))
    assert not sec.is_lan_request(req("10.20.30.177:8089", ("203.0.113.9", 1)))
    assert not sec.is_lan_request(req("10.20.30.177:8089", ("127.0.0.1", 1), [("cf-connecting-ip", "10.0.0.1")]))
    assert not sec.is_lan_request(req("10.20.30.177:8089", ("10.20.30.50", 1), [("cf-ray", "x")]))
