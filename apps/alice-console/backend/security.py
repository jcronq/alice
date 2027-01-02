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
* ``via_home_proxy`` / ``via_tunnel`` / ``is_lan_request`` — which path a
  request took, from the listener it arrived on (not its Host: both paths
  use console.jcronq.com).
* Passkeys (WebAuthn, py_webauthn) — ``register(app, m)`` adds the
  ceremony routes, the change-password route and the account page
  assets. ``m`` is ``backend.main`` (session + auth-file helpers).
"""

from __future__ import annotations

import functools
import json
import os
import re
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

from . import parts
from .push import endpoint_in
from .still_here import StillHere, socket_while_here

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


# Headers Cloudflare adds to every request it forwards through the tunnel.
# Any ``cf-*`` header (incl. a forged ``Cf-Access-Authenticated-User-Email``)
# means "not a plain home-network browser".
_CF_HEADERS = ("cf-ray", "cf-connecting-ip", "cf-access-jwt-assertion", "cf-visitor")


def _has_cf_header(request: Request) -> bool:
    return any(k.lower().startswith("cf-") for k in request.headers.keys())


def home_proxy_port() -> int:
    """Port of the loopback-only listener the home https front (cozyhem-tls
    Caddy) proxies to; 0 = none. ``backend/serve.py`` binds it on
    127.0.0.1 next to the main listener. cloudflared's ingress is the main
    port, so a tunnel request can never arrive here."""
    try:
        return int(os.environ.get("ALICE_CONSOLE_HOME_PROXY_PORT", "8088") or 0)
    except ValueError:
        return 0


def via_home_proxy(request: Request) -> bool:
    """True if the request came in on the home-proxy listener (the local
    socket, not anything the client sent). Split-horizon DNS makes
    ``console.jcronq.com`` reach the console both ways, so the hostname
    no longer says which path a request took; the listener does."""
    port = home_proxy_port()
    server = request.scope.get("server") or (None, None)
    return bool(port) and server[1] == port and str(server[0]) in ("127.0.0.1", "::1")


def _hostname(request: Request) -> str:
    return (urlsplit(f"//{(request.headers.get('host') or '').strip()}").hostname or "").lower().rstrip(".")


def via_tunnel(request: Request) -> bool:
    """True for a Cloudflare-tunnel request: the main listener, https (only
    a trusted loopback proxy can make it https) and the tunnel hostname.
    cloudflared enforces Access (``access.required`` + audTag) before it
    forwards, so the ``Cf-Access-*`` headers on such a request are Access's.
    Never true on the home-proxy listener, whatever headers it carries."""
    return not via_home_proxy(request) and _hostname(request) == TUNNEL_RP_ID and is_https(request)


def is_lan_request(request: Request) -> bool:
    """True only for a browser on the home network: no Cloudflare-forwarded
    headers, a private/loopback client address, and either the home-proxy
    listener (Caddy; client address = its X-Forwarded-For, which uvicorn
    trusts from 127.0.0.1 only and Caddy never takes from the client) or,
    on the main listener, not the tunnel hostname. Any one signal that says
    "internet" makes the answer no. (Home setup links are LAN-only.)"""
    import ipaddress  # noqa: PLC0415

    if _has_cf_header(request):
        return False
    if not via_home_proxy(request):
        hostname = _hostname(request)
        if hostname == TUNNEL_RP_ID or hostname.endswith("." + TUNNEL_RP_ID):
            return False
    ip = client_ip(request)
    if ip == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    # Explicit home-network ranges (``is_private`` also counts documentation
    # and other reserved blocks, which aren't "the LAN").
    return any(addr in ipaddress.ip_network(n) for n in _LAN_NETS if ipaddress.ip_network(n).version == addr.version)


_LAN_NETS = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "::1/128", "fc00::/7", "fe80::/10")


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

    def check(self, ip: str, global_cap: bool = True) -> int:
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
        if global_cap and len(self._all) >= self.global_max:
            waits.append(self._all[0] + self.window_s - now)
        return max(1, int(max(waits)) + 1) if waits else 0

    def fail(self, ip: str, global_cap: bool = True) -> None:
        now = time.monotonic()
        self._ip.setdefault(ip, deque()).append(now)
        if global_cap:
            self._all.append(now)

    def success(self, ip: str) -> None:
        self._ip.pop(ip, None)

    def guard(self, request: Request, global_cap: bool = True) -> str:
        """Raise 429 if this client is locked out; return its key.

        ``global_cap=False`` (passkey routes): per-IP only. A passkey
        can't be guessed, so a password spray that trips the global cap
        must not also lock Jason out of passkey login."""
        ip = client_ip(request)
        wait = self.check(ip, global_cap)
        if wait:
            raise HTTPException(
                status_code=429,
                detail="too many attempts — try again later",
                headers={"Retry-After": str(wait)},
            )
        return ip


LIMITER = LoginLimiter()
# Password attempts per *attempted username* (not one global bucket: a
# spray from many addresses must not lock every person out — CozyHem
# red-team lesson). Keys are "user:<name>".
PRINCIPAL_LIMITER = LoginLimiter(per_ip=10, global_max=10**9)


def guard_principal(name: str) -> str:
    key = "user:" + name[:64]
    wait = PRINCIPAL_LIMITER.check(key, global_cap=False)
    if wait:
        raise HTTPException(status_code=429, detail="too many attempts — try again later",
                            headers={"Retry-After": str(wait)})
    return key

# ─── middleware: deny-by-default + CSRF + headers ────────────────────

# Reachable without a session. Everything else — every /api/* route,
# every future route — requires one. Static code is public on purpose:
# it's the public repo's code, and deploy.sh hash-checks it with curl.
PUBLIC_PATHS = frozenset(
    {
        "/",  # redirects to /login itself when there's no session
        "/swipe/",  # the same; every file under it needs a session
        "/move/",  # the same
        "/login",
        "/login.js",
        "/passkey.js",
        "/login/passkey/options",
        "/login/passkey/verify",
        "/logout",
        "/healthz",
        # One-time passkey setup links (backend/setup_links.py): the token is
        # the credential; each route checks it, the host and the network.
        "/setup",
        "/setup.js",
        "/setup/passkey/options",
        "/setup/passkey/verify",
        # The first sign-in (backend/first_run.py): the one-time code is the credential.
        "/welcome",
        "/welcome.js",
        "/api/first-run",
        "/home.js",
        "/voice_extra.js",   # the code only; the switch is behind /api/voice-extra
        "/home.css",
        "/favicon.ico",
        "/style.css",
        "/app.js",
        "/in_app.js",
        "/nav.js",
        "/review.js",
        "/read_aloud.js",
        "/model_notes.js",   # the code only; the notes are behind /api/nav/
        "/connection.js",
        "/account.js",
        "/secrets.js",   # the code only; the list is behind /api/secrets
        "/voice_config.js",
        "/pi_models_form.js",
        "/inference_cache.js",
        "/inference_cache.css",
        # Home-screen app (PWA): fetched before login.
        "/manifest.webmanifest",
        "/apple-touch-icon.png",
        "/icons/icon-192.png",
        "/icons/icon-512.png",
        "/icons/icon-maskable-512.png",
        # Web push (backend/push.py). The service worker is static code like
        # app.js; the browser re-fetches it for update checks, which must not
        # die on a console-session boundary. The VAPID public key is public
        # by design (every push service is handed it). Subscriptions, test
        # sends and presence stay session-gated.
        "/sw.js",
        "/push.js",
        "/api/push/vapid-public-key",
    }
)
# /review/<slug>: like "/", the route itself sends a signed-out visitor to
# /login. It only ever serves the app; the item is behind /api/review/.
PUBLIC_PREFIXES = ("/shared/alice-chat/", "/review/")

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


# Attachments are user/Alice-supplied bytes served from our origin. They
# get a CSP of their own: even if one is opened directly (or a type check
# slips), it can't run script or be pulled in as a same-origin script.
ATTACHMENT_PREFIX = "/api/chat/attachments/"
REVIEW_FILE_RE = re.compile(r"/api/review/[^/]+/file/.+")
ATTACHMENT_CSP = "default-src 'none'; img-src 'self' data:; media-src 'self'; style-src 'unsafe-inline'; sandbox"
# Chrome shows a blank page for a PDF in a sandbox. Its viewer runs outside our
# origin, and nosniff keeps other bytes from passing as a PDF.
PDF_CSP = ATTACHMENT_CSP.removesuffix("; sandbox")

# Body caps. Public routes (login form, passkey JSON) take a few hundred
# bytes; without a cap an unauthenticated client could make Starlette
# spool an arbitrarily large body to disk before any handler runs.
PUBLIC_MAX_BODY = 64 * 1024

# Host names a browser may legitimately use: IP literals, single-label
# LAN names (``aimax1``), LAN-only suffixes, localhost, and ours. Anything
# else is a DNS-rebinding page pointing its own domain at the console.
_LAN_SUFFIXES = (".local", ".lan", ".home.arpa", ".localdomain", ".internal")
OUR_DOMAIN = "jcronq.com"


def host_allowed(host_hdr: str) -> bool:
    import ipaddress  # noqa: PLC0415

    hostname = (urlsplit(f"//{host_hdr.strip()}").hostname or "").lower().rstrip(".")
    if not hostname:
        return False
    try:
        ipaddress.ip_address(hostname)
        return True
    except ValueError:
        pass
    if hostname == "localhost" or "." not in hostname:
        return True
    if parts.address_host() and hostname == parts.address_host():
        return True
    if not parts.home() and (hostname == OUR_DOMAIN or hostname.endswith("." + OUR_DOMAIN)):
        return True
    return hostname.endswith(_LAN_SUFFIXES)


class _BodyTooLarge(Exception):
    pass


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
        max_body: int = 0,
        too_large_detail: str = "request body too large",
        prefix_caps: tuple[tuple[str, int], ...] = (),
        authorize: Callable[[str | None, str, str], bool] | None = None,
        plain_http: Callable[[Request], Response | None] | None = None,
        holder: Callable[[str | None, str], Any] | None = None,
    ) -> None:
        self.app = app
        # Whose session a cookie is, for a path; asked again while a socket is open.
        self.holder = holder
        self.session_ok = session_ok
        # Role gate (principals.route_allowed): a valid session that may
        # not reach this route (a household member on /api/config) → 403.
        self.authorize = authorize
        # Passkey-only mode: a plain-http LAN request gets a redirect to the
        # https home address (or 403), never a login or a session.
        self.plain_http = plain_http
        self.cookie_name = cookie_name
        # Cap for authenticated requests (0 = none); public ones get
        # PUBLIC_MAX_BODY.
        self.max_body = max_body
        self.too_large_detail = too_large_detail
        # Tighter caps for authenticated path prefixes (e.g. voice clips):
        # refused on the header before Starlette spools the multipart body
        # to disk, which happens before any handler-level size check.
        self.prefix_caps = prefix_caps
        # Tests that override require_session also bypass the gate here.
        self.bypass = bypass

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] == "websocket":
            # Every WebSocket route: refuse unless same-origin with a valid
            # session, and close it when that session is gone.
            ws = Request({**scope, "type": "http", "method": "GET"})
            cookie = ws.cookies.get(self.cookie_name)
            origin = ws.headers.get("origin")
            host = (ws.headers.get("host") or "").lower()
            if (
                not host_allowed(host)
                or (origin is not None and urlsplit(origin).netloc.lower() != host)
                or not (
                    self.bypass()
                    or (
                        self.session_ok(cookie)
                        and (self.authorize is None or self.authorize(cookie, "GET", scope.get("path") or "/"))
                    )
                )
            ):
                await send({"type": "websocket.close", "code": 1008})
                return
            if self.holder is None or self.bypass():
                await self.app(scope, receive, send)
                return
            here = StillHere(functools.partial(self.holder, cookie, scope.get("path") or "/"))
            await socket_while_here(self.app, scope, receive, send, here)
            return
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        path = scope.get("path") or "/"
        https = is_https(request)
        attachment = path.startswith(ATTACHMENT_PREFIX) or REVIEW_FILE_RE.fullmatch(path) is not None
        public = path_is_public(path)
        started = False

        async def send_wrapped(message: dict) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                headers = [
                    (k, v)
                    for k, v in message.get("headers", [])
                    if k.decode("latin-1").lower() not in STATIC_HEADERS
                ]
                pdf = any(k.lower() == b"content-type" and v.startswith(b"application/pdf") for k, v in headers)
                for k, v in STATIC_HEADERS.items():
                    if attachment and k == "content-security-policy":
                        v = PDF_CSP if pdf else ATTACHMENT_CSP
                    headers.append((k.encode(), v.encode()))
                if https:
                    headers.append((b"strict-transport-security", b"max-age=31536000"))
                if path.startswith("/api/") and not any(
                    k.lower() == b"cache-control" for k, _ in headers
                ):
                    headers.append((b"cache-control", b"no-store"))
                if not public:
                    # What a browser keeps, it keeps for this sign-in: the next person there
                    # asks for the same address.
                    headers.append((b"vary", b"Cookie"))
                message = {**message, "headers": headers}
                started = True
            await send(message)

        limit = PUBLIC_MAX_BODY if public else self.max_body
        for prefix, cap in self.prefix_caps:
            if path.startswith(prefix):
                limit = min(limit, cap) if limit else cap
        try:
            declared = int(request.headers.get("content-length") or 0)
        except ValueError:
            declared = 0
        deny: Response | None = None
        redirect = self.plain_http(request) if self.plain_http is not None else None
        if redirect is not None:
            deny = redirect
        elif not host_allowed(request.headers.get("host") or ""):
            deny = JSONResponse({"detail": "unknown host"}, status_code=421)
        elif scope["method"] not in _SAFE_METHODS and not origin_ok(request):
            deny = JSONResponse({"detail": "cross-origin request refused"}, status_code=403)
        elif not public and not self.bypass():
            cookie = request.cookies.get(self.cookie_name)
            if not self.session_ok(cookie):
                deny = JSONResponse({"detail": "no session"}, status_code=401)
            elif self.authorize is not None and not self.authorize(cookie, scope["method"], path):
                deny = JSONResponse({"detail": "not available for this account"}, status_code=403)
        too_large = {"detail": "request body too large" if public else self.too_large_detail}
        if deny is None and limit and declared > limit:
            deny = JSONResponse(too_large, status_code=413)
        if deny is not None:
            await deny(scope, receive, send_wrapped)
            return

        recv = receive
        if limit:
            seen = 0

            async def recv() -> dict:  # chunked bodies have no Content-Length
                nonlocal seen
                message = await receive()
                if message["type"] == "http.request":
                    seen += len(message.get("body", b""))
                    if seen > limit:
                        raise _BodyTooLarge
                return message

        try:
            await self.app(scope, recv, send_wrapped)
        except _BodyTooLarge:
            if started:
                raise
            await JSONResponse(too_large, status_code=413)(
                scope, receive, send_wrapped
            )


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
# Passkey relying parties. ``console.jcronq.com`` is THE address, at home and
# away (split-horizon DNS): away it's the Cloudflare tunnel (Access + this
# passkey), at home the UniFi local record → cozyhem-tls Caddy → the
# home-proxy listener (passkey only). Same RP both ways, so one passkey per
# device. ``console-home.jcronq.com`` (public A → 10.20.30.177) is break-glass
# for an internet outage: its own RP, not handed out. Never on plain http.
TUNNEL_RP_ID = "console.jcronq.com"
HOME_RP_ID = "console-home.jcronq.com"  # break-glass
PASSKEY_RP_ID = TUNNEL_RP_ID  # back-compat name
PASSKEY_RP_IDS = (TUNNEL_RP_ID, HOME_RP_ID)
HOME_URL = f"https://{TUNNEL_RP_ID}"
BREAK_GLASS_URL = f"https://{HOME_RP_ID}"
# Passkey delete / sign-out-everywhere / minting an away-from-home link
# need a sign-in this recent (session ``at`` claim).
FRESH_AUTH_S = 300


def require_fresh(s: dict[str, Any]) -> None:
    at = s.get("at")
    if not isinstance(at, (int, float)) or time.time() - at > FRESH_AUTH_S:
        raise HTTPException(status_code=403, detail="fresh sign-in required: sign out and sign in again, then retry")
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


class _Pools:
    """Separate pools: a flood of (public) login ceremonies can't evict a
    signed-in person's registration or a setup-link enrollment."""

    def __init__(self) -> None:
        self.login = _Challenges()
        self.register = _Challenges()
        self.setup = _Challenges()

    def clear(self) -> None:
        for pool in (self.login, self.register, self.setup):
            pool.clear()


CHALLENGES = _Pools()


def passkey_rp(request: Request) -> tuple[str, str]:
    """(rp_id, expected_origin) for this request, or 400. Passkeys work on
    ``PASSKEY_RP_IDS`` over https only and — for local browser tests — on
    ``localhost`` from a loopback peer. Plain http never."""
    host_hdr = (request.headers.get("host") or "").lower()
    hostname = (urlsplit(f"//{host_hdr}").hostname or "").lower()
    if not parts.home() and hostname in PASSKEY_RP_IDS and is_https(request):
        return hostname, f"https://{hostname}"
    if hostname and hostname == parts.address_host() and is_https(request):
        return hostname, parts.address()
    # In a container the computer's own browser comes from Docker's gateway. A passkey for
    # "localhost" only exists in, and is only offered by, a browser on that very computer.
    if hostname == "localhost" and (parts.home() or _peer_is_loopback(request)):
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


def _all_credentials(m: ModuleType) -> list[tuple[Any, dict[str, Any], dict[str, Any]]]:
    """(principal, store, credential) for every principal's passkeys."""
    out = []
    for p in m._principals_map().values():
        f = m._principals.passkeys_path(m.AUTH_FILE, p)
        if not f.exists():
            continue
        try:
            store = json.loads(f.read_text())
        except (OSError, ValueError):
            m.log.warning("unreadable passkey store for %s", p.id)
            continue
        for c in store.get("credentials") or []:
            out.append((p, store, c))
    return out


def _find_credential(m: ModuleType, cred_id: Any, rp_id: str) -> tuple[Any, dict[str, Any], dict[str, Any]] | None:
    if not isinstance(cred_id, str) or not cred_id:
        return None
    return next(
        ((p, st, c) for p, st, c in _all_credentials(m) if c.get("id") == cred_id and c.get("rp_id") == rp_id),
        None,
    )


# ─── routes ──────────────────────────────────────────────────────────


def register(app: FastAPI, m: ModuleType, frontend_dir: Path) -> None:
    """Passkey ceremonies, change-password, account assets. Every account
    route acts on the *session's* principal only (its own auth file,
    passkey store and session key)."""
    require_session = m.require_session
    pr = m._principals

    def passkeys_file(p: Any) -> Path:
        return pr.passkeys_path(m.AUTH_FILE, p)

    def load_passkeys(p: Any) -> dict[str, Any]:
        f = passkeys_file(p)
        if not f.exists():
            return {"user_id": None, "credentials": []}
        return json.loads(f.read_text())

    for name, ctype in (
        ("secrets.js", "application/javascript"),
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
        if m.passkey_only():
            raise HTTPException(status_code=403, detail="password sign-in is off: passkeys only")
        ip = LIMITER.guard(request, global_cap=False)
        body = await request.json()
        current = str(body.get("current") or "")
        new = str(body.get("new") or "")
        p = m._session_principal(_s)
        auth = m._load_auth_for(p)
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
        write_private_json(m._auth_file_for(p), auth)
        app.state.push.store.keep_only(p.id, str(body.get("endpoint") or ""))
        resp = JSONResponse({"ok": True})
        m._issue_session(request, resp, auth, p, auth_at=time.time())
        return resp

    @app.post("/api/account/sessions/revoke")
    async def sessions_revoke(request: Request, _s: dict[str, Any] = Depends(require_session)) -> Response:
        """Sign out everywhere else: a new session key kills every cookie
        (a stolen one included); this browser gets a fresh one. The others get no
        alerts any more either. Body (optional): ``{"endpoint"}``, this browser's
        push subscription, which stays."""
        require_fresh(_s)
        p = m._session_principal(_s)
        auth = m._load_auth_for(p)
        auth["session_key"] = m._b64e(secrets.token_bytes(32))
        auth["sessions_revoked"] = _now_iso()
        write_private_json(m._auth_file_for(p), auth)
        app.state.push.store.keep_only(p.id, await endpoint_in(request))
        resp = JSONResponse({"ok": True})
        m._issue_session(request, resp, auth, p, auth_at=_s.get("at"))
        return resp

    # ---- passkey registration (needs a session) ----

    @app.get("/api/account/passkeys")
    async def passkeys_list(request: Request, _s: dict[str, Any] = Depends(require_session)) -> dict[str, Any]:
        try:
            rp_id: str | None = passkey_rp(request)[0]
        except HTTPException:
            rp_id = None
        creds = load_passkeys(m._session_principal(_s))["credentials"]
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
        p = m._session_principal(s)
        store = load_passkeys(p)
        if not store.get("user_id"):
            store["user_id"] = bytes_to_base64url(secrets.token_bytes(32))
            write_private_json(passkeys_file(p), store)
        username = s.get("u") or p.id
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
        # Bound to this principal: another account's session can't finish
        # this ceremony and file the passkey under the wrong person.
        CHALLENGES.register.add(bytes_to_base64url(opts.challenge), f"register:{p.id}", rp_id)
        return Response(wa.options_to_json(opts), media_type="application/json")

    @app.post("/api/account/passkeys/register/verify")
    async def passkey_register_verify(request: Request, _s: dict[str, Any] = Depends(require_session)) -> dict[str, Any]:
        wa = _webauthn()
        from webauthn.helpers import base64url_to_bytes, bytes_to_base64url  # noqa: PLC0415

        rp_id, origin = passkey_rp(request)
        p = m._session_principal(_s)
        body = await request.json()
        cred = body.get("credential")
        if not isinstance(cred, dict):
            raise HTTPException(status_code=400, detail="credential required")
        challenge = _challenge_of(cred)
        if not CHALLENGES.register.take(challenge, f"register:{p.id}", rp_id):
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
        new_id = bytes_to_base64url(v.credential_id)
        if _find_credential(m, new_id, rp_id) is not None:
            # Already someone's: one authenticator credential, one principal.
            raise HTTPException(status_code=400, detail="passkey registration failed")
        store = load_passkeys(p)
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
        write_private_json(passkeys_file(p), store)
        return {"ok": True, "id": bytes_to_base64url(v.credential_id), "label": label}

    @app.post("/api/account/passkeys/{cred_id}/delete")
    async def passkey_delete(cred_id: str, _s: dict[str, Any] = Depends(require_session)) -> dict[str, Any]:
        require_fresh(_s)
        p = m._session_principal(_s)
        store = load_passkeys(p)
        keep = [c for c in store["credentials"] if c["id"] != cred_id]
        if len(keep) == len(store["credentials"]):
            raise HTTPException(status_code=404, detail="no such passkey")
        store["credentials"] = keep
        write_private_json(passkeys_file(p), store)
        return {"ok": True}

    # ---- passkey login (public, rate-limited) ----

    async def accept_passkey(
        request: Request, ip: str, pool: _Challenges, kind: str, only: str | None = None, cred: Any = None
    ) -> tuple[Any, str]:
        """Check the answer to a challenge from ``pool``: whose passkey it is,
        and the address it is for. ``only``: nobody else's will do. ``cred``: the
        answer, if it isn't the whole request."""
        wa = _webauthn()
        from webauthn.helpers import base64url_to_bytes  # noqa: PLC0415

        rp_id, origin = passkey_rp(request)
        cred = await request.json() if cred is None else cred
        if not isinstance(cred, dict):
            raise HTTPException(status_code=400, detail="credential required")
        challenge = _challenge_of(cred)
        found = _find_credential(m, cred.get("id"), rp_id)
        p, store, stored = found if found is not None else (None, None, None)
        if stored is None or (only is not None and p.id != only) or not pool.take(challenge, kind, rp_id):
            LIMITER.fail(ip, global_cap=False)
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
            LIMITER.fail(ip, global_cap=False)
            raise HTTPException(status_code=401, detail="passkey not accepted")
        stored["sign_count"] = v.new_sign_count
        stored["last_used"] = _now_iso()
        write_private_json(passkeys_file(p), store)
        LIMITER.success(ip)
        return p, rp_id

    @app.post("/login/passkey/options")
    async def passkey_login_options(request: Request) -> Response:
        LIMITER.guard(request, global_cap=False)
        wa = _webauthn()
        from webauthn.helpers import base64url_to_bytes, bytes_to_base64url  # noqa: PLC0415
        from webauthn.helpers.structs import (  # noqa: PLC0415
            PublicKeyCredentialDescriptor,
            UserVerificationRequirement,
        )

        rp_id, _origin = passkey_rp(request)
        creds = [c for _p, _st, c in _all_credentials(m) if c.get("rp_id") == rp_id]
        if not creds:
            raise HTTPException(status_code=404, detail="no passkey registered for this address")
        opts = wa.generate_authentication_options(
            rp_id=rp_id,
            allow_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(c["id"])) for c in creds],
            user_verification=UserVerificationRequirement.REQUIRED,
        )
        CHALLENGES.login.add(bytes_to_base64url(opts.challenge), "login", rp_id)
        return Response(wa.options_to_json(opts), media_type="application/json")

    @app.post("/login/passkey/verify")
    async def passkey_login_verify(request: Request) -> Response:
        ip = LIMITER.guard(request, global_cap=False)
        p, rp_id = await accept_passkey(request, ip, CHALLENGES.login, "login")
        resp = JSONResponse({"ok": True, "redirect": "/"})
        m._issue_session(request, resp, m._load_auth_for(p), p, auth_at=time.time())
        m.log.info("passkey login ok: %s (%s)", p.id, rp_id)
        return resp

    # ---- the same proof again, without signing out (require_fresh) ----

    @app.post("/api/account/fresh/options")
    async def fresh_options(request: Request, s: dict[str, Any] = Depends(require_session)) -> Response:
        wa = _webauthn()
        from webauthn.helpers import base64url_to_bytes, bytes_to_base64url  # noqa: PLC0415
        from webauthn.helpers.structs import (  # noqa: PLC0415
            PublicKeyCredentialDescriptor,
            UserVerificationRequirement,
        )

        rp_id, _origin = passkey_rp(request)
        p = m._session_principal(s)
        creds = [c for c in load_passkeys(p)["credentials"] if c.get("rp_id") == rp_id]
        if not creds:
            raise HTTPException(status_code=404, detail="no passkey registered for this address")
        opts = wa.generate_authentication_options(
            rp_id=rp_id,
            allow_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(c["id"])) for c in creds],
            user_verification=UserVerificationRequirement.REQUIRED,
        )
        CHALLENGES.register.add(bytes_to_base64url(opts.challenge), f"fresh:{p.id}", rp_id)
        return Response(wa.options_to_json(opts), media_type="application/json")

    def renewed(request: Request, p: Any) -> Response:
        resp = JSONResponse({"ok": True, "fresh_for": FRESH_AUTH_S})
        m._issue_session(request, resp, m._load_auth_for(p), p, auth_at=time.time())
        return resp

    @app.post("/api/account/fresh/verify")
    async def fresh_verify(request: Request, s: dict[str, Any] = Depends(require_session)) -> Response:
        ip = LIMITER.guard(request, global_cap=False)
        p = m._session_principal(s)
        await accept_passkey(request, ip, CHALLENGES.register, f"fresh:{p.id}", only=p.id)
        return renewed(request, p)

    async def prove(request: Request, p: Any, body: dict[str, Any]) -> None:
        """That it is ``p`` who asks, now: ``current``, their password, or ``passkey``, the answer to
        /api/account/fresh/options. Raises if it isn't."""
        ip = LIMITER.guard(request, global_cap=False)
        if body.get("passkey") is not None:
            await accept_passkey(request, ip, CHALLENGES.register, f"fresh:{p.id}", only=p.id, cred=body["passkey"])
            return
        if m.passkey_only():
            raise HTTPException(status_code=403, detail="Passwords are switched off here. Use your passkey.")
        key = guard_principal(p.id)
        if not m._password_ok(m._load_auth_for(p), str(body.get("current") or "")):
            LIMITER.fail(ip, global_cap=False)
            PRINCIPAL_LIMITER.fail(key, global_cap=False)
            raise HTTPException(status_code=403, detail="That isn't your password.")
        LIMITER.success(ip)
        PRINCIPAL_LIMITER.success(key)

    app.state.prove = prove

    @app.post("/api/account/fresh/password")
    async def fresh_password(request: Request, s: dict[str, Any] = Depends(require_session)) -> Response:
        if m.passkey_only():
            raise HTTPException(status_code=403, detail="password sign-in is off: passkeys only")
        ip = LIMITER.guard(request, global_cap=False)
        p = m._session_principal(s)
        key = guard_principal(p.id)
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict) or not m._password_ok(m._load_auth_for(p), str(body.get("password") or "")):
            LIMITER.fail(ip, global_cap=False)
            PRINCIPAL_LIMITER.fail(key, global_cap=False)
            raise HTTPException(status_code=403, detail="wrong password")
        LIMITER.success(ip)
        return renewed(request, p)
