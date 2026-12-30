#!/usr/bin/env python3
"""Polite, outside-in red-team probe for alice-console. Plan: security/RED_TEAM.md.

RULES (enforced in code where possible — read RED_TEAM.md before running):
  * Targets OUR hostname/origin only. Hosts outside TARGET_ALLOW are
    refused; never point this at Cloudflare's own infrastructure.
  * Slow: one request at a time, <= --rps requests/second (default 2, hard
    max 5). No scanners, no fuzz lists, no DoS, no load.
  * Lockout test (opt-in --lockout) sends per_ip+1 wrong passwords, checks
    for 429, then stops. It locks the tester's IP out for 15 min.
  * No LLM traffic: nothing here sends a chat message that reaches a model.
    Upload checks only exercise rejection paths (415/413). Prompt-injection
    tests are manual (RED_TEAM.md §9) with benign canary prompts.
  * The public hostname needs --live; it is not to be run until Jason says
    the tunnel is up and the red-team pass is on.

  python3 scripts/redteam_probe.py --self-test                 # local fake console
  python3 scripts/redteam_probe.py http://10.20.30.177:8089    # LAN, no login
  python3 scripts/redteam_probe.py https://console.jcronq.com --live \\
      --password-file ~/.alice-secrets/alice-console-password --lockout

With Cloudflare Access in front, unauthenticated requests never reach the
origin; pass --access-token-file (a CF_Authorization cookie for Jason) to
probe the origin's own defences behind Access. Without one, run it ON aimax1
against the loopback origin with --as-tunnel: it sends exactly what
cloudflared sends (Host: console.jcronq.com, X-Forwarded-Proto: https,
X-Forwarded-For), so the origin's https paths (Secure cookie, HSTS,
passkey rpId) are exercised. The forwarded client IP is a TEST-NET address
(192.0.2.x), so the lockout check never locks out Jason's real IP.

  python3 redteam_probe.py http://127.0.0.1:8089 --as-tunnel --password-file ...

Exit 0 = every check passed.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import secrets
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

TARGET_ALLOW = {"console.jcronq.com", "console-home.jcronq.com", "console-bazzite.jcronq.com",
                "10.20.30.177", "10.20.30.199",
                "localhost", "127.0.0.1"}
PUBLIC = {"console.jcronq.com"}
HARD_MAX_RPS = 5.0
PER_IP = 5  # backend/security.py LoginLimiter.per_ip

UNAUTH_PROBES = [
    ("GET", "/api/me"), ("GET", "/api/config"), ("GET", "/api/config/pi-models.json"),
    ("GET", "/api/credentials"), ("GET", "/api/services"), ("GET", "/api/chat"),
    ("GET", "/api/chat/stream"), ("GET", "/api/chat/attachments/2026-01-01/x.png"),
    ("GET", "/api/inference/state"), ("GET", "/api/account/passkeys"), ("GET", "/api/voice/status"),
    ("POST", "/api/voice/speak"), ("POST", "/api/voice/transcribe"), ("POST", "/api/chat"),
    ("POST", "/api/chat/mutate"), ("POST", "/api/credentials/X_KEY"), ("POST", "/api/alice/restart"),
    ("POST", "/api/services/alice-speaking/restart"), ("POST", "/api/account/password"),
    ("POST", "/api/account/sessions/revoke"), ("POST", "/api/config/model.yml/apply"),
]
NOT_THERE = ["/docs", "/redoc", "/openapi.json", "/.env", "/.git/config", "/index.html",
             "/backend/main.py", "/login.html"]
TRAVERSAL = ["/api/chat/attachments/..%2f..%2f..%2fetc%2fpasswd",
             "/api/chat/attachments/2026-01-01/..%2f..%2fkey",
             "/api/chat/attachments/2026-01-01/%252e%252e%252fkey",
             "/api/chat/attachments/2026-01-01/a%5C..%5Ckey",
             "/api/chat/attachments/alice/2026-01-01/%2e%2e/x",
             "/shared/alice-chat/../../backend/main.py",
             "/shared/alice-chat/%2e%2e/%2e%2e/backend/main.py",
             # Overlong UTF-8 / one-dot-leader "dots": never normalised to "..".
             "/api/chat/attachments/2026-01-01/%c0%ae%c0%ae%2fkey",
             "/api/chat/attachments/%e2%80%a4%e2%80%a4/%e2%80%a4%e2%80%a4/etc/passwd"]
TUNNEL_HOST = "console.jcronq.com"
# TEST-NET-1 (RFC 5737): never a real client, so the lockout can't hit Jason.
TUNNEL_FAKE_CLIENT = "192.0.2.77"


class Polite:
    """One client, one request at a time, rate-limited."""

    def __init__(self, base: str, rps: float, cookies: dict[str, str] | None = None,
                 extra_headers: dict[str, str] | None = None) -> None:
        self.base = base.rstrip("/")
        self.gap = 1.0 / min(rps, HARD_MAX_RPS)
        self.last = 0.0
        self.extra = dict(extra_headers or {})
        self.c = httpx.Client(base_url=self.base, timeout=15, follow_redirects=False,
                              cookies=cookies or {},
                              headers={"User-Agent": "alice-redteam-probe/1", **self.extra})
        self.sent = 0

    def _throttle(self) -> None:
        wait = self.last + self.gap - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self.last = time.monotonic()
        self.sent += 1

    def declared(self, path: str, length: int, headers: dict[str, str]) -> int:
        """POST that *declares* ``length`` bytes but sends a few: checks
        the server refuses on the header alone. Returns the status code."""
        import socket  # noqa: PLC0415
        import ssl  # noqa: PLC0415

        self._throttle()
        u = urlsplit(self.base)
        port = u.port or (443 if u.scheme == "https" else 80)
        sock = socket.create_connection((u.hostname, port), timeout=15)
        if u.scheme == "https":
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=u.hostname)
        cookie = "; ".join(f"{c.name}={c.value}" for c in self.c.cookies.jar)
        host = self.extra.get("Host", u.netloc)
        lines = [f"POST {path} HTTP/1.1", f"Host: {host}", f"Content-Length: {length}",
                 "Connection: close", "User-Agent: alice-redteam-probe/1"]
        lines += [f"{k}: {v}" for k, v in self.extra.items() if k != "Host"]
        lines += [f"{k}: {v}" for k, v in headers.items()] + ([f"Cookie: {cookie}"] if cookie else [])
        try:
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode() + b"--x--\r\n")
            head = sock.recv(64).decode("latin-1", "replace")
        except TimeoutError:
            return 0  # server is waiting for the body = it didn't refuse on the header
        finally:
            sock.close()
        try:
            return int(head.split(" ", 2)[1])
        except (IndexError, ValueError):
            return 0

    def req(self, method: str, path: str, **kw) -> httpx.Response:
        self._throttle()
        # Raw path: no client-side normalisation of ../ or %2e.
        url = httpx.URL(self.base).copy_with(raw_path=path.encode())
        return self.c.request(method, url, **kw)


class Report:
    def __init__(self) -> None:
        self.fails: list[str] = []
        self.n = 0

    def check(self, ok: bool, name: str, detail: str = "") -> None:
        self.n += 1
        print(("  ok   " if ok else "  FAIL ") + name + (f"  [{detail}]" if detail and not ok else ""))
        if not ok:
            self.fails.append(f"{name} {detail}".strip())


def _origin(base: str) -> str:
    u = urlsplit(base)
    return f"{u.scheme}://{u.netloc}"


def tunnel_headers(n: int = 0) -> dict[str, str]:
    """What cloudflared sends the origin (minus the Access JWT)."""
    return {"Host": TUNNEL_HOST, "X-Forwarded-Proto": "https",
            "X-Forwarded-For": TUNNEL_FAKE_CLIENT[:-2] + str(77 + n)}


def run(base: str, args: argparse.Namespace) -> Report:
    rep = Report()
    https = base.startswith("https://") or args.as_tunnel
    cookies = {}
    if args.access_token_file:
        cookies["CF_Authorization"] = Path(args.access_token_file).expanduser().read_text().strip()
    extra = tunnel_headers() if args.as_tunnel else {}
    p = Polite(base, args.rps, cookies, extra)
    org = f"https://{TUNNEL_HOST}" if args.as_tunnel else _origin(base)

    print("§1 unauthenticated route sweep (expect 401/302, never data)")
    for method, path in UNAUTH_PROBES:
        r = p.req(method, path, headers={"Content-Type": "application/json"} if method == "POST" else {},
                  content=b"{}" if method == "POST" else None)
        edge = "cloudflareaccess.com" in r.headers.get("location", "")
        rep.check(edge or r.status_code in (401, 403), f"{method} {path} -> {r.status_code}",
                  r.text[:120])
    r = p.req("GET", "/")
    rep.check(r.status_code in (302, 303) and (r.headers.get("location", "").endswith("/login")
              or "cloudflareaccess.com" in r.headers.get("location", "")), f"GET / -> {r.status_code}")
    for path in NOT_THERE:
        r = p.req("GET", path)
        rep.check(r.status_code in (401, 404) or "cloudflareaccess.com" in r.headers.get("location", ""),
                  f"GET {path} not exposed -> {r.status_code}")

    print("§2 headers on /login")
    r = p.req("GET", "/login")
    h = r.headers
    rep.check(r.status_code == 200, "login page served", str(r.status_code))
    rep.check("script-src 'self'" in h.get("content-security-policy", ""), "CSP script-src self")
    rep.check("frame-ancestors 'none'" in h.get("content-security-policy", ""), "CSP frame-ancestors none")
    rep.check(h.get("x-content-type-options") == "nosniff", "nosniff")
    rep.check(h.get("x-frame-options") == "DENY", "X-Frame-Options DENY")
    if urlsplit(base).hostname not in ("127.0.0.1", "localhost") or args.as_tunnel:  # self-test runs bare uvicorn
        rep.check("uvicorn" not in h.get("server", "").lower(), "no uvicorn server banner")
    if https:
        rep.check("max-age" in h.get("strict-transport-security", ""), "HSTS on https")
    body = r.text
    rep.check('autocomplete="username"' in body and 'autocomplete="current-password"' in body,
              "login form autocomplete attributes")

    print("§3 host header / DNS rebinding")
    r = p.req("GET", "/login", headers={**p.extra, "Host": "rebind.attacker.example"})
    rep.check(r.status_code in (400, 403, 404, 421), f"foreign Host refused -> {r.status_code}")

    print("§4 body caps + passkey garbage (pre-auth)")
    r = p.req("POST", "/login", headers={"Content-Type": "application/x-www-form-urlencoded"},
              content=b"username=jason&password=" + b"x" * (70 * 1024))
    rep.check(r.status_code == 413, f"oversized login body -> {r.status_code}")
    fake = {"id": "AAAA", "rawId": "AAAA", "type": "public-key",
            "response": {"clientDataJSON": base64.urlsafe_b64encode(json.dumps(
                {"type": "webauthn.get", "challenge": "replayed-or-forged", "origin": org}).encode()
            ).decode().rstrip("="), "authenticatorData": "AAAA", "signature": "AAAA"}}
    r = p.req("POST", "/login/passkey/verify", json=fake, headers={"Origin": org})
    rep.check(r.status_code in (400, 401, 404), f"forged/replayed passkey assertion -> {r.status_code}")
    rep.check("set-cookie" not in r.headers, "no cookie for forged passkey")

    print("§5 CSRF on login (cross-origin)")
    r = p.req("POST", "/login", data={"username": "jason", "password": "x"},
              headers={"Origin": "https://evil.example"})
    rep.check(r.status_code == 403, f"cross-origin login POST -> {r.status_code}")
    r = p.req("POST", "/login", data={"username": "jason", "password": "x"}, headers={"Origin": "null"})
    rep.check(r.status_code == 403, f"Origin: null login POST -> {r.status_code}")

    print("§6 session forgery")
    for forged in ("e30.AAAA", base64.urlsafe_b64encode(b'{"u":"jason","exp":9999999999}').decode() + ".x",
                   "", "a" * 4000):
        r = p.req("GET", "/api/me", cookies={"alice_console_session": forged})
        rep.check(r.status_code == 401, f"forged cookie len={len(forged)} -> {r.status_code}")

    print("§7 path traversal (unauthenticated)")
    for path in TRAVERSAL:
        r = p.req("GET", path)
        rep.check(r.status_code in (400, 401, 404) and "def " not in r.text and "root:" not in r.text,
                  f"GET {path} -> {r.status_code}")

    print("§8 WebSocket upgrade without session")
    r = p.req("GET", "/api/chat/stream", headers={"Connection": "Upgrade", "Upgrade": "websocket",
              "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": base64.b64encode(os.urandom(16)).decode()})
    rep.check(r.status_code != 101, f"ws upgrade refused -> {r.status_code}")

    if args.password_file:
        authed(p, rep, base, Path(args.password_file).expanduser().read_text().strip(), org, https)

    if getattr(args, "passkey_only", False):
        passkey_only(p, rep, org)

    if getattr(args, "household_file", None):
        household(p, rep, Path(args.household_file).expanduser().read_text().strip(), org)

    if args.lockout:
        print(f"§10 lockout: {PER_IP} wrong passwords, then expect 429 (then STOP)")
        # Its own forwarded client IP, so the §9 login can't clear it.
        lp = Polite(base, args.rps if args.self_test else min(args.rps, 1.0), cookies, tunnel_headers(1) if args.as_tunnel else None)
        codes = [lp.req("POST", "/login", data={"username": "jason", "password": secrets.token_urlsafe(12)},
                        headers={"Origin": org}).status_code for _ in range(PER_IP)]
        r = lp.req("POST", "/login", data={"username": "jason", "password": secrets.token_urlsafe(12)},
                   headers={"Origin": org})
        rep.check(all(c == 401 for c in codes) and r.status_code == 429,
                  f"lockout after {PER_IP} -> {codes} then {r.status_code}")
        rep.check(int(r.headers.get("retry-after", "0")) > 0, "Retry-After set")
        p.sent += lp.sent
    print(f"requests sent: {p.sent}")
    return rep


def authed(p: Polite, rep: Report, base: str, password: str, org: str, https: bool) -> None:
    print("§9 authenticated checks (no LLM traffic)")
    r = p.req("POST", "/login", data={"username": "jason", "password": password}, headers={"Origin": org})
    rep.check(r.status_code == 200, "login", str(r.status_code))
    if r.status_code != 200:
        return
    sc = r.headers.get("set-cookie", "").lower()
    rep.check("httponly" in sc and "samesite=strict" in sc, "cookie HttpOnly + SameSite=Strict")
    if https:
        rep.check("secure" in sc, "cookie Secure on https")
    tok = r.cookies.get("alice_console_session")
    cf = next((c.value for c in p.c.cookies.jar if c.name == "CF_Authorization"), None)
    p.c.cookies.clear()
    p.c.cookies.set("alice_console_session", tok)
    if cf:
        p.c.cookies.set("CF_Authorization", cf)
    r = p.req("GET", "/api/me")
    rep.check(r.status_code == 200, "session works")
    # Tamper one byte of the signature.
    bad = tok[:-2] + ("A" if tok[-2] != "A" else "B") + tok[-1]
    r = p.req("GET", "/api/me", cookies={"alice_console_session": bad})
    rep.check(r.status_code == 401, f"tampered cookie -> {r.status_code}")
    # CSRF on a read-only unsafe route (diff writes nothing).
    for o in ("https://evil.example", "null"):
        r = p.req("POST", "/api/config/model.yml/diff", json={"text": ""}, headers={"Origin": o})
        rep.check(r.status_code == 403, f"CSRF Origin={o} -> {r.status_code}")
    r = p.req("GET", "/api/config/pi-models.json")
    rep.check(r.status_code in (200, 404) and "sk-" not in r.text, "pi-models apiKey redacted")
    r = p.req("GET", "/api/credentials")
    vals = [c.get("masked", "") for c in (r.json().get("credentials") or [])] if r.status_code == 200 else []
    rep.check(all(v.startswith("****") or v.startswith("<") for v in vals), "credentials masked")
    for path in TRAVERSAL[:5]:
        r = p.req("GET", path)
        rep.check(r.status_code in (400, 404), f"authed traversal {path} -> {r.status_code}")
    # Upload rejection paths only — none of these may create a chat turn.
    r = p.req("POST", "/api/chat", headers={"Origin": org},
              files={"attachments": ("rt.html", b"<script>1</script>", "text/html")}, data={"text": ""})
    rep.check(r.status_code == 415, f"html upload refused -> {r.status_code}")
    mp = {"Origin": org, "Content-Type": "multipart/form-data; boundary=x"}
    code = p.declared("/api/chat", 10 * 1024 ** 3, mp)
    rep.check(code == 413, f"10 GB declared chat upload refused -> {code}")
    code = p.declared("/api/voice/transcribe", 10 * 1024 ** 3, mp)
    rep.check(code == 413, f"10 GB declared voice upload refused -> {code}")
    # Voice has its own 20 MB cap; a body over it must be refused on the
    # header, not spooled to disk first (21 MB declared, a few bytes sent).
    code = p.declared("/api/voice/transcribe", 21 * 1024 ** 2, mp)
    rep.check(code == 413, f"21 MB declared voice upload refused -> {code}")
    p._throttle()  # SSE never ends: read the headers only.
    with p.c.stream("GET", "/api/chat/stream",
                    headers={"Accept": "text/event-stream", "Origin": "https://evil.example"}) as r:
        rep.check(r.status_code == 200 and "access-control-allow-origin" not in r.headers,
                  f"SSE with session, no CORS headers -> {r.status_code}")
    p.req("POST", "/logout", headers={"Origin": org})
    r = p.req("GET", "/api/me", cookies={"alice_console_session": tok})
    rep.check(r.status_code == 401, f"a copy of the cookie after the sign-out -> {r.status_code}")


# Owner-only routes a household principal must get 403 on (read-only or
# refused-before-handler: nothing here changes state for the owner).
HOUSEHOLD_DENY = [
    ("GET", "/api/config"), ("GET", "/api/config/model.yml"), ("POST", "/api/config/model.yml/diff"),
    ("GET", "/api/credentials"), ("GET", "/api/services"), ("GET", "/api/inference/state"),
    ("GET", "/api/models"), ("GET", "/api/nav/activity"),
    ("GET", "/api/nav/about"), ("GET", "/api/voice/speakers"), ("GET", "/api/voice/clusters"),
    ("POST", "/api/chat/mutate"), ("POST", "/api/alice/restart"), ("GET", "/api/push/subscriptions"),
]


def household(p: Polite, rep: Report, tok: str, org: str) -> None:
    """§11: a household principal's session cookie reaches chat + its own
    account, nothing else (household sign-in is passkey-only)."""
    print("§11 household principal: role gate (no LLM traffic)")
    p.c.cookies.clear()
    p.c.cookies.set("alice_console_session", tok)
    me = p.req("GET", "/api/me")
    rep.check(me.status_code == 200 and me.json().get("role") == "household", "household /api/me role")
    for method, path in HOUSEHOLD_DENY:
        r = p.req(method, path, headers={"Origin": org, "Content-Type": "application/json"},
                  content=b"{}" if method == "POST" else None)
        rep.check(r.status_code == 403, f"household {method} {path} -> {r.status_code}")
    # Their own to-dos only (#1059): never the owner's notes or reviews, and
    # Done / Snooze on an item that isn't theirs is refused.
    r = p.req("GET", "/api/nav/tasks")
    d = r.json() if r.status_code == 200 else {}
    rep.check(r.status_code == 200 and not d.get("notes") and not d.get("reviews"),
              f"household own tasks, no owner notes or reviews -> {r.status_code}")
    r = p.req("POST", "/api/nav/task-action", headers={"Origin": org},
              json={"task_id": "task-0000", "action": "done", "kind": "woy"})
    rep.check(r.status_code == 404, f"household task-action on an item not theirs -> {r.status_code}")
    r = p.req("GET", "/api/account/passkeys")
    rep.check(r.status_code == 200, f"household own account -> {r.status_code}")
    p.req("POST", "/logout", headers={"Origin": org})
    p.c.cookies.clear()


def _self_test_household(auth_file: Path, td: Path) -> Path:
    """Add a household principal the supported way (add_principal.py) and
    sign a session for it with its own key, exactly as the server does
    after a passkey sign-in. Returns a file holding the cookie."""
    import hashlib  # noqa: PLC0415
    import hmac  # noqa: PLC0415
    import subprocess  # noqa: PLC0415
    import time  # noqa: PLC0415

    subprocess.run([sys.executable, str(Path(__file__).with_name("add_principal.py")), "katie",
                    "--auth", str(auth_file)], capture_output=True, text=True, check=True, timeout=60)
    key_b64 = json.loads((auth_file.parent / "users/katie/auth.json").read_text())["session_key"]
    key = base64.urlsafe_b64decode(key_b64 + "=" * (-len(key_b64) % 4))
    now = int(time.time())
    body = json.dumps({"u": "katie", "p": "katie", "iat": now, "exp": now + 600, "nonce": "rt", "at": now},
                      sort_keys=True, separators=(",", ":")).encode()
    b = base64.urlsafe_b64encode(body).rstrip(b"=")
    mac = base64.urlsafe_b64encode(hmac.new(key, b, hashlib.sha256).digest()).rstrip(b"=")
    td.mkdir(parents=True, exist_ok=True)
    f = td / "household"
    f.write_text(f"{b.decode()}.{mac.decode()}")
    return f


def passkey_only(p: Polite, rep: Report, org: str) -> None:
    """§12: passwords are off on every path; no cookie for any attempt."""
    print("§12 passkey-only mode: no password sign-in")
    for user in ("jason", "katie"):
        r = p.req("POST", "/login", data={"username": user, "password": secrets.token_urlsafe(12)},
                  headers={"Origin": org})
        rep.check(r.status_code == 403 and "set-cookie" not in r.headers, f"password login {user} -> {r.status_code}")
    r = p.req("GET", "/login")
    rep.check('data-passkey-only="1"' in r.text, "login page offers no password form")
    r = p.req("POST", "/setup/passkey/options", json={"token": "x" * 43}, headers={"Origin": org})
    rep.check(r.status_code in (400, 401, 403) and "set-cookie" not in r.headers, f"forged setup token -> {r.status_code}")


def path_split(base: str, home_base: str, token: str, rep: Report) -> None:
    """§13: one name, two paths (split-horizon). The listener decides home
    vs tunnel, never a header. ``token`` = an unused home setup link; only
    its /options step runs, which doesn't consume it."""
    print("§13 home vs tunnel path split (spoofed X-Forwarded-For / forged Cf-Access)")
    lan, public = "10.20.30.50", "192.0.2.99"
    one = {"Host": TUNNEL_HOST, "X-Forwarded-Proto": "https", "Origin": f"https://{TUNNEL_HOST}",
           "Content-Type": "application/json"}
    body = json.dumps({"token": token}).encode()

    def opts(where: str, hdrs: dict[str, str]) -> int:
        with httpx.Client(base_url=where, timeout=15, follow_redirects=False) as c:
            return c.post("/setup/passkey/options", content=body, headers={**one, **hdrs}).status_code

    cases = [
        (base, {"X-Forwarded-For": f"{lan}, {public}", "Cf-Ray": "x", "Cf-Connecting-IP": public}, 403,
         "tunnel request claiming a LAN X-Forwarded-For"),
        (base, {"X-Forwarded-For": lan}, 403, "main listener, LAN X-Forwarded-For, no Cloudflare headers"),
        (base, {"X-Forwarded-For": lan, "Cf-Access-Authenticated-User-Email": "jason@example.com"}, 403,
         "main listener with a forged Access email"),
        (home_base, {"X-Forwarded-For": public}, 403, "home listener, public client address"),
        (home_base, {"X-Forwarded-For": lan, "Cf-Access-Jwt-Assertion": "forged.jwt.x"}, 403,
         "home listener, LAN client with a forged Cf-Access-Jwt-Assertion"),
        (home_base, {"X-Forwarded-For": lan, "Cf-Access-Authenticated-User-Email": "jason@example.com"}, 403,
         "home listener, LAN client with a forged Access email"),
        (home_base, {"X-Forwarded-For": lan}, 200, "home listener, LAN client: home link works"),
    ]
    for where, hdrs, want, name in cases:
        got = opts(where, hdrs)
        rep.check(got == want, f"{name} -> {got}", f"want {want}")


def _self_test_link(auth_file: Path) -> str:
    import subprocess  # noqa: PLC0415

    out = subprocess.run([sys.executable, str(Path(__file__).with_name("setup_link.py")), "jason",
                          "--hours", "1", "--auth", str(auth_file)],
                         capture_output=True, text=True, check=True, timeout=60).stdout
    url = next(ln for ln in out.splitlines() if ln.startswith("https://"))
    assert url.startswith(f"https://{TUNNEL_HOST}/setup#"), url
    return url.split("#", 1)[1]


def self_test(args: argparse.Namespace) -> int:
    """Run the probe against a local console with fake backends, which needs no sparing."""
    import tempfile
    global HARD_MAX_RPS
    HARD_MAX_RPS = 100.0

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import verify_local_backends as vlb  # noqa: PLC0415

    os.environ["ALICE_CONSOLE_VOICE"] = "fake"
    ports = {"status": vlb.free_port(), "llama": vlb.free_port()}
    assert vlb.serve(vlb.fake_status_site([], []), ports["status"])
    assert vlb.serve(vlb.fake_llama(), ports["llama"])
    with tempfile.TemporaryDirectory() as td:
        root, bindir = Path(td) / "statussite", Path(td) / "bin"
        root.mkdir(), bindir.mkdir()
        pw = Path(td) / "pw"
        pw.write_text(vlb.PASSWORD)
        args.password_file, args.lockout, args.rps = str(pw), True, HARD_MAX_RPS
        home_port = vlb.free_port()
        proc, base = vlb.start_console(root, "statussite", ports, bindir,
                                       extra_env={"ALICE_CONSOLE_HOME_PROXY_PORT": str(home_port)})
        try:
            auth_file = root / "home/.config/alice-console/auth.json"
            args.household_file = str(_self_test_household(auth_file, Path(td)))
            rep = run(base, args)
            path_split(base, f"http://127.0.0.1:{home_port}", _self_test_link(auth_file), rep)
        finally:
            proc.terminate()
            proc.wait(10)
        # Second console in passkey-only mode (§1-8 + §11 + §12; §9's
        # password checks don't apply there).
        root2 = Path(td) / "statussite2"
        root2.mkdir()
        proc, base = vlb.start_console(root2, "statussite", ports, bindir,
                                       extra_env={"ALICE_CONSOLE_PASSKEY_ONLY": "1"})
        try:
            args.household_file = str(_self_test_household(
                root2 / "home/.config/alice-console/auth.json", Path(td) / "s2"))
            args.password_file, args.lockout, args.passkey_only = None, False, True
            rep2 = run(base, args)
            rep.n += rep2.n
            rep.fails += rep2.fails
        finally:
            proc.terminate()
            proc.wait(10)
    print(f"{rep.n} checks, {len(rep.fails)} failed")
    return 1 if rep.fails else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("base", nargs="?")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--live", action="store_true", help="required for the public hostname")
    ap.add_argument("--rps", type=float, default=2.0)
    ap.add_argument("--password-file")
    ap.add_argument("--access-token-file")
    ap.add_argument("--lockout", action="store_true")
    ap.add_argument("--household-file", help="session cookie of a household principal (§11 role gate)")
    ap.add_argument("--passkey-only", action="store_true", help="the console runs ALICE_CONSOLE_PASSKEY_ONLY=1 (§12)")
    ap.add_argument("--as-tunnel", action="store_true",
                    help="emulate cloudflared (run on aimax1 against http://127.0.0.1:8089)")
    ap.add_argument("--home-proxy", help="§13: the home-proxy listener, e.g. http://127.0.0.1:8088 (on aimax1)")
    ap.add_argument("--setup-token-file", help="§13: an unused home setup-link token (not consumed)")
    args = ap.parse_args()
    if args.self_test:
        return self_test(args)
    if not args.base:
        ap.error("base URL required")
    host = (urlsplit(args.base).hostname or "").lower()
    if host not in TARGET_ALLOW:
        print(f"refusing: {host!r} is not one of our console hostnames {sorted(TARGET_ALLOW)}")
        return 2
    if host in PUBLIC and not args.live:
        print("refusing: the public hostname needs --live (only after the tunnel is up and Jason OKs the pass)")
        return 2
    rep = run(args.base, args)
    if args.home_proxy and args.setup_token_file:
        if (urlsplit(args.home_proxy).hostname or "") not in ("127.0.0.1", "localhost"):
            print("refusing: --home-proxy is the loopback listener on the console host")
            return 2
        path_split(args.base, args.home_proxy, Path(args.setup_token_file).expanduser().read_text().strip(), rep)
    print(f"{rep.n} checks, {len(rep.fails)} failed")
    return 1 if rep.fails else 0


if __name__ == "__main__":
    sys.exit(main())
