"""alice-console security layer — the console's own gate, independent of
whatever sits in front of it (Cloudflare Access on the tunnel, nothing on
the LAN).

* ``SecurityMiddleware`` — deny-by-default: every path needs a valid
  session except the explicit ``PUBLIC_PATHS`` / ``PUBLIC_PREFIXES``
  (login page + its assets, logout, healthz, the code bundles deploy.sh
  hash-checks). Refuses cross-origin unsafe requests (CSRF) and adds the
  security headers (CSP, frame-ancestors, nosniff, …) to every response.
  New routes — including ``include_router`` ones — are gated without
  anyone remembering ``Depends(require_session)``.
* ``LoginLimiter`` — in-memory brute-force limit, per client IP plus a
  global cap (a password spray from many IPs still stops).
* ``client_ip`` / ``is_https`` — proxy-aware only for loopback peers:
  cloudflared reaches the console on 127.0.0.1, a LAN client can't
  claim to be https or another IP.
* Passkeys (WebAuthn, py_webauthn) — ``register(app, m)`` adds the
  ceremony routes, the change-password route and the account page
  assets. ``m`` is ``backend.main`` (session + auth-file helpers).
"""

from __future__ import annotations

import json
import os
import secrets
import time
from collections import OrderedDict, deque
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from typing import Any, Callable
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response

# ─── request facts ───────────────────────────────────────────────────

_LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def _peer(request: Request) -> str:
    return request.client.host if request.client else ""


def _peer_is_loopback(request: Request) -> bool:
    return _peer(request) in _LOOPBACK


def client_ip(request: Request) -> str:
    """The real client address. ``CF-Connecting-IP`` counts only when the
    TCP peer is loopback (cloudflared); from a LAN peer it's ignored."""
    if _peer_is_loopback(request):
        cf = (request.headers.get("cf-connecting-ip") or "").strip()
        if cf:
            return cf
    return _peer(request) or "unknown"


def is_https(request: Request) -> bool:
    """True if the browser's connection is https. ``request.url.scheme``
    is already https when uvicorn's ``--proxy-headers`` trusted the
    peer; the header fallback likewise only trusts a loopback peer."""
    if request.url.scheme == "https":
        return True
    return _peer_is_loopback(request) and (
        request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower() == "https"
    )


# ─── brute-force limiter ─────────────────────────────────────────────


class LoginLimiter:
    """Sliding-window failure counter. ``check`` → seconds to wait (0 =
    go ahead); ``fail`` records a failure; ``success`` clears the IP."""

    def __init__(self, per_ip: int = 5, global_max: int = 30, window_s: float = 900.0) -> None:
        self.per_ip, self.global_max, self.window_s = per_ip, global_max, window_s
        self._ip: dict[str, deque[float]] = {}
        self._all: deque[float] = deque()

    def reset(self) -> None:
        self._ip.clear()
        self._all.clear()

    def _prune(self, q: deque[float], now: float) -> None:
        while q and q[0] <= now - self.window_s:
            q.popleft()

    def check(self, ip: str) -> int:
        now = time.monotonic()
        self._prune(self._all, now)
        q = self._ip.get(ip)
        if q is not None:
            self._prune(q, now)
            if not q:
                del self._ip[ip]
        waits = []
        if q is not None and len(q) >= self.per_ip:
            waits.append(q[0] + self.window_s - now)
        if len(self._all) >= self.global_max:
            waits.append(self._all[0] + self.window_s - now)
        return max(1, int(max(waits)) + 1) if waits else 0

    def fail(self, ip: str) -> None:
        now = time.monotonic()
        self._ip.setdefault(ip, deque()).append(now)
        self._all.append(now)

    def success(self, ip: str) -> None:
        self._ip.pop(ip, None)

    def guard(self, request: Request) -> str:
        """Raise 429 if this client is locked out; return its key."""
        ip = client_ip(request)
        wait = self.check(ip)
        if wait:
            raise HTTPException(
                status_code=429,
                detail="too many attempts — try again later",
                headers={"Retry-After": str(wait)},
            )
        return ip


LIMITER = LoginLimiter()

# ─── middleware: deny-by-default + CSRF + headers ────────────────────

# Reachable without a session. Everything else — every /api/* route,
# every future route — requires one. Static code is public on purpose:
# it's the public repo's code, and deploy.sh hash-checks it with curl.
PUBLIC_PATHS = frozenset(
    {
        "/",  # redirects to /login itself when there's no session
        "/login",
        "/login.js",
        "/passkey.js",
        "/login/passkey/options",
        "/login/passkey/verify",
        "/logout",
        "/healthz",
        "/favicon.ico",
        "/style.css",
        "/app.js",
        "/account.js",
        "/pi_models_form.js",
        "/inference_cache.js",
        "/inference_cache.css",
    }
)
PUBLIC_PREFIXES = ("/shared/alice-chat/",)

_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

CSP = "; ".join(
    [
        "default-src 'self'",
        "script-src 'self'",
        # Shadow-DOM <style> blocks + style="" attributes throughout.
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data: blob:",
        # blob: attachment previews + TTS audio; data: iOS silent-wav unlock.
        "media-src 'self' blob: data:",
        "connect-src 'self'",
        "font-src 'self' data:",
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ]
)

STATIC_HEADERS = {
    "content-security-policy": CSP,
    "x-frame-options": "DENY",
    "x-content-type-options": "nosniff",
    "referrer-policy": "same-origin",
    "permissions-policy": "microphone=(self), camera=(), geolocation=()",
    "cross-origin-opener-policy": "same-origin",
}


def path_is_public(path: str) -> bool:
    return path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)


def origin_ok(request: Request) -> bool:
    """Same-origin check for unsafe methods. Browsers always send Origin
    on cross-site POSTs; ``Origin: null`` (sandboxed / file:) is refused.
    No Origin and no Referer = a non-browser client (curl, scripts) —
    not a CSRF vector, allowed. Compared on host[:port] against Host:
    behind the tunnel both are the public hostname."""
    host = (request.headers.get("host") or "").lower()
    origin = request.headers.get("origin")
    if origin is not None:
        if origin == "null":
            return False
        return urlsplit(origin).netloc.lower() == host
    referer = request.headers.get("referer")
    if referer:
        return urlsplit(referer).netloc.lower() == host
    return True


class SecurityMiddleware:
    """Pure ASGI (not BaseHTTPMiddleware) so SSE / FileResponse streams
    pass straight through."""

    def __init__(
        self,
        app: Any,
        *,
        session_ok: Callable[[str | None], bool],
        cookie_name: str,
        bypass: Callable[[], bool] = lambda: False,
    ) -> None:
        self.app = app
        self.session_ok = session_ok
        self.cookie_name = cookie_name
        # Tests that override require_session also bypass the gate here.
        self.bypass = bypass

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        path = scope.get("path") or "/"
        https = is_https(request)

        async def send_wrapped(message: dict) -> None:
            if message["type"] == "http.response.start":
                headers = [
                    (k, v)
                    for k, v in message.get("headers", [])
                    if k.decode("latin-1").lower() not in STATIC_HEADERS
                ]
                for k, v in STATIC_HEADERS.items():
                    headers.append((k.encode(), v.encode()))
                if https:
                    headers.append((b"strict-transport-security", b"max-age=31536000"))
                if path.startswith("/api/") and not any(
                    k.lower() == b"cache-control" for k, _ in headers
                ):
                    headers.append((b"cache-control", b"no-store"))
                message = {**message, "headers": headers}
            await send(message)

        deny: Response | None = None
        if scope["method"] not in _SAFE_METHODS and not origin_ok(request):
            deny = JSONResponse({"detail": "cross-origin request refused"}, status_code=403)
        elif not path_is_public(path) and not self.bypass():
            cookie = request.cookies.get(self.cookie_name)
            if not self.session_ok(cookie):
                deny = JSONResponse({"detail": "no session"}, status_code=401)
        if deny is not None:
            await deny(scope, receive, send_wrapped)
            return
        await self.app(scope, receive, send_wrapped)


# ─── auth file + passkey store ───────────────────────────────────────


def write_private_json(path: Path, doc: dict[str, Any]) -> None:
    """Atomic write, mode 600 from the start (never briefly world-readable)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps(doc, indent=2) + "\n")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


MIN_PASSWORD_LEN = 12
PASSKEY_RP_SUFFIX = "jcronq.com"
_CHALLENGE_TTL_S = 300.0
_CHALLENGE_MAX = 64


class _Challenges:
    """Pending WebAuthn challenges, single use, 5-min TTL, bounded."""

    def __init__(self) -> None:
        self._d: OrderedDict[str, tuple[str, float, str]] = OrderedDict()

    def add(self, challenge: str, kind: str, rp_id: str) -> None:
        self._d[challenge] = (kind, time.monotonic() + _CHALLENGE_TTL_S, rp_id)
        while len(self._d) > _CHALLENGE_MAX:
            self._d.popitem(last=False)

    def take(self, challenge: str, kind: str, rp_id: str) -> bool:
        got = self._d.pop(challenge, None)
        return bool(got) and got[0] == kind and got[1] > time.monotonic() and got[2] == rp_id

    def clear(self) -> None:
        self._d.clear()


CHALLENGES = _Challenges()


def passkey_rp(request: Request) -> tuple[str, str]:
    """(rp_id, expected_origin) for this request, or 400. Passkeys work on
    the public hostname (``*.jcronq.com``, https) and — for local browser
    tests — on ``localhost`` from a loopback peer. Plain-http LAN access
    (http://10.20.30.177:8089) is not a secure context: password only."""
    host_hdr = (request.headers.get("host") or "").lower()
    hostname = (urlsplit(f"//{host_hdr}").hostname or "").lower()
    if hostname == PASSKEY_RP_SUFFIX or hostname.endswith("." + PASSKEY_RP_SUFFIX):
        return hostname, f"https://{hostname}"
    if hostname == "localhost" and _peer_is_loopback(request):
        scheme = "https" if is_https(request) else "http"
        return "localhost", f"{scheme}://{host_hdr}"
    raise HTTPException(status_code=400, detail="passkeys are not available on this address")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _webauthn() -> Any:
    try:
        import webauthn  # noqa: PLC0415 — optional until the venv has it
    except ImportError:
        raise HTTPException(status_code=503, detail="passkeys unavailable (webauthn not installed)")
    return webauthn


def _challenge_of(credential: dict[str, Any]) -> str:
    from webauthn.helpers import base64url_to_bytes  # noqa: PLC0415

    try:
        cdj = json.loads(base64url_to_bytes(credential["response"]["clientDataJSON"]))
        return str(cdj["challenge"])
    except Exception:
        raise HTTPException(status_code=400, detail="malformed credential")


# ─── routes ──────────────────────────────────────────────────────────


def register(app: FastAPI, m: ModuleType, frontend_dir: Path) -> None:
    """Passkey ceremonies, change-password, account assets."""
    require_session = m.require_session

    def passkeys_file() -> Path:
        return m.AUTH_FILE.with_name("passkeys.json")

    def load_passkeys() -> dict[str, Any]:
        p = passkeys_file()
        if not p.exists():
            return {"user_id": None, "credentials": []}
        return json.loads(p.read_text())

    for name, ctype in (
        ("login.js", "application/javascript"),
        ("passkey.js", "application/javascript"),
        ("account.js", "application/javascript"),
    ):
        def _asset(name: str = name, ctype: str = ctype) -> Response:
            return FileResponse(frontend_dir / name, media_type=ctype)

        app.add_api_route(f"/{name}", _asset, methods=["GET"], include_in_schema=False)

    # ---- change password ----

    @app.post("/api/account/password")
    async def change_password(request: Request, _s: dict[str, Any] = Depends(require_session)) -> Response:
        ip = LIMITER.guard(request)
        body = await request.json()
        current = str(body.get("current") or "")
        new = str(body.get("new") or "")
        auth = m._load_auth()
        if not m._password_ok(auth, current):
            LIMITER.fail(ip)
            raise HTTPException(status_code=403, detail="current password is wrong")
        if len(new) < MIN_PASSWORD_LEN:
            raise HTTPException(status_code=400, detail=f"new password must be at least {MIN_PASSWORD_LEN} characters")
        if new == current:
            raise HTTPException(status_code=400, detail="new password must differ from the current one")
        salt = secrets.token_bytes(m.SCRYPT_SALT_LEN)
        auth["salt"] = m._b64e(salt)
        auth["hash"] = m._b64e(m._scrypt(new, salt))
        # New session key = every other session (other browsers, a stolen
        # cookie) is dead; this browser gets a fresh cookie below.
        auth["session_key"] = m._b64e(secrets.token_bytes(32))
        auth["password_changed"] = _now_iso()
        write_private_json(m.AUTH_FILE, auth)
        resp = JSONResponse({"ok": True})
        m._issue_session(request, resp, auth)
        return resp

    # ---- passkey registration (needs a session) ----

    @app.get("/api/account/passkeys")
    async def passkeys_list(request: Request, _s: dict[str, Any] = Depends(require_session)) -> dict[str, Any]:
        try:
            rp_id: str | None = passkey_rp(request)[0]
        except HTTPException:
            rp_id = None
        creds = load_passkeys()["credentials"]
        return {
            "rp_id": rp_id,
            "passkeys": [
                {k: c.get(k) for k in ("id", "label", "created", "last_used", "rp_id")} for c in creds
            ],
        }

    @app.post("/api/account/passkeys/register/options")
    async def passkey_register_options(request: Request, s: dict[str, Any] = Depends(require_session)) -> Response:
        wa = _webauthn()
        from webauthn.helpers import base64url_to_bytes, bytes_to_base64url  # noqa: PLC0415
        from webauthn.helpers.structs import (  # noqa: PLC0415
            AuthenticatorAttachment,
            AuthenticatorSelectionCriteria,
            PublicKeyCredentialDescriptor,
            ResidentKeyRequirement,
            UserVerificationRequirement,
        )

        rp_id, _origin = passkey_rp(request)
        store = load_passkeys()
        if not store.get("user_id"):
            store["user_id"] = bytes_to_base64url(secrets.token_bytes(32))
            write_private_json(passkeys_file(), store)
        username = s.get("u") or "jason"
        opts = wa.generate_registration_options(
            rp_id=rp_id,
            rp_name="alice-console",
            user_name=username,
            user_display_name=username,
            user_id=base64url_to_bytes(store["user_id"]),
            authenticator_selection=AuthenticatorSelectionCriteria(
                authenticator_attachment=AuthenticatorAttachment.PLATFORM,
                resident_key=ResidentKeyRequirement.PREFERRED,
                user_verification=UserVerificationRequirement.REQUIRED,
            ),
            exclude_credentials=[
                PublicKeyCredentialDescriptor(id=base64url_to_bytes(c["id"]))
                for c in store["credentials"]
                if c.get("rp_id") == rp_id
            ],
        )
        CHALLENGES.add(bytes_to_base64url(opts.challenge), "register", rp_id)
        return Response(wa.options_to_json(opts), media_type="application/json")

    @app.post("/api/account/passkeys/register/verify")
    async def passkey_register_verify(request: Request, _s: dict[str, Any] = Depends(require_session)) -> dict[str, Any]:
        wa = _webauthn()
        from webauthn.helpers import base64url_to_bytes, bytes_to_base64url  # noqa: PLC0415

        rp_id, origin = passkey_rp(request)
        body = await request.json()
        cred = body.get("credential")
        if not isinstance(cred, dict):
            raise HTTPException(status_code=400, detail="credential required")
        challenge = _challenge_of(cred)
        if not CHALLENGES.take(challenge, "register", rp_id):
            raise HTTPException(status_code=400, detail="challenge expired — try again")
        try:
            v = wa.verify_registration_response(
                credential=cred,
                expected_challenge=base64url_to_bytes(challenge),
                expected_rp_id=rp_id,
                expected_origin=origin,
                require_user_verification=True,
            )
        except Exception as e:
            m.log.warning("passkey registration rejected: %s", type(e).__name__)
            raise HTTPException(status_code=400, detail="passkey registration failed")
        label = str(body.get("label") or "").strip()[:60] or f"passkey {_now_iso()[:10]}"
        store = load_passkeys()
        store["credentials"].append(
            {
                "id": bytes_to_base64url(v.credential_id),
                "public_key": bytes_to_base64url(v.credential_public_key),
                "sign_count": v.sign_count,
                "transports": (cred.get("response") or {}).get("transports") or [],
                "rp_id": rp_id,
                "label": label,
                "created": _now_iso(),
                "last_used": None,
            }
        )
        write_private_json(passkeys_file(), store)
        return {"ok": True, "id": bytes_to_base64url(v.credential_id), "label": label}

    @app.post("/api/account/passkeys/{cred_id}/delete")
    async def passkey_delete(cred_id: str, _s: dict[str, Any] = Depends(require_session)) -> dict[str, Any]:
        store = load_passkeys()
        keep = [c for c in store["credentials"] if c["id"] != cred_id]
        if len(keep) == len(store["credentials"]):
            raise HTTPException(status_code=404, detail="no such passkey")
        store["credentials"] = keep
        write_private_json(passkeys_file(), store)
        return {"ok": True}

    # ---- passkey login (public, rate-limited) ----

    @app.post("/login/passkey/options")
    async def passkey_login_options(request: Request) -> Response:
        LIMITER.guard(request)
        wa = _webauthn()
        from webauthn.helpers import base64url_to_bytes, bytes_to_base64url  # noqa: PLC0415
        from webauthn.helpers.structs import (  # noqa: PLC0415
            PublicKeyCredentialDescriptor,
            UserVerificationRequirement,
        )

        rp_id, _origin = passkey_rp(request)
        creds = [c for c in load_passkeys()["credentials"] if c.get("rp_id") == rp_id]
        if not creds:
            raise HTTPException(status_code=404, detail="no passkey registered for this address")
        opts = wa.generate_authentication_options(
            rp_id=rp_id,
            allow_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(c["id"])) for c in creds],
            user_verification=UserVerificationRequirement.REQUIRED,
        )
        CHALLENGES.add(bytes_to_base64url(opts.challenge), "login", rp_id)
        return Response(wa.options_to_json(opts), media_type="application/json")

    @app.post("/login/passkey/verify")
    async def passkey_login_verify(request: Request) -> Response:
        ip = LIMITER.guard(request)
        wa = _webauthn()
        from webauthn.helpers import base64url_to_bytes  # noqa: PLC0415

        rp_id, origin = passkey_rp(request)
        cred = await request.json()
        if not isinstance(cred, dict):
            raise HTTPException(status_code=400, detail="credential required")
        challenge = _challenge_of(cred)
        store = load_passkeys()
        stored = next(
            (c for c in store["credentials"] if c["id"] == cred.get("id") and c.get("rp_id") == rp_id),
            None,
        )
        if stored is None or not CHALLENGES.take(challenge, "login", rp_id):
            LIMITER.fail(ip)
            raise HTTPException(status_code=401, detail="passkey not accepted")
        try:
            v = wa.verify_authentication_response(
                credential=cred,
                expected_challenge=base64url_to_bytes(challenge),
                expected_rp_id=rp_id,
                expected_origin=origin,
                credential_public_key=base64url_to_bytes(stored["public_key"]),
                credential_current_sign_count=int(stored.get("sign_count") or 0),
                require_user_verification=True,
            )
        except Exception as e:
            m.log.warning("passkey login rejected: %s", type(e).__name__)
            LIMITER.fail(ip)
            raise HTTPException(status_code=401, detail="passkey not accepted")
        stored["sign_count"] = v.new_sign_count
        stored["last_used"] = _now_iso()
        write_private_json(passkeys_file(), store)
        LIMITER.success(ip)
        resp = JSONResponse({"ok": True, "redirect": "/"})
        m._issue_session(request, resp, m._load_auth())
        return resp
