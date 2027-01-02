"""alice-console security hardening (internet exposure behind a tunnel).

The app login must stand on its own: deny-by-default session gate,
cookie flags per scheme, brute-force limit, CSRF origin check, security
headers, no OpenAPI docs, change-password, passkeys (WebAuthn).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import struct
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocket

_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))

main = pytest.importorskip("backend.main")
sec = pytest.importorskip("backend.security")

PASSWORD = "correct horse battery"
LOOPBACK = ("127.0.0.1", 40000)
LAN = ("10.20.30.50", 40000)


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


@pytest.fixture
def auth(tmp_path, monkeypatch):
    salt = secrets.token_bytes(16)
    doc = {
        "username": "jason",
        "hash": _b64(main._scrypt(PASSWORD, salt)),
        "salt": _b64(salt),
        "session_key": _b64(secrets.token_bytes(32)),
    }
    f = tmp_path / "auth.json"
    f.write_text(json.dumps(doc))
    monkeypatch.setattr(main, "AUTH_FILE", f)
    main.app.dependency_overrides.pop(main.require_session, None)
    sec.LIMITER.reset()
    sec.PRINCIPAL_LIMITER.reset()
    sec.CHALLENGES.clear()
    yield f
    sec.LIMITER.reset()
    sec.PRINCIPAL_LIMITER.reset()
    sec.CHALLENGES.clear()


def _client(peer=("testclient", 50000), base="http://testserver") -> TestClient:
    return TestClient(main.app, base_url=base, client=peer)


def _login(c: TestClient, password: str = PASSWORD, **kw):
    return c.post("/login", data={"username": "jason", "password": password}, **kw)


# ─── 1. unauthenticated-route sweep ──────────────────────────────────

# Every path reachable without a session. Adding one is a security
# decision: update security.PUBLIC_PATHS *and* this list.
PUBLIC = {
    "/", "/login", "/login.js", "/passkey.js", "/login/passkey/options",
    "/login/passkey/verify", "/logout", "/healthz", "/welcome", "/welcome.js", "/api/first-run", "/home.js", "/home.css", "/voice_extra.js",   # the first sign-in: the code is the credential
    "/favicon.ico",
    "/setup", "/setup.js", "/setup/passkey/options", "/setup/passkey/verify",
    "/style.css", "/app.js", "/in_app.js", "/links.js", "/nav.js", "/review.js", "/read_aloud.js", "/page.js", "/pages.js", "/page.css", "/model_notes.js", "/connection.js", "/account.js", "/secrets.js", "/voice_config.js", "/pi_models_form.js",
    "/inference_cache.js", "/inference_cache.css",
    "/manifest.webmanifest", "/apple-touch-icon.png", "/icons/icon-192.png",
    "/icons/icon-512.png", "/icons/icon-maskable-512.png",
    "/sw.js", "/push.js", "/api/push/vapid-public-key",
    "/swipe/", "/move/",  # the pages themselves: sign-in and nothing else, checked below
}


def _flat_routes(routes):
    """(path, methods) for every route, flattening include_router()
    wrappers (FastAPI ≥0.16x adds an _IncludedRouter without .path)."""
    for r in routes:
        ctx = getattr(r, "effective_route_contexts", None)
        if callable(ctx):
            # A web socket's own path stands only on the route it was made from.
            yield from ((c.path or getattr(getattr(c, "original_route", None), "path", ""), set(c.methods or ())) for c in ctx())
            continue
        sub = getattr(r, "routes", None)
        if sub and not hasattr(r, "methods"):  # Mount: static bundle
            yield getattr(r, "path", ""), {"MOUNT"}
            continue
        if getattr(r, "path", None) is not None:
            yield r.path, set(getattr(r, "methods", None) or {"GET"})


def test_public_allowlist_is_explicit():
    assert sec.PUBLIC_PATHS == PUBLIC
    assert sec.PUBLIC_PREFIXES == ("/shared/alice-chat/", "/review/")


def test_every_route_needs_a_session_except_allowlist(auth):
    c = _client()
    seen = 0
    for path, methods in _flat_routes(main.app.routes):
        if "MOUNT" in methods:
            continue
        concrete = re.sub(r"\{[^}]+\}", "x", path)
        for method in methods - {"HEAD", "OPTIONS"}:
            # PUBLIC_PREFIXES (the shared chat bundle) — e.g. the
            # alice-chat.js route that versions its module imports.
            if concrete.startswith("/review/") or concrete in ("/swipe/", "/move/"):   # the page itself: sign-in, nothing else
                r = c.request(method, concrete, follow_redirects=False)
                assert (r.status_code, r.headers["location"]) == (302, f"/login?next={concrete}"), f"{method} {path}"
                assert not r.content
                continue
            if concrete in PUBLIC or concrete.startswith(sec.PUBLIC_PREFIXES):
                continue
            seen += 1
            r = c.request(method, concrete)
            assert r.status_code == 401, f"{method} {path} → {r.status_code} without a session"
    assert seen > 30  # the sweep actually covered the app


def test_unknown_and_future_paths_denied(auth):
    c = _client()
    for p in ("/api/nope", "/api/voice/transcribe", "/secret", "/docs", "/redoc", "/openapi.json"):
        assert c.get(p).status_code == 401, p
    assert c.post("/api/voice/speak").status_code == 401


def test_router_included_routes_are_gated(auth):
    from fastapi import APIRouter

    router = APIRouter()

    @router.get("/api/sweeptest/ping")
    async def ping():  # deliberately no Depends(require_session)
        return {"pong": True}

    main.app.include_router(router)
    try:
        paths = {p for p, _ in _flat_routes(main.app.routes)}
        assert "/api/sweeptest/ping" in paths
        assert _client().get("/api/sweeptest/ping").status_code == 401
    finally:
        main.app.router.routes[:] = [
            r for r in main.app.router.routes
            if "/api/sweeptest/ping" not in {p for p, _ in _flat_routes([r])}
        ]


def test_static_and_shared_bundle_stay_public(auth):
    c = _client()
    for p in ("/login", "/app.js", "/style.css", "/login.js", "/passkey.js",
              "/account.js", "/shared/alice-chat/alice-chat.js"):
        assert c.get(p).status_code == 200, p
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/login"


def test_healthz_leaks_nothing(auth):
    assert _client().get("/healthz").json() == {"ok": True, "chat_inflight": 0}


def test_healthz_idle_only_for_direct_loopback(auth):
    # deploy.sh's quiet window reads idle_s with curl on the host itself.
    h = _client(("127.0.0.1", 50000)).get("/healthz").json()
    assert set(h) == {"ok", "chat_inflight", "idle_s"} and h["idle_s"] >= 0
    # The same loopback peer carrying proxy headers is Caddy / cloudflared.
    for hdr in ({"X-Forwarded-For": "10.20.30.5"}, {"X-Forwarded-Proto": "https"},
                {"CF-Connecting-IP": "203.0.113.9"}):
        assert "idle_s" not in _client(("127.0.0.1", 50000)).get("/healthz", headers=hdr).json(), hdr
    assert "idle_s" not in _client(LAN).get("/healthz").json()


def test_docs_disabled():
    assert main.app.docs_url is None and main.app.redoc_url is None and main.app.openapi_url is None


# ─── 2. cookie flags ─────────────────────────────────────────────────


def _set_cookie(r) -> str:
    return r.headers["set-cookie"].lower()


def test_cookie_flags_over_http(auth):
    sc = _set_cookie(_login(_client(LAN)))
    assert "httponly" in sc and "samesite=strict" in sc and "path=/" in sc
    assert "secure" not in sc
    assert f"max-age={main.SESSION_TTL_SECONDS}" in sc


def test_cookie_secure_over_https(auth):
    sc = _set_cookie(_login(_client(base="https://testserver")))
    assert "secure" in sc and "httponly" in sc and "samesite=strict" in sc


def test_forwarded_proto_trusted_only_from_loopback(auth):
    hdr = {"X-Forwarded-Proto": "https"}
    assert "secure" in _set_cookie(_login(_client(LOOPBACK), headers=hdr))
    assert "secure" not in _set_cookie(_login(_client(LAN), headers=hdr))


def test_session_cookie_works_and_tampering_fails(auth):
    c = _client(LAN)
    assert _login(c).status_code == 200
    assert c.get("/api/me").status_code == 200
    good = c.cookies.get(main.SESSION_COOKIE)
    body, mac = good.split(".")
    forged = json.loads(_b64d(body))
    forged["exp"] += 10**6
    attacker = _client(LAN)
    attacker.cookies.set(main.SESSION_COOKIE, _b64(json.dumps(forged).encode()) + "." + mac)
    assert attacker.get("/api/me").status_code == 401
    attacker.cookies.clear()
    attacker.cookies.set(main.SESSION_COOKIE, good)
    assert attacker.get("/api/me").status_code == 200


# ─── 3. CSRF origin check ────────────────────────────────────────────


def test_cross_origin_unsafe_requests_refused(auth):
    c = _client(LAN)
    _login(c)
    bad = [{"Origin": "https://evil.example"}, {"Origin": "null"},
           {"Referer": "https://evil.example/page"}, {"Origin": "http://testserver.evil"}]
    for h in bad:
        r = c.post("/api/credentials/FOO_KEY", json={"value": "x"}, headers=h)
        assert r.status_code == 403, h
    # /login too (login CSRF).
    assert _login(_client(LAN), headers={"Origin": "https://evil.example"}).status_code == 403


def test_same_origin_and_non_browser_allowed(auth, tmp_path, monkeypatch):
    monkeypatch.setattr(main, "ENV_FILE", tmp_path / "alice.env")
    c = _client(LAN)
    _login(c)
    ok = c.post("/api/credentials/FOO_KEY", json={"value": "v1"}, headers={"Origin": "http://testserver"})
    assert ok.status_code == 200
    assert c.post("/api/credentials/FOO_KEY", json={"value": "v2"}).status_code == 200  # no Origin
    # GET is never origin-checked.
    assert c.get("/api/me", headers={"Origin": "https://evil.example"}).status_code == 200


# ─── 4. login rate limiting ──────────────────────────────────────────


def test_per_ip_lockout(auth):
    c = _client(LAN)
    for _ in range(sec.LIMITER.per_ip):
        assert _login(c, "wrong").status_code == 401
    r = _login(c)  # right password, still locked
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0
    # Another LAN IP isn't affected.
    assert _login(_client(("10.20.30.51", 1))).status_code == 200


def test_cf_connecting_ip_only_from_loopback(auth):
    # Behind the tunnel every peer is 127.0.0.1 — key on CF-Connecting-IP.
    tunnel = _client(LOOPBACK)
    for _ in range(sec.LIMITER.per_ip):
        _login(tunnel, "wrong", headers={"CF-Connecting-IP": "203.0.113.9"})
    assert _login(tunnel, headers={"CF-Connecting-IP": "203.0.113.9"}).status_code == 429
    assert _login(tunnel, headers={"CF-Connecting-IP": "198.51.100.7"}).status_code == 200
    # A LAN peer rotating the header doesn't escape its own bucket.
    sec.LIMITER.reset()
    lan = _client(LAN)
    for i in range(sec.LIMITER.per_ip):
        _login(lan, "wrong", headers={"CF-Connecting-IP": f"203.0.113.{i}"})
    assert _login(lan, headers={"CF-Connecting-IP": "203.0.113.200"}).status_code == 429


def test_per_principal_cap_not_global(auth, monkeypatch):
    # A spray at one username from many addresses stops at that username's
    # bucket (CozyHem red-team lesson: no global bucket anyone can fill).
    monkeypatch.setattr(sec.PRINCIPAL_LIMITER, "per_ip", 6)
    for i in range(6):
        _login(_client((f"10.9.0.{i}", 1)), "wrong")
    assert _login(_client(("10.9.1.1", 1))).status_code == 429
    for i in range(40):
        _client((f"10.7.{i}.1", 1)).post("/login", data={"username": f"x{i}", "password": "y"})
    sec.PRINCIPAL_LIMITER.reset()
    assert _login(_client(("10.9.1.2", 1))).status_code == 200


def test_success_clears_ip_and_wrong_username_rejected(auth):
    c = _client(LAN)
    for _ in range(sec.LIMITER.per_ip - 1):
        _login(c, "wrong")
    assert _login(c).status_code == 200
    assert _login(c, "wrong").status_code == 401  # counter was reset
    r = c.post("/login", data={"username": "root", "password": PASSWORD})
    assert r.status_code == 401


def test_limiter_window_expires():
    lim = sec.LoginLimiter(per_ip=2, global_max=100, window_s=0.05)
    lim.fail("a"), lim.fail("a")
    assert lim.check("a") > 0
    import time

    time.sleep(0.06)
    assert lim.check("a") == 0


# ─── 5. headers ──────────────────────────────────────────────────────


def test_security_headers_everywhere(auth):
    c = _client(LAN)
    for r in (c.get("/login"), c.get("/api/me"), c.get("/healthz"), c.get("/shared/alice-chat/alice-chat.js")):
        h = r.headers
        csp = h["content-security-policy"]
        for d in ("default-src 'self'", "script-src 'self'", "frame-ancestors 'none'",
                  "media-src 'self' blob: data:", "connect-src 'self'", "object-src 'none'"):
            assert d in csp
        assert "unsafe-inline" not in csp.split("script-src")[1].split(";")[0]
        assert h["x-frame-options"] == "DENY"
        assert h["x-content-type-options"] == "nosniff"
        assert h["referrer-policy"] == "same-origin"
        assert "microphone=(self)" in h["permissions-policy"]
        assert "strict-transport-security" not in h  # plain http
    assert c.get("/api/me").headers["cache-control"] == "no-store"
    assert "strict-transport-security" in _client(base="https://testserver").get("/login").headers


def test_login_page_has_no_inline_script_and_pm_friendly():
    html = (_CONSOLE_DIR / "frontend/login.html").read_text()
    assert not re.search(r"<script>(?!\s*</script>)", html)
    assert 'autocomplete="username"' in html and 'autocomplete="current-password"' in html
    assert 'method="post"' in html and 'name="password"' in html
    idx = (_CONSOLE_DIR / "frontend/index.html").read_text()
    assert 'autocomplete="new-password"' in idx and "<script>" not in idx


# ─── 6. credentials ──────────────────────────────────────────────────


def test_credential_value_cannot_inject_env_lines(auth, tmp_path, monkeypatch):
    env = tmp_path / "alice.env"
    env.write_text("A=1\n")
    os.chmod(env, 0o600)
    monkeypatch.setattr(main, "ENV_FILE", env)
    c = _client(LAN)
    _login(c)
    r = c.post("/api/credentials/GH_TOKEN", json={"value": "tok\nEVIL=1"})
    assert r.status_code == 400 and "EVIL" not in env.read_text()
    assert c.post("/api/credentials/GH_TOKEN", json={"value": "tok"}).status_code == 200
    baks = list(tmp_path.glob("alice.env.bak-*"))
    assert baks and all((b.stat().st_mode & 0o077) == 0 for b in baks)


# ─── 7. change password ──────────────────────────────────────────────


def test_change_password_flow(auth):
    me = _client(LAN)
    other = _client(("10.20.30.60", 1))
    _login(me), _login(other)
    assert other.get("/api/me").status_code == 200

    url = "/api/account/password"
    assert me.post(url, json={"current": "nope", "new": "x" * 20}).status_code == 403
    assert me.post(url, json={"current": PASSWORD, "new": "short"}).status_code == 400
    assert me.post(url, json={"current": PASSWORD, "new": PASSWORD}).status_code == 400
    r = me.post(url, json={"current": PASSWORD, "new": "a brand new passphrase"})
    assert r.status_code == 200 and "httponly" in r.headers["set-cookie"].lower()
    assert me.get("/api/me").status_code == 200  # reissued cookie
    assert other.get("/api/me").status_code == 401  # every other session dead
    assert (auth.stat().st_mode & 0o077) == 0
    sec.LIMITER.reset()
    assert _login(_client(LAN)).status_code == 401
    assert _login(_client(LAN), "a brand new passphrase").status_code == 200


def test_change_password_requires_session(auth):
    assert _client().post("/api/account/password", json={}).status_code == 401


# ─── 8. passkeys (WebAuthn) — software authenticator ─────────────────

try:
    import cbor2
    import webauthn  # noqa: F401
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
except ImportError:  # pragma: no cover — slim env without py_webauthn
    webauthn = None

needs_webauthn = pytest.mark.skipif(webauthn is None, reason="py_webauthn not installed")


class SoftAuthenticator:
    """Minimal platform authenticator: ES256, 'none' attestation, UV."""

    def __init__(self) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = secrets.token_bytes(16)
        self.count = 0

    def _cose(self) -> bytes:
        n = self.key.public_key().public_numbers()
        return cbor2.dumps({1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"), -3: n.y.to_bytes(32, "big")})

    def _cdj(self, kind: str, challenge: str, origin: str) -> bytes:
        return json.dumps({"type": kind, "challenge": challenge, "origin": origin}).encode()

    def create(self, opts: dict, origin: str) -> dict:
        rp_hash = hashlib.sha256(opts["rp"]["id"].encode()).digest()
        att_data = b"\x00" * 16 + struct.pack(">H", len(self.cred_id)) + self.cred_id + self._cose()
        auth_data = rp_hash + bytes([0x45]) + struct.pack(">I", 0) + att_data  # UP|UV|AT
        att = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth_data})
        cid = _b64(self.cred_id)
        return {
            "id": cid, "rawId": cid, "type": "public-key", "clientExtensionResults": {},
            "response": {"clientDataJSON": _b64(self._cdj("webauthn.create", opts["challenge"], origin)),
                         "attestationObject": _b64(att), "transports": ["internal"]},
        }

    def get(self, opts: dict, origin: str, challenge: str | None = None) -> dict:
        self.count += 1
        auth_data = hashlib.sha256(opts["rpId"].encode()).digest() + bytes([0x05]) + struct.pack(">I", self.count)
        cdj = self._cdj("webauthn.get", challenge or opts["challenge"], origin)
        sig = self.key.sign(auth_data + hashlib.sha256(cdj).digest(), ec.ECDSA(hashes.SHA256()))
        cid = _b64(self.cred_id)
        return {
            "id": cid, "rawId": cid, "type": "public-key", "clientExtensionResults": {},
            "response": {"clientDataJSON": _b64(cdj), "authenticatorData": _b64(auth_data),
                         "signature": _b64(sig)},
        }


LOCAL = "http://localhost:8189"


def _local_client() -> TestClient:
    return _client(LOOPBACK, base=LOCAL)


def _register(c: TestClient, a: SoftAuthenticator, origin: str = LOCAL):
    opts = c.post("/api/account/passkeys/register/options").json()
    return c.post("/api/account/passkeys/register/verify",
                  json={"credential": a.create(opts, origin), "label": "test device"})


@needs_webauthn
def test_passkey_register_then_login(auth):
    c = _local_client()
    _login(c)
    a = SoftAuthenticator()
    opts = c.post("/api/account/passkeys/register/options").json()
    assert opts["rp"]["id"] == "localhost"
    assert opts["authenticatorSelection"]["userVerification"] == "required"
    assert opts["authenticatorSelection"]["authenticatorAttachment"] == "platform"
    r = c.post("/api/account/passkeys/register/verify",
               json={"credential": a.create(opts, LOCAL), "label": "test device"})
    assert r.status_code == 200, r.text
    pk_file = auth.with_name("passkeys.json")
    assert (pk_file.stat().st_mode & 0o077) == 0
    listed = c.get("/api/account/passkeys").json()
    assert listed["rp_id"] == "localhost" and listed["passkeys"][0]["label"] == "test device"
    assert "public_key" not in listed["passkeys"][0]

    fresh = _local_client()
    lo = fresh.post("/login/passkey/options").json()
    assert lo["rpId"] == "localhost" and lo["userVerification"] == "required"
    r = fresh.post("/login/passkey/verify", json=a.get(lo, LOCAL))
    assert r.status_code == 200, r.text
    assert "httponly" in r.headers["set-cookie"].lower()
    assert fresh.get("/api/me").status_code == 200
    assert json.loads(pk_file.read_text())["credentials"][0]["sign_count"] == 1


@needs_webauthn
def test_passkey_login_rejects_replay_wrong_origin_and_bad_sig(auth):
    c = _local_client()
    _login(c)
    a = SoftAuthenticator()
    assert _register(c, a).status_code == 200
    lo = _local_client().post("/login/passkey/options").json()
    good = a.get(lo, LOCAL)
    assert _local_client().post("/login/passkey/verify", json=good).status_code == 200
    # Same challenge again — single use.
    assert _local_client().post("/login/passkey/verify", json=good).status_code == 401
    lo = _local_client().post("/login/passkey/options").json()
    assert _local_client().post("/login/passkey/verify", json=a.get(lo, "http://evil.localhost:8189")).status_code == 401
    lo = _local_client().post("/login/passkey/options").json()
    forged = a.get(lo, LOCAL)
    forged["response"]["signature"] = _b64(b"\x30\x06\x02\x01\x01\x02\x01\x01")
    assert _local_client().post("/login/passkey/verify", json=forged).status_code == 401
    lo = _local_client().post("/login/passkey/options").json()
    stranger = SoftAuthenticator()
    assert _local_client().post("/login/passkey/verify", json=stranger.get(lo, LOCAL)).status_code == 401


@needs_webauthn
def test_passkey_registration_needs_session_and_secure_host(auth):
    assert _local_client().post("/api/account/passkeys/register/options").status_code == 401
    lan = _client(LAN, base="http://10.20.30.177:8089")
    _login(lan)
    assert lan.post("/api/account/passkeys/register/options").status_code == 400
    # localhost only counts from a loopback peer.
    spoof = _client(LAN, base="http://localhost:8089")
    _login(spoof)
    assert spoof.post("/api/account/passkeys/register/options").status_code == 400
    assert _client(LAN, base="http://10.20.30.177:8089").post("/login/passkey/options").status_code == 400


@needs_webauthn
def test_passkey_rp_for_tunnel_hostname(auth):
    c = _client(LOOPBACK, base="https://console.jcronq.com")
    _login(c)
    opts = c.post("/api/account/passkeys/register/options").json()
    assert opts["rp"]["id"] == "console.jcronq.com"
    a = SoftAuthenticator()
    r = c.post("/api/account/passkeys/register/verify",
               json={"credential": a.create(opts, "https://console.jcronq.com")})
    assert r.status_code == 200, r.text
    # Registered for the tunnel host → not offered on localhost.
    assert _local_client().post("/login/passkey/options").status_code == 404


@needs_webauthn
def test_passkey_delete(auth):
    c = _local_client()
    _login(c)
    _register(c, SoftAuthenticator())
    pid = c.get("/api/account/passkeys").json()["passkeys"][0]["id"]
    assert c.post(f"/api/account/passkeys/{pid}/delete").status_code == 200
    assert c.get("/api/account/passkeys").json()["passkeys"] == []
    assert c.post(f"/api/account/passkeys/{pid}/delete").status_code == 404


# ─── 8. audit fixes (2026-12-19) ─────────────────────────────────────


def test_public_body_cap_declared_and_chunked(auth):
    c = _client(LAN)
    big = "x" * (sec.PUBLIC_MAX_BODY + 10)
    r = c.post("/login", data={"username": "jason", "password": big})
    assert r.status_code == 413
    # No Content-Length (chunked): the streamed count still trips.
    def gen():
        for _ in range(3):
            yield b'{"pad":"' + b"y" * sec.PUBLIC_MAX_BODY + b'"}'
    r = c.post("/login/passkey/verify", content=gen(), headers={"Content-Type": "application/json"})
    assert r.status_code in (400, 413)
    assert r.status_code != 500


def test_dns_rebinding_host_refused(auth):
    evil = _client(LAN, base="http://rebind.attacker.example:8089")
    assert evil.get("/login").status_code == 421
    assert _login(evil).status_code == 421
    for ok in ("http://10.20.30.177:8089", "http://aimax1:8089", "http://localhost:8089",
               "https://console.jcronq.com", "https://console-home.jcronq.com",
               "https://console-bazzite.jcronq.com:8443"):
        assert _client(LAN, base=ok).get("/login").status_code == 200, ok
    # Sent as a Host header: TestClient before Starlette 1.0 (uv.lock has 0.52)
    # can't parse an IPv6 base_url.
    v6 = _client(LAN, base="http://localhost:8089").get("/login", headers={"Host": "[::1]:8089"})
    assert v6.status_code == 200


def test_websocket_scope_gated(auth):
    from starlette.websockets import WebSocketDisconnect

    @main.app.websocket("/api/_ws_probe")
    async def _probe(ws: WebSocket):  # pragma: no cover — must never be reached unauthenticated
        await ws.accept()
        await ws.send_text("in")
        await ws.close()

    try:
        c = _client(LAN)
        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect("/api/_ws_probe") as ws:
                ws.receive_text()
        _login(c)
        with c.websocket_connect("/api/_ws_probe") as ws:
            assert ws.receive_text() == "in"
        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect("/api/_ws_probe", headers={"Origin": "https://evil.example"}) as ws:
                ws.receive_text()
    finally:
        main.app.router.routes[:] = [r for r in main.app.router.routes if getattr(r, "path", "") != "/api/_ws_probe"]


def test_pi_models_api_key_never_leaves_server(auth, tmp_path, monkeypatch):
    secret = "sk-" + secrets.token_hex(12)
    f = tmp_path / "pi-models.json"
    f.write_text(json.dumps({"providers": {"litellm": {"baseUrl": "http://x", "apiKey": secret, "models": []}}}, indent=2))
    monkeypatch.setitem(main.CONFIG_FILES, "pi-models.json",
                        {**main.CONFIG_FILES["pi-models.json"], "path": f, "services_to_bounce": []})
    c = _client(LAN)
    _login(c)
    got = c.get("/api/config/pi-models.json")
    assert got.status_code == 200 and secret not in got.text
    text = got.json()["text"]
    assert "__redacted_apiKey_0__" in text
    edited = text.replace('"http://x"', '"http://y"')
    d = c.post("/api/config/pi-models.json/diff", json={"text": edited}).json()
    assert d["changed"] and d["parse_error"] is None and secret not in json.dumps(d)
    r = c.post("/api/config/pi-models.json/apply", json={"text": edited, "bounce": False})
    assert r.json()["ok"], r.text
    on_disk = json.loads(f.read_text())["providers"]["litellm"]
    assert on_disk == {"baseUrl": "http://y", "apiKey": secret, "models": []}
    bad = c.post("/api/config/pi-models.json/apply", json={"text": text.replace("_0__", "_7__"), "bounce": False})
    assert bad.status_code == 400


def test_attachment_active_types_neutralised(auth, tmp_path, monkeypatch):
    monkeypatch.setattr(main, "CHAT_MODE", "podman-exec")
    monkeypatch.setattr(main, "CHAT_ATTACH_DIR", tmp_path)
    (tmp_path / "0123456789ab-evil.js").write_text("alert(1)")
    (tmp_path / "0123456789ab-page.html").write_text("<script>alert(1)</script>")
    (tmp_path / "0123456789ab-pic.png").write_bytes(b"\x89PNG\r\n")
    c = _client(LAN)
    _login(c)
    for name in ("0123456789ab-evil.js", "0123456789ab-page.html"):
        r = c.get(f"/api/chat/attachments/{name}")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("application/octet-stream"), name
        assert r.headers["content-disposition"].startswith("attachment")
        assert "sandbox" in r.headers["content-security-policy"]
    r = c.get("/api/chat/attachments/0123456789ab-pic.png")
    assert r.headers["content-type"] == "image/png"


def test_statussite_attachment_path_rejects_encoded_tricks(auth, monkeypatch):
    monkeypatch.setattr(main, "CHAT_MODE", "statussite")
    c = _client(LAN)
    _login(c)
    for p in ("2026-12-19/%252e%252e%252fkey", "2026-12-19/a%3Fk=x", "2026-12-19/a%5C..%5Ckey"):
        assert c.get(f"/api/chat/attachments/{p}").status_code == 404, p


def test_sessions_revoke_kills_other_cookies(auth):
    a, b = _client(LAN), _client(("10.20.30.60", 1))
    _login(a), _login(b)
    assert b.get("/api/me").status_code == 200
    assert a.post("/api/account/sessions/revoke").status_code == 200
    assert a.get("/api/me").status_code == 200
    assert b.get("/api/me").status_code == 401


def test_passkeys_only_on_our_hostnames_over_https(auth):
    # Plain http on either passkey host (spoofed Host), a LAN IP, a LAN name,
    # and the Bazzite LAN https name (password-only; passkeys stay on ours).
    for base in ("http://console-home.jcronq.com", "http://console.jcronq.com",
                 "http://10.20.30.177:8089", "https://aimax1.lan",
                 "https://console-bazzite.jcronq.com:8443"):
        c = _client(LAN, base=base)
        _login(c)
        assert c.post("/api/account/passkeys/register/options").status_code == 400, base
        assert c.post("/login/passkey/options").status_code == 400, base


def test_password_spray_does_not_lock_out_passkey_login(auth, monkeypatch):
    monkeypatch.setattr(sec.PRINCIPAL_LIMITER, "per_ip", 3)
    for i in range(3):
        _login(_client((f"10.9.0.{i}", 1)), "wrong")
    assert _login(_client(("10.9.1.1", 1))).status_code == 429
    # Passkey ceremony is per-IP only: reaches the handler (404 = no passkey yet), not 429.
    assert _local_client().post("/login/passkey/options").status_code in (404, 503)


# ─── red-team pass 2026-12-19 ────────────────────────────────────────


def test_voice_body_over_cap_refused_before_spooling(auth):
    """voice.py's 20 MB check runs after Starlette spooled the whole
    multipart body; the middleware must refuse a bigger body up front."""
    c = _client(LAN)
    _login(c)
    cap = main._VOICE_MAX_BODY
    big = b"x" * (cap + 1)
    r = c.post("/api/voice/transcribe", content=big,
               headers={"Content-Type": "multipart/form-data; boundary=x"})
    assert r.status_code == 413
    # Chunked (no Content-Length): the streamed count trips too.
    def gen():
        for _ in range(3):
            yield b"y" * (cap // 2)
    r = c.post("/api/voice/transcribe", content=gen(),
               headers={"Content-Type": "multipart/form-data; boundary=x"})
    # FastAPI's form parser turns the mid-stream refusal into a 400.
    assert r.status_code in (400, 413)
    # Other authenticated routes keep the chat-upload ceiling.
    r = c.post("/api/chat/mutate", content=big, headers={"Content-Type": "application/json"})
    assert r.status_code != 413


def test_any_xml_type_served_as_download():
    for t in ("application/rss+xml", "application/xslt+xml", "text/xml; charset=utf-8",
              "application/atom+xml", "image/svg+xml", "TEXT/HTML"):
        assert main._served_ctype(t) == "application/octet-stream", t
    for t in ("image/png", "video/mp4", "application/pdf", "text/plain"):
        assert main._served_ctype(t) == t


def test_upload_with_active_extension_refused_whatever_its_declared_type(auth, tmp_path, monkeypatch):
    assert main._chat_mime("page.html", "image/png") is None
    assert main._chat_mime("evil.xhtml", "image/png") is None
    assert main._chat_mime("evil.js", "text/plain") is None
    assert main._chat_mime("pic.svg", "image/svg+xml") == "image/svg+xml"  # allowed; served as download
    assert main._chat_mime("pic.png", "image/png") == "image/png"
    monkeypatch.setattr(main, "CHAT_MODE", "podman-exec")
    store = tmp_path / "attach"
    monkeypatch.setattr(main, "CHAT_ATTACH_DIR", store)
    c = _client(LAN)
    _login(c)
    r = c.post("/api/chat", data={"text": ""},
               files={"attachments": ("polyglot.html", b"<script>1</script>", "image/png")})
    assert r.status_code == 415
    assert not store.exists() or list(store.iterdir()) == []
