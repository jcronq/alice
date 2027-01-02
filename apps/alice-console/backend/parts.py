"""The console as an owner's app: which parts it shows, and where it may be opened.

``ALICE_CONSOLE_PARTS`` is a comma-separated list. Unset (the author's hosts): everything, and this
module changes nothing. Set (every install made by ``install.sh``, see the ``app`` service in
``sandbox/docker-compose.yml``):

* a part that isn't listed has no menu entry, and its routes answer 404 before anything else looks
  at the request;
* clients with a public internet address are turned away, whatever they send, so a router that
  forwards the port doesn't put the app on the internet;
* the pages carry no names or addresses of the author, and follow the device's light or dark setting.

``ALICE_CONSOLE_ADDRESS`` is the app's secure address, if it has one
(``https://pc.example.ts.net``): passkeys and links use it.
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import re
import secrets
import time
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

log = logging.getLogger("alice-console.parts")

#: Everything that can be switched off, with the addresses that belong to it.
ROUTES: dict[str, tuple[str, ...]] = {
    "chat": ("/api/chat",),
    "tasks": ("/api/nav/tasks", "/api/nav/task-action", "/api/review", "/review/"),
    "activity": ("/api/nav/activity",),
    "pages": ("/api/pages", "/api/nav/pages", "/api/nav/page/", "/api/nav/asset/"),
    "about": ("/api/nav/about-me",),
    "config": ("/api/config", "/api/model-options", "/api/links"),
    "services": ("/api/services",),
    "credentials": ("/api/credentials", "/api/alice/restart"),
    "models": ("/api/models",),
    "inference": ("/api/inference",),
    "model-notes": ("/api/nav/model-notes",),
    "secrets": ("/api/secrets",),
    "voice": ("/api/voice", "/api/read"),
    "calls": ("/api/calls",),
    "swipe": ("/swipe/",),
    "move": ("/move/",),
}


def _listed() -> frozenset[str] | None:
    raw = os.environ.get("ALICE_CONSOLE_PARTS")
    if raw is None or not raw.strip():
        return None
    want = {p.strip() for p in raw.split(",") if p.strip()}
    for p in sorted(want - set(ROUTES)):
        log.warning("ALICE_CONSOLE_PARTS: there is no part %r", p)
    return frozenset(want & set(ROUTES))


PARTS = _listed()


def home() -> bool:
    """An owner's app (parts are listed), not one of the author's consoles."""
    return PARTS is not None


def has(part: str) -> bool:
    return PARTS is None or part in PARTS


def cookie_name(name: str, auth_file: Path) -> str:
    """The session cookie's name. Browsers keep cookies by host and not by port, so two owners' apps
    on one computer would sign each other out: each has a name of its own, from a file beside
    ``auth.json``. One that had an owner before there was such a file keeps the plain name, and so
    everybody stays signed in."""
    if PARTS is None:
        return name
    path = auth_file.with_name("cookie-id")
    try:
        if not path.exists() and not auth_file.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(secrets.token_hex(4) + "\n")
        own = path.read_text().strip()
    except (OSError, UnicodeDecodeError):
        return name
    return f"{name}_{own}" if re.fullmatch(r"[0-9a-f]{8}", own) else name


def address() -> str:
    """``https://host[:port]`` or empty."""
    raw = os.environ.get("ALICE_CONSOLE_ADDRESS", "").strip().rstrip("/")
    u = urlsplit(raw)
    return f"https://{u.netloc.lower()}" if u.scheme == "https" and u.hostname else ""


def address_host() -> str:
    return (urlsplit(address()).hostname or "") if address() else ""


#: What an owner can make sense of under Services. The rest looks after itself.
SERVICES = ("alice-speaking", "alice-thinker", "alice-memory-worker", "signal-daemon")


def _under(path: str, prefix: str) -> bool:
    return path.startswith(prefix) if prefix.endswith("/") else path == prefix or path.startswith(prefix + "/")


def off(path: str) -> bool:
    if PARTS is None:
        return False
    return any(_under(path, pre) for part, pres in ROUTES.items() if part not in PARTS for pre in pres)


def from_internet(ip: str) -> bool:
    """A public address. Home networks, VPNs (100.64/10) and this computer aren't."""
    try:
        a = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return True          # no address at all: not from here
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped:
        a = a.ipv4_mapped
    return a.is_global


def _by_front(request: Request) -> bool:
    """Came through the https front on this computer (serve.py's second port). Who may use that is
    the front's business: with Tailscale, the owner's devices."""
    port = os.environ.get("ALICE_CONSOLE_HOME_PROXY_PORT", "8088")
    return str((request.scope.get("server") or (None, None))[1]) == port


def gate(request: Request) -> Response | None:
    """Asked before the sign-in, for every request."""
    if PARTS is None:
        return None
    if not _by_front(request) and from_internet(request.client.host if request.client else ""):
        return JSONResponse({"detail": "This app only answers on its home network."}, status_code=403)
    if off(request.url.path):
        return JSONResponse({"detail": "not found"}, status_code=404)
    return None


# ─── pages ───────────────────────────────────────────────────────────

_NEUTRAL = (
    (' value="jason"', ""),
    ("<title>alice-console · login</title>", "<title>Alice · sign in</title>"),
    ("<title>alice-console</title>", "<title>Alice</title>"),
    ('<span class="brand-name">alice-console</span>', '<span class="brand-name">Alice</span>'),
    ("runtime configuration · production", "Sign in to your Alice"),
    ('<label for="username">User</label>', '<label for="username">Your name</label>'),
    ("One passkey on console.jcronq.com works at home and away.", "Works on this address only; the password works everywhere."),
)


def page(html: str) -> str:
    """A page of ours as the owner's app shows it. Called before the ?v= versions go in."""
    if PARTS is None:
        return html
    for old, new in _NEUTRAL:
        html = html.replace(old, new)
    if "voice" not in PARTS:
        html = html.replace(' voice-url="/api/voice"', "")
    hidden = " ".join(sorted(set(ROUTES) - PARTS))
    html = html.replace("<html ", f'<html data-home="1" data-off="{hidden}" ', 1)
    return html.replace("</head>", '<link rel="stylesheet" href="/home.css">\n<script src="/home.js"></script>\n<script src="/voice_extra.js"></script>\n</head>', 1)


def sign_in_missing() -> bool:
    """Alice waits for a sign-in for the AI model (alice_speaking/infra/sign_in.py)."""
    where = os.environ.get("ALICE_CONSOLE_WORKER_STATE_DIR") or "~/.local/state/alice/worker"
    return (Path(where).expanduser() / "waiting-for-sign-in").exists()


def signal_missing() -> str:
    """She runs without Signal though a number is set: "not-linked", "no-answer", or "" (alice_speaking/infra/signal_link.py)."""
    where = os.environ.get("ALICE_CONSOLE_WORKER_STATE_DIR") or "~/.local/state/alice/worker"
    try:
        why = (Path(where).expanduser() / "signal-not-connected").read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return why if why in ("not-linked", "no-answer") else ""


# ─── is there a newer release ────────────────────────────────────────

LOOK_EVERY_S = 24 * 3600
_TAG = re.compile(r"refs/tags/v(\d+)\.(\d+)\.(\d+)$")


def _number(text: str) -> tuple[int, ...]:
    m = re.match(r"v?(\d+)\.(\d+)\.(\d+)", text.strip())
    return tuple(int(x) for x in m.groups()) if m else (0, 0, 0)


class Releases:
    """Asks the git address this copy came from, once a day, which releases there are: the same
    question alice-update asks. Nothing about the owner goes along."""

    def __init__(self, root: Path) -> None:
        self.root, self.newest, self.next_look = root, "", 0.0
        self._lock = asyncio.Lock()

    def have(self) -> str:
        try:
            return (self.root / "VERSION").read_text().strip()
        except OSError:
            return ""

    def source(self) -> str:
        try:
            text = (self.root / ".git" / "config").read_text()
        except OSError:
            return ""
        m = re.search(r'\[remote "origin"\][^\[]*?\burl\s*=\s*(\S+)', text)
        url = m.group(1) if m else ""
        if m := re.match(r"git@github\.com:(.+)", url):          # no ssh key in here
            url = "https://github.com/" + m.group(1)
        return url if url.startswith("https://") else ""

    async def look(self) -> None:
        async with self._lock:
            if time.monotonic() < self.next_look and self.next_look:
                return
            self.next_look = time.monotonic() + 3600             # after a failure: in an hour
            url = self.source()
            if not url or os.environ.get("ALICE_UPDATE_NOTICE", "").strip().lower() in ("off", "0", "false"):
                return
            try:
                p = await asyncio.create_subprocess_exec(
                    "git", "ls-remote", "--tags", "--refs", "--", url,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, stdin=asyncio.subprocess.DEVNULL,
                    env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GIT_TERMINAL_PROMPT": "0", "HOME": "/nonexistent"})
                try:
                    out, _ = await asyncio.wait_for(p.communicate(), 20)
                except asyncio.TimeoutError:
                    p.kill()
                    return
            except OSError:
                return
            found = [tuple(int(x) for x in m.groups()) for line in out.decode("utf-8", "replace").splitlines()
                     if (m := _TAG.search(line))]
            if found:
                self.newest = ".".join(map(str, max(found)))
                self.next_look = time.monotonic() + LOOK_EVERY_S

    async def view(self) -> dict[str, Any]:
        await self.look()
        have = self.have()
        return {"version": have, "newest": self.newest,
                "update": bool(self.newest and have and _number(self.newest) > _number(have))}


def register(app: Any, m: ModuleType, frontend_dir: Path) -> None:
    from fastapi import Depends
    from fastapi.responses import FileResponse

    for name, ctype in (("home.js", "application/javascript"), ("home.css", "text/css")):
        def _asset(name: str = name, ctype: str = ctype) -> Response:
            return FileResponse(frontend_dir / name, media_type=ctype)

        app.add_api_route(f"/{name}", _asset, methods=["GET"], include_in_schema=False)

    releases = Releases(m.REPO_ROOT)

    @app.get("/api/app")
    async def app_facts(_s: dict[str, Any] = Depends(m.require_session)) -> dict[str, Any]:
        """For the owner's app: its version, a newer one, and its secure address."""
        return {"home": home(), "parts": sorted(PARTS) if PARTS is not None else None,
                "address": address(), **({"sign_in_missing": sign_in_missing(), "signal_missing": signal_missing(), **await releases.view()} if home() else {})}

