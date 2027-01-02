"""
alice-console — runtime config + chat for Alice.

Single-file FastAPI app, intentionally monolithic (house style — see
status_site/server.py and manga-ui). ~900 LOC budget, split into
section headers below:

  1. Config         — file paths, constants, env
  2. Auth           — scrypt + session cookies
  3. Chat proxy     — forwards to status-site :8095
  4. Config editor  — model.yml / pi-models.json / principals.yaml
  5. Services       — docker exec s6-svstat / s6-svc on alice
  6. Models         — pi-models.json + litellm /v1/models
  7. Credentials    — masked env writes on ~/.config/alice/alice.env
  8. App bootstrap  — mount frontend, register routes

Design notes:
  - All mutating endpoints require an authenticated session.
  - Chat is proxied — alice-console does not persist its own chat log;
    the backing .chat.jsonl lives under status-site and is the source
    of truth. Session is session-local in the sense that the UI only
    renders status-site rows keyed by a per-browser `console_sid`
    prefix, so a page reload or "Clear" wipes what *this* UI shows
    without touching the underlying log.
  - Service bounces: speaking changes → alice-speaking, thinking →
    alice-thinker, principals → alice-speaking (closest to signal
    intake). Credentials require full container restart (env_file
    only rereads on docker restart).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import copy
import difflib
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import time
from urllib.parse import urlsplit
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import yaml
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from fastapi import (
    Cookie,
    Depends,
    FastAPI,
    Form,
    HTTPException,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from starlette.requests import HTTPConnection

from . import ended as _ended
from . import security as _security
from . import principals as _principals
from . import control_link as _control
from . import first_run as _first_run
from . import parts as _parts
from .still_here import StillHere, while_here

# ─────────────────────────────────────────────────────────────────────
# 1. Config
# ─────────────────────────────────────────────────────────────────────

APP_NAME = "alice-console"
APP_VERSION = "0.1.0"

HOME = Path(os.environ.get("HOME", "/home/cronqj"))
REPO_ROOT = Path(os.environ.get("ALICE_REPO", HOME / "dev/alice/runtime"))
ALICE_MIND = Path(os.environ.get("ALICE_MIND", HOME / "dev/alice/mind"))
CONFIG_DIR = ALICE_MIND / "config"

MODEL_YML = CONFIG_DIR / "model.yml"
PI_MODELS_JSON = CONFIG_DIR / "pi-models.json"
PRINCIPALS_YAML = CONFIG_DIR / "principals.yaml"

ENV_FILE = Path(
    os.environ.get("ALICE_CONSOLE_ENV_FILE", HOME / ".config/alice/alice.env")
)

AUTH_FILE = Path(
    os.environ.get(
        "ALICE_CONSOLE_AUTH", HOME / ".config/alice-console/auth.json"
    )
)

# status-site shim — alice-console is on the same host and reaches it over
# the host loopback. Shared key authenticates all writes + SSE.
STATUS_SITE_URL = os.environ.get(
    "ALICE_CONSOLE_STATUS_SITE_URL", "http://127.0.0.1:8095"
)
STATUS_KEY_FILE = ALICE_MIND / "inner/status-server/key"

# LiteLLM proxy (sidecar container on aimax1)
LITELLM_URL = os.environ.get(
    "ALICE_CONSOLE_LITELLM_URL", "http://127.0.0.1:4000"
)
LITELLM_MASTER_KEY = os.environ.get(
    "ALICE_CONSOLE_LITELLM_MASTER_KEY", "sk-alice-local"
)

# ─── per-host config ───
# Every host runs this same file. Host differences come only from the
# environment (systemd ``EnvironmentFile=`` — see PROJECT_PROFILE.md
# "Per-host config"); defaults below are aimax1 production.

# Alice's container and the runtime that owns it. aimax1 runs rootful
# docker behind passwordless ``sudo -n``; Bazzite runs rootless podman
# (no sudo). sudo follows the runtime — there's no separate knob.
ALICE_CONTAINER = os.environ.get("ALICE_CONSOLE_CONTAINER", "alice")
CONTAINER_RUNTIME = os.environ.get("ALICE_CONSOLE_CONTAINER_RUNTIME", "docker").strip()


def _container_cmd(runtime: str) -> list[str]:
    return ["sudo", "-n", runtime] if runtime == "docker" else [runtime]


CONTAINER_CMD = _container_cmd(CONTAINER_RUNTIME)

# Instance label shown in the header + /api/me ("production", "experimental").
ALICE_CONSOLE_INSTANCE = os.environ.get("ALICE_CONSOLE_INSTANCE", "production")

# Chat backend:
#   "statussite"  (default) → proxy to status-site; it owns .chat.jsonl.
#   "podman-exec" → run alice-client inside ALICE_CONTAINER (Bazzite has
#                   no status-site) and keep a local JSONL log.
CHAT_MODE = os.environ.get("ALICE_CONSOLE_CHAT_MODE", "statussite").strip().lower()
CHAT_PODMAN_SOCKET = "/state/alice.sock"
CHAT_PODMAN_CLIENT = "/home/alice/alice/bin/alice-client"
CHAT_PODMAN_USER = "alice"
CHAT_PODMAN_LOG = HOME / ".config/alice-console/chat-podman.jsonl"
# Thinking + tool-call trace block (podman-exec mode). OFF unless this
# console's owner turns it on: the console then asks the daemon for a
# redacted trace of each turn (``ALICE_CLI_TRACE=1`` → ``trace`` events),
# relays it as ``chat.trace`` and keeps one row per turn in a sidecar
# next to the chat log (never in the log itself: rewind/edit maps the
# log onto the model's context). jcronq/alice#976 kept thinking and
# tool inputs inside the console; this knob is the owner's opt-out of
# that rule for HIS consoles only — leave it unset anywhere else.
CHAT_TRACE = os.environ.get("ALICE_CONSOLE_CHAT_TRACE", "").strip().lower() in (
    "1", "true", "yes", "on",
)
CHAT_TRACE_LOG = CHAT_PODMAN_LOG.with_name("chat-podman.trace.jsonl")
# Console-side caps (the daemon already redacts + truncates; these only
# bound what one misbehaving daemon could make us store / relay).
CHAT_TRACE_MAX_STEPS = 200
CHAT_TRACE_FIELD_CAPS = {"text": 24_000, "input": 2_400, "result": 2_000, "name": 80}
CHAT_TRACE_KEEP = 300  # turns kept in the sidecar
# statussite mode: chat turns are status-chat surface turns, so there is
# no CLI socket to carry the trace. The speaking daemon (with
# ``speaking.status_chat_trace`` on) appends the same redacted steps to
# ``.chat-trace.jsonl`` next to status-site's chat log; this console tails
# that file directly — status-site never reads or serves it, so the trace
# only ever reaches this (owner's) console. Format:
# src/status_site/chat_trace.py.
CHAT_STATUS_DIR = Path(
    os.environ.get("ALICE_CONSOLE_STATUS_DIR") or ALICE_MIND / "inner/status"
)
CHAT_STATUS_TRACE_LOG = CHAT_STATUS_DIR / ".chat-trace.jsonl"
# The speaking daemon touches this from its event loop every 5 s (the
# container healthcheck reads it too); /state/worker in the container.
WORKER_STATE_DIR = Path(
    os.environ.get("ALICE_CONSOLE_WORKER_STATE_DIR") or HOME / ".local/state/alice/worker"
)
SPEAKING_ALIVE = WORKER_STATE_DIR / "speaking-alive"
SPEAKING_ALIVE_STALE_S = 45.0
LINK_EVERY_S = 10.0       # one ~60-byte console.link frame per open chat stream
ACTIVITY_POLL_S = 1.0     # live status line: how often a stream looks for a change
LINK_UPSTREAM_STALE_S = 60.0   # status-site pings every 15 s
CHAT_STATUS_TRACE_POLL_S = 0.3
CHAT_STATUS_TRACE_STALE_S = 3600  # unfinished turn older than this → interrupted
# No turn timeout: a chat turn runs until the daemon finishes it (local
# models routinely think for many minutes). Liveness comes from the
# alice-client process itself — it exits when the daemon's socket
# closes, which the turn task reports as "connection to Alice lost".
# The daemon keeps its own wedge guard (speaking.turn_max_seconds).

# Chat attachments — paste / file-picker uploads from the composer are
# staged on disk here, then handed to the backing chat path (status-site
# ``files`` array or alice-client prompt reference). Pruned by the OS'
# tmpfs reaper; a stray leftover is harmless.
CHAT_ATTACH_DIR = Path(
    os.environ.get(
        "ALICE_CONSOLE_CHAT_ATTACH_DIR", "/tmp/alice-console-attachments"
    )
)
# podman-exec only: where CHAT_ATTACH_DIR is bind-mounted inside the
# container, so alice-client is handed a path it can actually read.
# Empty = same path on both sides.
CHAT_ATTACH_CONTAINER_DIR = os.environ.get("ALICE_CONSOLE_CHAT_ATTACH_CONTAINER_DIR", "").strip()
CHAT_MAX_FILES = int(os.environ.get("ALICE_CONSOLE_CHAT_MAX_FILES", "5"))
# 500 MB per file: a few minutes of iPhone 4K/HEVC. Uploads stream to
# disk end to end (browser → here → status-site), never held in memory.
CHAT_MAX_FILE_BYTES = int(
    os.environ.get("ALICE_CONSOLE_CHAT_MAX_FILE_BYTES", str(500 * 1024 * 1024))
)
# MIME allowlist — must cover everything <alice-chat>'s ``accept`` offers
# (web_components/alice_chat/src/chat-helpers.js ACCEPT). Checked against
# the browser's declared type OR the type guessed from the filename (iOS
# and some desktops send ``application/octet-stream`` for archives).
# Override with ``ALICE_CONSOLE_CHAT_MIME_ALLOW`` (comma-separated).
_DEFAULT_CHAT_MIME_ALLOW = (
    "image/png,image/jpeg,image/gif,image/webp,image/bmp,image/svg+xml,"
    "image/heic,image/heif,"
    "application/pdf,text/plain,text/markdown,application/json,"
    "application/zip,application/x-zip-compressed,application/x-tar,"
    "application/gzip,application/x-gzip,application/x-compressed-tar,"
    "video/mp4,video/quicktime,video/webm,video/x-m4v,"
    "audio/wav,audio/x-wav,audio/wave,audio/vnd.wave,audio/mpeg,audio/mp3,audio/mp4,"
    "audio/x-m4a,audio/m4a,audio/aac,audio/x-aac,audio/ogg,audio/opus,audio/flac,"
    "audio/x-flac,audio/webm"
)
for _ext, _mime in (
    (".wav", "audio/wav"), (".m4a", "audio/mp4"), (".mp3", "audio/mpeg"),
    (".ogg", "audio/ogg"), (".oga", "audio/ogg"), (".opus", "audio/ogg"),
    (".aac", "audio/aac"), (".flac", "audio/flac"),
    (".mov", "video/quicktime"), (".m4v", "video/x-m4v"), (".webm", "video/webm"),
    (".heic", "image/heic"), (".heif", "image/heif"),
):
    mimetypes.add_type(_mime, _ext)
CHAT_MIME_ALLOW = set(
    m.strip()
    for m in os.environ.get(
        "ALICE_CONSOLE_CHAT_MIME_ALLOW", _DEFAULT_CHAT_MIME_ALLOW
    ).split(",")
    if m.strip()
)

# S6 services exposed on the Services tab. Order matters — this is the
# render order. The list is the intersection of what sandbox/s6/ ships
# and what actually lives at /run/service/ in the production container.
# (Services staged in sandbox/s6/ but not yet enabled are listed too
# with state=missing so Jason knows they exist.)
SERVICE_NAMES = [
    "alice-speaking",
    "alice-thinker",
    "alice-thinker-watchdog",
    "alice-memory-worker",
    "alice-reload-watcher",
    "alice-viewer",
    "alice-face-caption",
    "alice-gh-watcher",
    "alice-gh-reconciler",
    "alice-gh-state-mirror",
    "alice-sm-dispatcher",
    "alice-autopush",
    "alice-index-rebuild",
    "alice-repo-autopull",
    "alice-embedder",
    "signal-daemon",
]

if _parts.home():
    SERVICE_NAMES = [n for n in SERVICE_NAMES if n in _parts.SERVICES]

# Credential keys surfaced on the Credentials tab. Masked values only;
# writes always go through the Change dialog with confirmation.
KNOWN_CREDENTIALS = [
    "LITELLM_MASTER_KEY",
    "ANTHROPIC_API_KEY",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "ALICE_BRAIN_API_KEY",
]

SESSION_COOKIE = _parts.cookie_name("alice_console_session", AUTH_FILE)
SESSION_TTL_SECONDS = 30 * 24 * 3600  # 30 days

# ─── inference monitor ───
# llama.cpp servers shown on the Inference tab, in render order.
# ``ALICE_CONSOLE_LLAMA_SERVERS`` (JSON array of {name, port, service,
# host?}) overrides the aimax1 default. ``host`` (default 127.0.0.1) is
# where the llama-server runs; its alice-hostinfo is assumed at
# http://<host>:9621 (GPU pills, prompt estimate, cache panel, spend log).
_DEFAULT_LLAMA_SERVERS: list[dict[str, Any]] = [
    {"name": "swift-qwen4-35b-a3b", "port": 8033, "service": "llama-server.service"},
]


def _load_llama_servers(raw: str | None = None) -> list[dict[str, Any]]:
    if raw is None:
        raw = os.environ.get("ALICE_CONSOLE_LLAMA_SERVERS", "")
    raw = raw.strip()
    if not raw:
        return [dict(s) for s in _DEFAULT_LLAMA_SERVERS]
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, list) or not parsed:
            raise ValueError("expected a non-empty JSON array")
        out: list[dict[str, Any]] = []
        for i, entry in enumerate(parsed):
            if not isinstance(entry, dict):
                raise ValueError(f"entry {i} is not an object")
            name, port, service = entry.get("name"), entry.get("port"), entry.get("service")
            if not isinstance(name, str) or not name:
                raise ValueError(f"entry {i}: bad name")
            if not isinstance(port, int) or not (0 < port < 65536):
                raise ValueError(f"entry {i}: bad port")
            if not isinstance(service, str) or not service:
                raise ValueError(f"entry {i}: bad service")
            row: dict[str, Any] = {"name": name, "port": port, "service": service}
            host = entry.get("host")
            if host is not None:
                if not isinstance(host, str) or not host:
                    raise ValueError(f"entry {i}: bad host")
                row["host"] = host
            out.append(row)
        return out
    except Exception as e:
        logging.getLogger("alice-console").warning(
            "ALICE_CONSOLE_LLAMA_SERVERS invalid (%r) — using defaults", e
        )
        return [dict(s) for s in _DEFAULT_LLAMA_SERVERS]


LLAMA_SERVERS = _load_llama_servers()
INFERENCE_POLL_INTERVAL_S = 2.0
INFERENCE_SLOT_TIMEOUT_S = 1.5
# Hard per-sample ceiling — 60 min × 30 samples/min × (4 slots + GPU) ≈ 9000.
INFERENCE_HISTORY_MAX_ROWS = 15000
INFERENCE_PROPS_CACHE_TTL_S = 30.0

# alice-hostinfo — systemd --user on each llama host, exposes
# /api/v1/gpu + /api/v1/host. GPU pills read it per llama-server host, so
# a console on Bazzite shows aimax's Radeon, not Bazzite's RTX.
HOSTINFO_DEFAULT_PORT = int(os.environ.get("ALICE_CONSOLE_HOSTINFO_PORT", "9621"))   # tests take a free one
HOSTINFO_TIMEOUT_S = 1.5
HOSTINFO_CACHE_TTL_S = 2.0

# scrypt params — mirrors hermes' knobs; CPU-bound ~100ms on aimax1.
SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_SALT_LEN = 16
SCRYPT_KEY_LEN = 32

log = logging.getLogger("alice-console")
logging.basicConfig(
    level=os.environ.get("ALICE_CONSOLE_LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)


# ─────────────────────────────────────────────────────────────────────
# 2. Auth
# ─────────────────────────────────────────────────────────────────────


def _load_auth() -> dict[str, Any]:
    """Load the auth config: username, scrypt hash, salt, params, session_key."""
    if not AUTH_FILE.exists():
        raise RuntimeError(
            f"Auth file missing: {AUTH_FILE}. Run scripts/init_auth.py first."
        )
    return json.loads(AUTH_FILE.read_text())


def _scrypt(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_KEY_LEN,
    )


def _scrypt_verify(password: str, salt: bytes, expected: bytes) -> bool:
    return hmac.compare_digest(_scrypt(password, salt), expected)


def _password_ok(auth: dict[str, Any], password: str) -> bool:
    return _scrypt_verify(password, _b64d(auth["salt"]), _b64d(auth["hash"]))


def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _principals_map() -> dict[str, "_principals.Principal"]:
    return _principals.REGISTRY.load(AUTH_FILE)


def _load_auth_for(p: "_principals.Principal") -> dict[str, Any]:
    """Credentials for one principal: the primary's are the original
    ``auth.json``; everyone else's live under ``users/<id>/``."""
    if p.primary:
        return _load_auth()
    return json.loads(_principals.auth_path(AUTH_FILE, p).read_text())


def _auth_file_for(p: "_principals.Principal") -> Path:
    return _principals.auth_path(AUTH_FILE, p)


def _session_payload(cookie: str | None) -> dict[str, Any] | None:
    """The verified session, or None. Adds ``p`` (principal id) and
    ``role``, both resolved now from principals.yaml (a removed or
    demoted principal takes effect on the next request).

    The unverified body only picks *whose* key to check: the MAC must
    verify with that principal's own ``session_key`` and the signed
    ``u`` must be that principal's login username. A cookie with no
    ``p`` claim (every cookie minted before multi-user) is checked only
    against the primary's ``auth.json``, exactly as before."""
    if not cookie or not isinstance(cookie, str):
        return None
    try:
        claimed = json.loads(_b64d(cookie.split(".", 1)[0]))
        if not isinstance(claimed, dict):
            return None
        ps = _principals_map()
        pid = claimed.get("p")
        if pid is None:
            p = _principals.primary(ps)
        elif isinstance(pid, str) and pid in ps:
            p = ps[pid]
        else:
            return None
        auth = _load_auth_for(p)
        payload = _verify_session(_b64d(auth["session_key"]), cookie)
        if payload is None or payload.get("u") != auth.get("username") or _ended.is_ended(AUTH_FILE, payload):
            return None
        payload["p"], payload["role"] = p.id, p.role
        return payload
    except Exception:
        return None


def passkey_only() -> bool:
    """``ALICE_CONSOLE_PASSKEY_ONLY=1`` (console.env): no password sign-in
    on any path, plain http → https://console.jcronq.com. Flip only once the
    owner has a passkey on console.jcronq.com (the one address, home and
    away; ``jq '.credentials[].rp_id' passkeys.json``)."""
    return os.environ.get("ALICE_CONSOLE_PASSKEY_ONLY", "").strip() == "1"


def _session_ok(cookie: str | None) -> bool:
    """Valid, unexpired session cookie signed with its principal's current key."""
    return _session_payload(cookie) is not None


def _session_principal(s: dict[str, Any]) -> "_principals.Principal":
    """The principal of a verified session (``require_session`` payload)."""
    ps = _principals_map()
    p = ps.get(str(s.get("p") or ""))
    if p is None:
        if "p" in s:
            raise HTTPException(status_code=401, detail="bad session")
        p = _principals.primary(ps)  # tests that override require_session
    return p


def _session_route_allowed(cookie: str | None, method: str, path: str) -> bool:
    return _principals.route_allowed(_session_payload(cookie), method, path)


def _session_holder(cookie: str | None, path: str) -> tuple[str, str, str] | None:
    """Whose session it is and what it sees there: what an open stream is held to."""
    s = _session_payload(cookie)
    if s is None or not _principals.route_allowed(s, "GET", path):
        return None
    return s["p"], s["role"], _session_principal(s).chat_thread


def _while_signed_in(request: Request | None, stream: Any) -> Any:
    """``stream``, ended when the session that opened it is gone."""
    cookie = getattr(request, "cookies", {}).get(SESSION_COOKIE)
    if not cookie or require_session in app.dependency_overrides:
        return stream                          # only in tests: require_session wants a cookie
    return while_here(stream, StillHere(lambda: _session_holder(cookie, request.url.path)))


def _issue_session(
    request: Request,
    resp: Response,
    auth: dict[str, Any],
    principal: "_principals.Principal | None" = None,
    auth_at: float | None = None,
) -> None:
    """Sign a fresh session and set the cookie. ``Secure`` only when the
    browser is on https (the tunnel) — plain-http LAN access must keep
    working, and a Secure cookie would never be sent back over http.
    ``principal`` None = the primary (pre-multi-user callers).
    ``auth_at``: when the person last actually proved who they are
    (password / passkey / setup link) → ``at`` claim, for the actions
    that need a fresh sign-in (security.require_fresh). A re-issued
    cookie carries the old value; None = 0 (never fresh).
    A cookie for somebody who is signed in here already goes on with their
    session (one sign-out ends all its cookies); anybody else's session in
    this browser ends.
    Passkey-only mode: never a session over plain http (localhost tests
    excepted)."""
    if passkey_only() and not _session_transport_ok(request):
        raise HTTPException(status_code=403, detail="sign in over https")
    if principal is None:
        principal = _principals.primary(_principals_map())
    now = int(time.time())
    before = _session_payload(getattr(request, "cookies", {}).get(SESSION_COOKIE))
    same = before is not None and before["p"] == principal.id and bool(before.get("nonce"))
    if before is not None and not same:
        _ended.end(AUTH_FILE, before, SESSION_TTL_SECONDS)
    payload = {
        "u": auth["username"],
        "p": principal.id,
        "iat": now,
        "exp": now + SESSION_TTL_SECONDS,
        "nonce": before["nonce"] if same else secrets.token_urlsafe(8),
        "at": int(auth_at or 0),
    }
    resp.set_cookie(
        SESSION_COOKIE,
        _sign_session(_b64d(auth["session_key"]), payload),
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="strict",
        secure=_security.is_https(request),
        path="/",
    )


def _session_transport_ok(request: Request) -> bool:
    if _security.is_https(request):
        return True
    host = (urlsplit(f"//{request.headers.get('host') or ''}").hostname or "").lower()
    return host == "localhost" and _security._peer_is_loopback(request)


def _gate(request: Request) -> Response | None:
    """What is refused or sent elsewhere before anybody asks for a session."""
    return _parts.gate(request) or _plain_http_gate(request)


def _plain_http_gate(request: Request) -> Response | None:
    """Passkey-only mode: plain http from anywhere but loopback (deploy.sh's
    hash checks, cloudflared/Caddy arrive as https) never reaches a route.
    GET/HEAD → 308 to the https home address; anything else 403."""
    if not passkey_only() or _security.is_https(request) or _security._peer_is_loopback(request):
        return None
    if request.url.path == "/healthz":
        return None
    if request.method in ("GET", "HEAD"):
        q = request.url.query
        return RedirectResponse(
            _security.HOME_URL + request.url.path + (f"?{q}" if q else ""), status_code=308
        )
    return JSONResponse({"detail": "use " + _security.HOME_URL}, status_code=403)


def _sign_session(session_key: bytes, payload: dict[str, Any]) -> str:
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    body_b64 = base64.urlsafe_b64encode(body).rstrip(b"=")
    mac = hmac.new(session_key, body_b64, hashlib.sha256).digest()
    mac_b64 = base64.urlsafe_b64encode(mac).rstrip(b"=")
    return f"{body_b64.decode()}.{mac_b64.decode()}"


def _verify_session(session_key: bytes, cookie: str) -> dict[str, Any] | None:
    try:
        body_b64, mac_b64 = cookie.split(".", 1)
        expected = hmac.new(
            session_key, body_b64.encode(), hashlib.sha256
        ).digest()
        actual = _b64d(mac_b64)
        if not hmac.compare_digest(expected, actual):
            return None
        body = _b64d(body_b64)
        payload = json.loads(body)
        if payload.get("exp", 0) < time.time():
            return None
        return payload
    except Exception:
        return None


def _b64d(s: str) -> bytes:
    """URL-safe b64 decode, re-adding stripped padding."""
    if isinstance(s, bytes):
        s = s.decode()
    pad = (-len(s)) % 4
    return base64.urlsafe_b64decode(s + ("=" * pad))


def require_session(
    request: HTTPConnection,   # Request or WebSocket (/api/voice/stream)
    session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
) -> dict[str, Any]:
    if session is None:
        raise HTTPException(status_code=401, detail="no session")
    payload = _session_payload(session)
    if payload is None:
        raise HTTPException(status_code=401, detail="bad session")
    request.state.person = str(payload.get("p") or "")     # for the voice routes, which don't see the payload
    return payload


# ─────────────────────────────────────────────────────────────────────
# 3. Chat proxy (status-site :8095)
# ─────────────────────────────────────────────────────────────────────


def _reading() -> dict[str, str]:
    """The status site gives the chat only to who has its key. In a header: addresses end up in logs."""
    return {"X-Status-Key": _status_key()}


def _status_key() -> str:
    try:
        return STATUS_KEY_FILE.read_text().strip()
    except Exception as e:
        log.warning("status-site key unreadable: %s", e)
        return ""


_CHAT_CLIENT: httpx.AsyncClient | None = None


async def _chat_client() -> httpx.AsyncClient:
    global _CHAT_CLIENT
    if _CHAT_CLIENT is None:
        _CHAT_CLIENT = httpx.AsyncClient(
            base_url=STATUS_SITE_URL, timeout=httpx.Timeout(30.0, read=90.0)
        )
    return _CHAT_CLIENT


# ─────────────────────────────────────────────────────────────────────
# 4. Config editor
# ─────────────────────────────────────────────────────────────────────


CONFIG_FILES = {
    "model.yml": {
        "path": MODEL_YML,
        "format": "yaml",
        "services_to_bounce": ["alice-speaking", "alice-thinker"],
    },
    "pi-models.json": {
        "path": PI_MODELS_JSON,
        "format": "json",
        "services_to_bounce": ["alice-speaking", "alice-thinker"],
    },
    "principals.yaml": {
        "path": PRINCIPALS_YAML,
        "format": "yaml",
        "services_to_bounce": ["alice-speaking"],
    },
}

# Per-hemisphere → which s6 services to bounce after a scoped
# model.yml apply.  Thinking is watchdog'd — bounce both so the
# watchdog doesn't resurrect the old config.  Viewer is light-weight,
# just the one service.
HEMISPHERE_SERVICES = {
    "speaking": ["alice-speaking"],
    "thinking": ["alice-thinker", "alice-thinker-watchdog"],
    "viewer": ["alice-viewer"],
}

# When set truthy, model.yml applies skip the per-hemisphere s6 bounce
# and succeed on the file-write alone. Used by the experimental
# instance where s6 isn't present inside the target container; a
# missing /run/service tree means every bounce fails and the apply
# rolls back. Production leaves this unset (default) so every change
# still forces a service restart.
SKIP_BOUNCE = os.environ.get("ALICE_CONSOLE_SKIP_BOUNCE", "").strip().lower() in {
    "1",
    "true",
    "yes",
}

# Harness enum — authoritative set for V1 per spec.  Values pulled
# from the comment block at the top of model.yml.  Anything on disk
# outside this set is still honoured (marked custom_harness) so round-
# tripping never loses data.
HARNESS_CHOICES = ["claude-code", "pi", "hermes-agent", "codex"]

# Harness → allowed backend values.  claude-code backends come from
# the comment block at the top of model.yml; hermes-agent backends
# mirror hermes' own model-provider enum.
BACKEND_CHOICES_BY_HARNESS = {
    "claude-code": ["subscription", "api", "bedrock"],
    "pi": ["pi"],
    "hermes-agent": ["anthropic", "openai", "custom", "openrouter"],
    "codex": ["codex"],
}

# Model dropdown sources. Claude ids + ``<family>-latest`` aliases come
# from the runtime's single maintained table
# (``$ALICE_REPO/src/core/config/model_aliases.py``, loaded by path so
# the console keeps no copy); local models come live from LiteLLM
# (:4000) and alice-llm-proxy (:4100) ``/v1/models``.
CLAUDE_MODEL_BACKENDS = {"subscription", "api", "bedrock", "anthropic"}
LOCAL_MODEL_BACKENDS = {"pi", "litellm", "hermes", "custom"}
MODEL_ALIASES_PY = Path(
    os.environ.get(
        "ALICE_CONSOLE_MODEL_ALIASES_PY",
        REPO_ROOT / "src/core/config/model_aliases.py",
    )
)
_MODEL_OPTS_CACHE: dict[str, Any] = {}
MODEL_OPTS_TTL_S = 30.0


def _model_aliases_module() -> Any:
    """Import model_aliases.py by path (cached). None if unavailable."""
    mod = _MODEL_OPTS_CACHE.get("aliases_mod")
    if mod is not None:
        return mod
    import importlib.util

    try:
        spec = importlib.util.spec_from_file_location(
            "alice_console_model_aliases", MODEL_ALIASES_PY
        )
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    except Exception:
        return None
    _MODEL_OPTS_CACHE["aliases_mod"] = mod
    return mod


# pi-models.json carries provider ``apiKey`` values in plaintext. The raw
# config routes hand out a token per key instead (n = occurrence order)
# and put the real value back on diff/apply, so the browser never sees it.
_APIKEY_RE = re.compile(r'("apiKey"\s*:\s*)"((?:[^"\\]|\\.)*)"')
_APIKEY_TOKEN_RE = re.compile(r"__redacted_apiKey_(\d+)__")


def _redact_config_text(name: str, text: str) -> str:
    if name != "pi-models.json":
        return text
    n = iter(range(1_000_000))
    return _APIKEY_RE.sub(lambda m: f'{m.group(1)}"__redacted_apiKey_{next(n)}__"', text)


def _unredact_config_text(name: str, proposed: str) -> str:
    if name != "pi-models.json":
        return proposed
    path = CONFIG_FILES[name]["path"]
    current = [m.group(2) for m in _APIKEY_RE.finditer(path.read_text())] if path.exists() else []

    def put_back(m: re.Match[str]) -> str:
        i = int(m.group(1))
        if i >= len(current):
            raise HTTPException(status_code=400, detail="unknown redacted apiKey token")
        return current[i]

    return _APIKEY_TOKEN_RE.sub(put_back, proposed)


def _read_config_file(name: str) -> dict[str, Any]:
    entry = CONFIG_FILES.get(name)
    if not entry:
        raise HTTPException(status_code=404, detail=f"unknown config: {name}")
    path = entry["path"]
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"missing: {path}")
    raw = path.read_text()
    text = _redact_config_text(name, raw)
    parsed: Any | None = None
    parse_err: str | None = None
    try:
        if entry["format"] == "yaml":
            parsed = yaml.safe_load(text)
        else:
            parsed = json.loads(text)
    except Exception as e:
        parse_err = f"{type(e).__name__}: {e}"
    return {
        "name": name,
        "path": str(path),
        "format": entry["format"],
        "text": text,
        "parsed": parsed,
        "parse_error": parse_err,
        "size_bytes": len(raw.encode("utf-8")),
        "mtime": path.stat().st_mtime,
    }


def _hemisphere_summary(model_yml_parsed: Any) -> dict[str, Any]:
    """Pull the user-visible speaking/thinking/cozylobe summary out of model.yml."""
    out = {"speaking": {}, "thinking": {}, "cozylobe": {}, "backends": {}}
    if not isinstance(model_yml_parsed, dict):
        return out
    for hemi in ("speaking", "thinking", "cozylobe"):
        hd = model_yml_parsed.get(hemi) or {}
        if not isinstance(hd, dict):
            continue
        out[hemi] = {
            "harness": hd.get("harness"),
            "backend": hd.get("backend"),
            "model": hd.get("model"),
        }
    be = model_yml_parsed.get("backends") or {}
    if isinstance(be, dict):
        out["backends"] = {
            k: {
                "kind": (v or {}).get("kind") if isinstance(v, dict) else None,
                "endpoint": (v or {}).get("endpoint")
                if isinstance(v, dict)
                else None,
                "model": (v or {}).get("model") if isinstance(v, dict) else None,
            }
            for k, v in be.items()
            if isinstance(k, str)
        }
    return out


def _diff(old: str, new: str, path: str) -> str:
    return "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
            n=3,
        )
    )


def _validate_proposed(name: str, text: str) -> str | None:
    entry = CONFIG_FILES[name]
    try:
        if entry["format"] == "yaml":
            yaml.safe_load(text)
        else:
            json.loads(text)
    except Exception as e:
        return f"{type(e).__name__}: {e}"
    return None


def _write_config(name: str, text: str) -> None:
    entry = CONFIG_FILES[name]
    path: Path = entry["path"]
    # Keep a timestamped backup so Jason can roll back if the service
    # bounce reveals a sin we didn't catch in the parse-check.
    bak = path.with_suffix(path.suffix + f".bak-{int(time.time())}")
    if path.exists():
        bak.write_bytes(path.read_bytes())
    path.write_text(text)


# ─────────────────────────────────────────────────────────────────────
# 5. Services (docker exec on alice container)
# ─────────────────────────────────────────────────────────────────────


def _docker_exec(
    *args: str, timeout: int = 10, check: bool = False
) -> subprocess.CompletedProcess[str]:
    if CONTAINER_RUNTIME == "control":
        return _control.exec_like(*args, timeout=timeout)
    cmd = [*CONTAINER_CMD, "exec", ALICE_CONTAINER, *args]
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=check,
    )


# s6-svstat output shapes we handle:
#   up (pid 84889 pgid 84889) 34412 seconds
#   down 0 seconds, ready 42 seconds
#   down (signal SIGTERM) 33900 seconds, ready 33900 seconds
#   down (exitcode 0) 12 seconds, ready 12 seconds
# The pattern keys off the leading word; up-form carries pid, all
# down-forms don't. Parenthetical cause is captured for display.
_SVSTAT_UP_RE = re.compile(
    r"^up\s+\(pid\s+(?P<pid>\d+)[^)]*\)\s+(?P<secs>\d+)\s+seconds"
)
_SVSTAT_DOWN_RE = re.compile(
    r"^down\s+(?:\((?P<cause>[^)]+)\)\s+)?(?P<secs>\d+)\s+seconds"
)


def _parse_svstat(line: str) -> dict[str, Any]:
    line = (line or "").strip()
    m = _SVSTAT_UP_RE.match(line)
    if m:
        return {
            "state": "up",
            "pid": int(m.group("pid")),
            "seconds": int(m.group("secs")),
            "raw": line,
        }
    m = _SVSTAT_DOWN_RE.match(line)
    if m:
        return {
            "state": "down",
            "pid": None,
            "seconds": int(m.group("secs")),
            "cause": m.group("cause"),
            "raw": line,
        }
    return {"state": "unknown", "pid": None, "seconds": None, "raw": line}


def _service_status(name: str) -> dict[str, Any]:
    r = _docker_exec("/command/s6-svstat", f"/run/service/{name}")
    if r.returncode != 0:
        return {
            "name": name,
            "state": "missing",
            "raw": r.stderr.strip() or r.stdout.strip() or "no such service",
            "pid": None,
            "seconds": None,
        }
    parsed = _parse_svstat(r.stdout)
    parsed["name"] = name
    return parsed


# Containers without s6-overlay (Bazzite's speaking-only experimental-alice
# runs `python -m alice_speaking` as PID 1) have no /run/service. One exec
# answers "is s6 here?" and, if not, returns the process table. Output that
# is neither marker (exec failed, container down) falls back to the s6 path
# so production behaves exactly as before.
_SUPERVISOR_PROBE = (
    "if [ -d /run/service ]; then echo s6; "
    "else echo no-s6; ps -eo pid=,etimes=,args=; fi"
)
_SPEAKING_PROC_RE = re.compile(
    r"^\s*(?P<pid>\d+)\s+(?P<secs>\d+)\s+\S*python\S*\s+.*-m\s+alice_speaking(?:\s|$)"
)


def _probe_supervisor() -> tuple[str, str]:
    """Return ("s6" | "none", ps-output)."""
    try:
        r = _docker_exec("sh", "-c", _SUPERVISOR_PROBE)
    except subprocess.TimeoutExpired:
        return "s6", ""
    lines = (r.stdout or "").splitlines()
    if r.returncode == 0 and lines and lines[0].strip() == "no-s6":
        return "none", "\n".join(lines[1:])
    return "s6", ""


def _no_s6_status(name: str, ps_out: str) -> dict[str, Any]:
    if name != "alice-speaking":
        return {"name": name, "state": "unused", "pid": None, "seconds": None,
                "raw": "not used in this container (no s6)"}
    for line in ps_out.splitlines():
        m = _SPEAKING_PROC_RE.match(line)
        if m:
            return {"name": name, "state": "up", "pid": int(m.group("pid")),
                    "seconds": int(m.group("secs")), "raw": line.strip()}
    return {"name": name, "state": "down", "pid": None, "seconds": None,
            "raw": "no `python -m alice_speaking` process"}


def _service_action(name: str, action: str) -> dict[str, Any]:
    flag ={"start": "-u", "stop": "-Dd", "restart": "-t"}.get(action)
    if flag is None:
        raise HTTPException(status_code=400, detail=f"unknown action: {action}")
    if name not in SERVICE_NAMES:
        raise HTTPException(status_code=400, detail=f"unknown service: {name}")
    r = _docker_exec("/command/s6-svc", flag, f"/run/service/{name}")
    ok = r.returncode == 0
    return {
        "name": name,
        "action": action,
        "ok": ok,
        "stderr": r.stderr.strip(),
        "stdout": r.stdout.strip(),
    }


# ─────────────────────────────────────────────────────────────────────
# 6. Models (pi-models.json + litellm /v1/models)
# ─────────────────────────────────────────────────────────────────────


def _pi_models() -> dict[str, Any]:
    if not PI_MODELS_JSON.exists():
        return {"providers": [], "error": f"not found: {PI_MODELS_JSON}"}
    try:
        data = json.loads(PI_MODELS_JSON.read_text())
    except Exception as e:
        return {"providers": [], "error": f"{type(e).__name__}: {e}"}
    return {"data": data, "path": str(PI_MODELS_JSON)}


async def _litellm_models() -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(
            base_url=LITELLM_URL, timeout=httpx.Timeout(5.0)
        ) as c:
            r = await c.get(
                "/v1/models",
                headers={"Authorization": f"Bearer {LITELLM_MASTER_KEY}"},
            )
            r.raise_for_status()
            return r.json()
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


async def _openai_model_ids(base_url: str, key: str) -> tuple[list[str], str | None]:
    """``GET <base>/v1/models`` ids, cached MODEL_OPTS_TTL_S per URL."""
    if not base_url:
        return [], None
    ck = f"ids:{base_url}"
    hit = _MODEL_OPTS_CACHE.get(ck)
    now = time.time()
    if hit and now - hit[0] < MODEL_OPTS_TTL_S:
        return hit[1], hit[2]
    ids: list[str] = []
    err: str | None = None
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(3.0)) as c:
            r = await c.get(f"{base_url.rstrip('/')}/v1/models",
                            headers={"Authorization": f"Bearer {key}"})
            r.raise_for_status()
            ids = [d["id"] for d in (r.json().get("data") or [])
                   if isinstance(d, dict) and d.get("id")]
    except Exception as e:
        err = f"{base_url}: {type(e).__name__}: {e}"
    _MODEL_OPTS_CACHE[ck] = (now, ids, err)
    return ids, err


def _pi_registry() -> tuple[set[str], list[str], str | None]:
    """(providers, ``<provider>/<id>`` models, read error) from pi-models.json."""
    try:
        data = json.loads(PI_MODELS_JSON.read_text())
        provs = (data or {}).get("providers") or {}
        if not isinstance(provs, dict):
            raise ValueError("providers is not an object")
    except Exception as e:
        return set(), [], f"{PI_MODELS_JSON}: {type(e).__name__}: {e}"
    out: list[str] = []
    for prov, body in provs.items():
        models = (body.get("models") or []) if isinstance(body, dict) else []
        for mo in models:
            if isinstance(mo, dict) and mo.get("id"):
                out.append(f"{prov}/{mo['id']}")
    return set(provs), out, None


def _pi_registered_models() -> list[str]:
    """``<provider>/<id>`` for every model in pi-models.json."""
    return _pi_registry()[1]


def _is_pi_backed(harness: str | None, backend: str | None) -> bool:
    """The runtime routes ``backend: pi`` through pi-coding-agent
    (src/core/config/model.py); ``harness: pi`` / ``pi-mono`` imply it."""
    return (backend or "").strip() == "pi" or (harness or "").strip() in {"pi", "pi-mono"}


def _pi_model_problem(model: str | None) -> str | None:
    """Why pi can't run ``model``, or None.

    pi only knows a local provider's models if pi-models.json registers
    them — an unregistered ``llm-proxy/<id>`` crashes every wake at
    startup (2026-12-21: thinking relaunched ~1.4×/s). Local providers =
    the console's live sources (``litellm``, ``LLM_PROXY_PROVIDER``) plus
    any provider pi-models.json defines. Anything else (``openai-codex/…``,
    a bare id → openai-codex) is a pi built-in and passes.
    """
    model = (model or "").strip()
    if "/" not in model:
        return None
    prov, mid = model.split("/", 1)
    provs, models, err = _pi_registry()
    if prov not in provs | {"litellm", LLM_PROXY_PROVIDER}:
        return None
    if err:
        return f"can't verify {model}: {err}"
    if model in models:
        return None
    where = (f"provider {prov!r} has no model {mid!r}" if prov in provs
             else f"provider {prov!r} isn't defined")
    return (f"{model} isn't registered in pi-models.json ({where}); pi would "
            "fail on every start. Add it under Providers first.")


def _claude_options() -> tuple[list[dict[str, Any]], list[str], str]:
    mod = _model_aliases_module()
    if mod is None:
        return [], [f"model catalogue unavailable: {MODEL_ALIASES_PY}"], "none"
    cat = mod.claude_catalogue()
    opts: list[dict[str, Any]] = []
    for a in cat["aliases"]:
        opts.append({
            "value": a["alias"],
            "label": f"{a['family'].title()} (latest) → {a['resolves_to']}",
            "group": "Latest of class",
        })
    for mid in cat["models"]:
        opts.append({"value": mid, "label": mid, "group": "Pinned version"})
    errs = [] if not str(cat["source"]).startswith("unavailable") else [
        f"Anthropic models API {cat['source']} — showing built-in list"]
    return opts, errs, str(cat["source"])


PI_UNREGISTERED_GROUP = "Not in pi-models.json (pi can't use these)"


async def _local_options(pi: bool = False) -> tuple[list[dict[str, Any]], list[str], str]:
    opts: list[dict[str, Any]] = []
    errs: list[str] = []
    seen: dict[str, dict[str, Any]] = {}

    def add(value: str, group: str) -> None:
        if value in seen:
            seen[value].setdefault("also", []).append(group)
            return
        o = {"value": value, "label": value, "group": group}
        seen[value] = o
        opts.append(o)

    lite_ids, e1 = await _openai_model_ids(LITELLM_URL, LITELLM_MASTER_KEY)
    proxy_ids, e2 = await _openai_model_ids(LLM_PROXY_URL, LITELLM_MASTER_KEY)
    for i in lite_ids:
        add(f"litellm/{i}", "LiteLLM :4000 (live)")
    for i in proxy_ids:
        add(f"{LLM_PROXY_PROVIDER}/{i}", "alice-llm-proxy :4100 (live)")
    for v in _pi_registered_models():
        add(v, "pi-models.json")
    for o in opts:
        if o.get("also"):
            o["label"] = f"{o['value']}  ·  also {', '.join(g.split(' ')[0] for g in o.pop('also'))}"
    errs.extend(e for e in (e1,) if e)  # proxy may simply not be running
    if pi:
        # Live /v1/models ids pi-models.json doesn't register stay visible
        # (so it's clear why they're missing) but can't be picked.
        for o in opts:
            if _pi_model_problem(o["value"]):
                o["unavailable"] = True
                o["group"] = PI_UNREGISTERED_GROUP
                o["label"] = f"{o['value']}  ·  not registered"
        opts.sort(key=lambda o: bool(o.get("unavailable")))  # stable
    return opts, errs, "live"


async def _model_options(backend: str, current: str, harness: str = "") -> dict[str, Any]:
    backend = (backend or "").strip()
    current = (current or "").strip()
    pi = _is_pi_backed(harness, backend)
    if backend in CLAUDE_MODEL_BACKENDS:
        kind = "claude"
        opts, errs, source = _claude_options()
    elif backend in LOCAL_MODEL_BACKENDS:
        kind = "local"
        opts, errs, source = await _local_options(pi=pi)
    else:
        kind, opts, errs, source = "free", [], [], "none"
    in_list = (not current) or any(
        o["value"] == current and not o.get("unavailable") for o in opts)
    problem = _pi_model_problem(current) if pi and current else None
    if problem:
        errs = [problem, *errs]
    return {
        "backend": backend,
        "kind": kind,
        "options": opts,
        "current": current,
        "current_in_list": in_list,
        "current_unavailable": bool(problem),
        "errors": errs,
        "source": source,
    }


# ─────────────────────────────────────────────────────────────────────
# 7. Credentials (masked env writes)
# ─────────────────────────────────────────────────────────────────────


def _parse_env(text: str) -> dict[str, str]:
    """Minimal env parser — KEY=VALUE per line, # comments, no interpolation."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        # strip simple quotes
        if (v.startswith('"') and v.endswith('"')) or (
            v.startswith("'") and v.endswith("'")
        ):
            v = v[1:-1]
        out[k] = v
    return out


def _mask(value: str) -> str:
    if not value:
        return "<empty>"
    if len(value) <= 8:
        return "****" + value[-2:]
    return "****" + value[-4:]


def _read_env_file() -> tuple[dict[str, str], list[str]]:
    if not ENV_FILE.exists():
        return {}, []
    text = ENV_FILE.read_text()
    env = _parse_env(text)
    return env, text.splitlines()


def _write_env_file(updates: dict[str, str]) -> None:
    """Rewrite the env file in-place, preserving comments and order.
    New keys are appended at the end. Values are quoted with double-quotes
    and backslash-escaped."""
    if ENV_FILE.exists():
        text = ENV_FILE.read_text()
    else:
        ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
        text = ""
    lines = text.splitlines()
    present: set[str] = set()
    for i, line in enumerate(lines):
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k = s.split("=", 1)[0].strip()
        if k in updates:
            v = updates[k].replace("\\", "\\\\").replace('"', '\\"')
            lines[i] = f'{k}="{v}"'
            present.add(k)
    for k, v in updates.items():
        if k in present:
            continue
        v_esc = v.replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'{k}="{v_esc}"')
    new_text = "\n".join(lines)
    if not new_text.endswith("\n"):
        new_text += "\n"
    # Backup with a timestamp (for parity with config writes).
    bak = ENV_FILE.with_suffix(ENV_FILE.suffix + f".bak-{int(time.time())}")
    if ENV_FILE.exists():
        # Backups hold every secret too — owner-only, like the env file.
        fd = os.open(bak, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(ENV_FILE.read_bytes())
        ENV_FILE.write_text(new_text)
    else:
        fd = os.open(ENV_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(new_text)


# ─────────────────────────────────────────────────────────────────────
# 7.5. Structured config (model.yml / pi-models.json / principals.yaml)
# ─────────────────────────────────────────────────────────────────────
#
# These endpoints back the structured-form UI on the Config tab.  The
# raw text editor (/api/config/{name} + /diff + /apply) stays as a
# fallback / Advanced-view surface, but Jason's primary edits happen
# through the structured endpoints below.  Each one round-trips
# through ruamel.yaml (comment-preserving) or json.dumps(indent=2),
# and bounces only the services the touched subtree actually affects.


def _ruamel() -> YAML:
    """A ruamel.yaml instance tuned to minimally disturb our files.

    * ``preserve_quotes=True`` keeps "+1555…" strings quoted.
    * ``width=4096`` prevents mid-string line-wrapping.
    * indent=mapping/sequence/offset 2/4/2 matches the hand-written
      style used across our config tree.
    """
    y = YAML(typ="rt")
    y.preserve_quotes = True
    y.width = 4096
    y.indent(mapping=2, sequence=4, offset=2)
    return y


def _structured_model_yml() -> dict[str, Any]:
    """Load model.yml and shape it for the form UI."""
    if not MODEL_YML.exists():
        return {"error": f"missing: {MODEL_YML}"}
    text = MODEL_YML.read_text()
    data = yaml.safe_load(text) or {}
    if not isinstance(data, dict):
        return {"error": "model.yml did not parse as a mapping"}

    hemispheres: dict[str, dict[str, Any]] = {}
    extras: list[str] = []
    KNOWN_HEMI = {"speaking", "thinking", "viewer"}
    NON_HEMI = {"backends", "defaults"}
    for key, val in data.items():
        if not isinstance(key, str):
            continue
        if key in NON_HEMI:
            continue
        if not isinstance(val, dict):
            continue
        if key in KNOWN_HEMI:
            hemispheres[key] = _hemi_payload(key, val)
        else:
            extras.append(key)
            hemispheres[key] = _hemi_payload(key, val)

    backends_section = data.get("backends") or {}
    if not isinstance(backends_section, dict):
        backends_section = {}
    return {
        "hemispheres": hemispheres,
        "extras": extras,
        "backends": backends_section,
        "raw": text,
        "path": str(MODEL_YML),
        "harness_choices": HARNESS_CHOICES,
        "backend_choices_by_harness": BACKEND_CHOICES_BY_HARNESS,
        "hemisphere_services": HEMISPHERE_SERVICES,
    }


def _hemi_payload(name: str, val: dict[str, Any]) -> dict[str, Any]:
    import io as _io

    harness = val.get("harness")
    custom_harness = bool(harness) and harness not in HARNESS_CHOICES
    # ``enabled`` is a bool gate honored by each daemon's startup
    # (speaking/thinking/viewer; see src/core/config/model.py). Missing
    # on disk == True, but for thinking, which runs only if somebody says so.
    enabled = bool(val.get("enabled", name != "thinking"))
    y = _ruamel()
    buf = _io.StringIO()
    y.dump({name: val}, buf)
    subtree_yaml = buf.getvalue()
    return {
        "harness": harness,
        "backend": val.get("backend"),
        "model": val.get("model"),
        "reasoning_effort": val.get("reasoning_effort"),
        "streaming": val.get("streaming"),
        "enabled": enabled,
        "custom_harness": custom_harness,
        "raw_subtree": subtree_yaml,
        "known": name in {"speaking", "thinking", "viewer"},
        "extra_fields": [
            k for k in val.keys()
            if k not in {"harness", "backend", "model",
                         "reasoning_effort", "streaming", "enabled"}
        ],
    }


def _apply_hemisphere(hemi: str, patch: dict[str, Any]) -> dict[str, Any]:
    """Write ``patch`` into model.yml under ``hemi``, preserving the rest."""
    if not MODEL_YML.exists():
        return {"ok": False, "stage": "read", "error": f"missing {MODEL_YML}"}
    y = _ruamel()
    original_text = MODEL_YML.read_text()
    try:
        data = y.load(original_text)
    except Exception as e:
        return {"ok": False, "stage": "parse",
                "error": f"{type(e).__name__}: {e}"}
    if data is None:
        data = CommentedMap()
    if hemi not in data or not isinstance(data.get(hemi), dict):
        data[hemi] = CommentedMap()
    subtree = data[hemi]
    # Apply patch field-by-field so comments on untouched lines stay
    # anchored. Empty-string / None means "remove this field" for text
    # fields; ``enabled`` is treated specially because False is a
    # meaningful value we must preserve, while an omitted key means
    # "leave whatever's on disk alone".
    for field in ("harness", "backend", "model",
                  "reasoning_effort", "streaming"):
        if field not in patch:
            continue
        val = patch[field]
        if val is None or val == "":
            if field in subtree:
                del subtree[field]
            continue
        subtree[field] = val

    if "enabled" in patch:
        enabled_val = patch["enabled"]
        if enabled_val is None:
            # Explicit null → remove the key (rely on missing == True).
            if "enabled" in subtree:
                del subtree["enabled"]
        else:
            subtree["enabled"] = bool(enabled_val)

    # Refuse to point a pi-backed hemisphere at a model pi can't load
    # (2026-12-21 thinking crash loop). Checked on the merged result, and
    # only when this apply chooses the model or turns the hemisphere on —
    # a disable-only save must always go through.
    if any(f in patch for f in ("harness", "backend", "model")) or patch.get("enabled") is True:
        if _is_pi_backed(subtree.get("harness"), subtree.get("backend")):
            problem = _pi_model_problem(subtree.get("model"))
            if problem:
                return {"ok": False, "stage": "validate", "error": problem}

    import io as _io

    buf = _io.StringIO()
    y.dump(data, buf)
    new_text = buf.getvalue()
    try:
        yaml.safe_load(new_text)
    except Exception as e:
        return {"ok": False, "stage": "serialize",
                "error": f"{type(e).__name__}: {e}"}

    bak = MODEL_YML.with_suffix(
        MODEL_YML.suffix + f".bak-pre-apply-{int(time.time())}"
    )
    # Surface write failures (permissions, read-only mount) as a
    # structured error the UI renders, instead of a bare 500.
    try:
        bak.write_bytes(original_text.encode("utf-8"))
        MODEL_YML.write_text(new_text)
    except OSError as e:
        return {"ok": False, "stage": "write",
                "error": f"{type(e).__name__}: {e}"}
    diff = _diff(original_text, new_text, "model.yml")

    bounced: list[dict[str, Any]] = []
    svcs = HEMISPHERE_SERVICES.get(hemi, [])
    if SKIP_BOUNCE:
        # Environment opts out of service bounces entirely (experimental
        # instance where the target container has no s6 tree). The file
        # write is still the authoritative signal; daemons pick up
        # changes on their own restart cadence.
        for svc in svcs:
            bounced.append({"name": svc, "action": "restart",
                            "ok": True, "skipped": True,
                            "reason": "ALICE_CONSOLE_SKIP_BOUNCE"})
    else:
        for svc in svcs:
            try:
                bounced.append(_service_action(svc, "restart"))
            except HTTPException as e:
                bounced.append({"name": svc, "ok": False, "error": e.detail})
        # Roll back if every bounce failed.
        if svcs and bounced and not any(b.get("ok") for b in bounced):
            MODEL_YML.write_text(original_text)
            return {
                "ok": False,
                "stage": "bounce",
                "error": "all service bounces failed; file rolled back",
                "bounced": bounced,
                "backup": str(bak),
            }

    return {"ok": True, "diff": diff, "bounced": bounced, "backup": str(bak)}


# pi-coding-agent's own defaults for an absent model field
# (core/model-registry.js parseModels, pinned 0.71.0). An Apply that
# leaves such a field at its default keeps it absent on disk.
_PI_DEFAULT_CONTEXT = 128000
_PI_DEFAULT_MAX_TOKENS = 16384
_PI_INPUT_KINDS = ("text", "image")
_PI_MODEL_FIELDS = {"id", "name", "reasoning", "input", "contextWindow",
                    "maxTokens", "cost"}
# structured key → pi ``cost`` key ($ per 1M tokens).
_PI_COST_KEYS = (("input_cost", "input"), ("output_cost", "output"),
                 ("cache_read_cost", "cacheRead"),
                 ("cache_write_cost", "cacheWrite"))


def _pi_positive_int(v: Any) -> int | None:
    """Accept 262144 / "262144" / "262,144" / "262 144"; else None."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v if v > 0 else None
    if isinstance(v, float):
        return int(v) if v > 0 and v.is_integer() else None
    if isinstance(v, str):
        s = re.sub(r"[,\s_']", "", v)
        if s.isdigit() and int(s) > 0:
            return int(s)
    return None


def _pi_cost(v: Any) -> float | None:
    if v is None or v == "":
        return 0.0
    if isinstance(v, bool):
        return None
    try:
        f = float(str(v).replace(",", "").strip()) if isinstance(v, str) else float(v)
    except (TypeError, ValueError):
        return None
    return f if f >= 0 and f == f and f != float("inf") else None


def _pi_model_entry(m: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """Structured model (UI shape) → pi-models.json entry.

    Overlays the edited fields onto ``_raw`` (the on-disk entry) so an
    untouched model serialises byte-for-byte as it was. Returns
    ``(None, None)`` for an id-less row (dropped, as before) and
    ``(None, error)`` on a validation failure.
    """
    mid = str(m.get("id") or "").strip()
    if not mid:
        return None, None
    raw = m.get("_raw") if isinstance(m.get("_raw"), dict) else None
    entry: dict[str, Any] = json.loads(json.dumps(raw)) if raw else {}

    def put(key: str, value: Any, default: Any) -> None:
        # Absent on disk + still pi's default → leave absent.
        if raw is not None and key not in raw and value == default:
            entry.pop(key, None)
            return
        entry[key] = value

    entry["id"] = mid
    put("name", str(m.get("name") or "").strip() or mid, mid)
    put("reasoning", bool(m.get("reasoning", False)), False)

    inp = m.get("input", ["text"])
    if not isinstance(inp, list) or any(i not in _PI_INPUT_KINDS for i in inp):
        return None, f"model {mid}: input must be a list of {list(_PI_INPUT_KINDS)}"
    put("input", list(dict.fromkeys(inp)), ["text"])

    for key, default in (("contextWindow", _PI_DEFAULT_CONTEXT),
                         ("maxTokens", _PI_DEFAULT_MAX_TOKENS)):
        n = _pi_positive_int(m.get(key, default))
        if n is None:
            return None, f"model {mid}: {key} must be a positive whole number"
        put(key, n, default)

    costs: dict[str, float] = {}
    for skey, ckey in _PI_COST_KEYS:
        c = _pi_cost(m.get(skey, 0))
        if c is None:
            return None, f"model {mid}: {ckey} cost must be a number ≥ 0"
        costs[ckey] = int(c) if c.is_integer() else c
    old_cost = entry.get("cost")
    if isinstance(old_cost, dict):
        # Overlay; unknown keys inside cost survive. Keep the on-disk
        # literal when numerically equal (0 vs 0.0 is not a change).
        for ckey, c in costs.items():
            if old_cost.get(ckey) != c:
                old_cost[ckey] = c
    elif raw is None or any(costs.values()):
        # pi's schema needs all four cost keys when ``cost`` is present.
        entry["cost"] = costs

    if raw is None:  # legacy payloads without _raw: keep their extras
        for k, v in (m.get("_extras") or {}).items():
            entry.setdefault(k, v)
    return entry, None


def _structured_pi_models() -> dict[str, Any]:
    if not PI_MODELS_JSON.exists():
        return {"error": f"missing: {PI_MODELS_JSON}"}
    text = PI_MODELS_JSON.read_text()
    try:
        data = json.loads(text)
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}", "raw": text}
    providers = data.get("providers") or {}
    if not isinstance(providers, dict):
        providers = {}
    out_providers: list[dict[str, Any]] = []
    for name, cfg in providers.items():
        if not isinstance(cfg, dict):
            continue
        models_raw = cfg.get("models") or []
        models_list: list[dict[str, Any]] = []
        for m in models_raw:
            if not isinstance(m, dict):
                continue
            cost = m.get("cost") or {}
            if not isinstance(cost, dict):
                cost = {}
            inp = m.get("input")
            models_list.append({
                "id": m.get("id", ""),
                "name": m.get("name", ""),
                "contextWindow": m.get("contextWindow", _PI_DEFAULT_CONTEXT),
                "maxTokens": m.get("maxTokens", _PI_DEFAULT_MAX_TOKENS),
                "input": list(inp) if isinstance(inp, list) else ["text"],
                "input_cost": cost.get("input", 0),
                "output_cost": cost.get("output", 0),
                "cache_read_cost": cost.get("cacheRead", 0),
                "cache_write_cost": cost.get("cacheWrite", 0),
                "reasoning": m.get("reasoning", False),
                "_extras": {
                    k: v for k, v in m.items() if k not in _PI_MODEL_FIELDS
                },
                # The model entry exactly as on disk (models carry no
                # secrets). Apply overlays the edited fields onto it so key
                # order, unknown keys (incl. inside ``cost``) and absent
                # pi-default fields survive an unchanged round trip.
                "_raw": m,
            })
        out_providers.append({
            "name": name,
            "baseUrl": cfg.get("baseUrl", ""),
            "api": cfg.get("api", "openai-completions"),
            "apiKey_set": bool(cfg.get("apiKey")),
            "models": models_list,
            "_extras": {
                k: v for k, v in cfg.items()
                if k not in {"baseUrl", "api", "apiKey", "models"}
            },
            # Key names only — never values (apiKey lives here).
            "_key_order": list(cfg.keys()),
        })
    return {
        "providers": out_providers,
        "raw": text,
        "path": str(PI_MODELS_JSON),
    }


def _apply_pi_models(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {"ok": False, "stage": "parse", "error": "payload not a dict"}
    providers = payload.get("providers") or []
    if not isinstance(providers, list):
        return {"ok": False, "stage": "parse",
                "error": "providers must be a list"}

    existing: dict[str, Any] = {}
    if PI_MODELS_JSON.exists():
        try:
            existing = json.loads(PI_MODELS_JSON.read_text()) or {}
        except Exception:
            existing = {}
    existing_providers = (
        (existing.get("providers") or {})
        if isinstance(existing, dict) else {}
    )

    new_providers: dict[str, Any] = {}
    for p in providers:
        if not isinstance(p, dict):
            continue
        name = (p.get("name") or "").strip()
        if not name:
            continue
        old_p = existing_providers.get(name) or {}
        if not isinstance(old_p, dict):
            old_p = {}
        # Preserve the existing apiKey when the UI passed an empty string.
        api_key = p.get("apiKey") or old_p.get("apiKey", "")
        model_list: list[dict[str, Any]] = []
        for m in p.get("models") or []:
            if not isinstance(m, dict):
                continue
            model_entry, err = _pi_model_entry(m)
            if err:
                return {"ok": False, "stage": "validate",
                        "error": f"provider {name}: {err}"}
            if model_entry is not None:
                model_list.append(model_entry)
        key_order = p.get("_key_order")
        known = key_order if isinstance(key_order, list) else None
        provider_entry: dict[str, Any] = {}
        base_url = p.get("baseUrl") or ""
        if base_url or (known is not None and "baseUrl" in known):
            provider_entry["baseUrl"] = base_url
        api = p.get("api") or "openai-completions"
        if known is None or "api" in known or api != "openai-completions":
            provider_entry["api"] = api
        if api_key:  # pi's schema rejects an empty apiKey
            provider_entry["apiKey"] = api_key
        provider_entry["models"] = model_list
        for k, v in (p.get("_extras") or {}).items():
            if k not in provider_entry:
                provider_entry[k] = v
        if known is not None:
            rank = {k: i for i, k in enumerate(known)}
            provider_entry = dict(sorted(
                provider_entry.items(),
                key=lambda kv: rank.get(kv[0], len(rank)),
            ))
        new_providers[name] = provider_entry

    new_doc: dict[str, Any] = {}
    if isinstance(existing, dict):
        for k, v in existing.items():
            if k == "providers":
                continue
            new_doc[k] = v
    new_doc["providers"] = new_providers
    new_text = json.dumps(new_doc, indent=2) + "\n"

    original_text = (
        PI_MODELS_JSON.read_text() if PI_MODELS_JSON.exists() else ""
    )
    bak = PI_MODELS_JSON.with_suffix(
        PI_MODELS_JSON.suffix + f".bak-pre-apply-{int(time.time())}"
    )
    if PI_MODELS_JSON.exists():
        bak.write_bytes(original_text.encode("utf-8"))
    PI_MODELS_JSON.write_text(new_text)
    diff = _diff(original_text, new_text, "pi-models.json")
    # No service bounce — pi re-reads models.json on each wake.
    return {
        "ok": True,
        "diff": diff,
        "backup": str(bak),
        "bounced": [],
        "note": "pi re-reads pi-models.json on each wake; no service bounce performed.",
    }


def _structured_principals() -> dict[str, Any]:
    if not PRINCIPALS_YAML.exists():
        return {"error": f"missing: {PRINCIPALS_YAML}"}
    text = PRINCIPALS_YAML.read_text()
    data = yaml.safe_load(text) or {}
    if not isinstance(data, dict):
        return {"error": "principals.yaml did not parse as a mapping",
                "raw": text}
    principals_raw = data.get("principals") or {}
    if not isinstance(principals_raw, dict):
        principals_raw = {}
    out: list[dict[str, Any]] = []
    for key, val in principals_raw.items():
        if not isinstance(val, dict):
            continue
        channels = val.get("channels") or []
        if not isinstance(channels, list):
            channels = []
        clean_channels: list[dict[str, Any]] = []
        for ch in channels:
            if not isinstance(ch, dict):
                continue
            clean_channels.append({
                "transport": ch.get("transport", ""),
                "address": ch.get("address", ""),
                "durable": bool(ch.get("durable", False)),
                "preferred": bool(ch.get("preferred", False)),
            })
        out.append({
            "id": str(key),
            "display_name": val.get("display_name", ""),
            "acts_on_behalf_of": val.get("acts_on_behalf_of", ""),
            "slash_commands": val.get("slash_commands", ""),
            "channels": clean_channels,
            "_extras": {
                k: v for k, v in val.items()
                if k not in {"display_name", "acts_on_behalf_of",
                             "slash_commands", "channels"}
            },
        })
    return {
        "principals": out,
        "raw": text,
        "path": str(PRINCIPALS_YAML),
    }


def _apply_principals(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {"ok": False, "stage": "parse", "error": "payload not a dict"}
    incoming = payload.get("principals") or []
    if not isinstance(incoming, list):
        return {"ok": False, "stage": "parse",
                "error": "principals must be a list"}

    original_text = (
        PRINCIPALS_YAML.read_text() if PRINCIPALS_YAML.exists() else ""
    )
    y = _ruamel()
    try:
        doc = y.load(original_text) if original_text else CommentedMap()
    except Exception as e:
        return {"ok": False, "stage": "parse",
                "error": f"{type(e).__name__}: {e}"}
    if not isinstance(doc, (CommentedMap, dict)):
        doc = CommentedMap()
    if "principals" not in doc or not isinstance(doc["principals"], dict):
        doc["principals"] = CommentedMap()
    principals_section = doc["principals"]

    # IDs not in the payload get removed; existing principals keep
    # their anchor so attached comments survive.
    incoming_ids = {
        p.get("id") for p in incoming if isinstance(p, dict)
    }
    for pid in list(principals_section.keys()):
        if pid not in incoming_ids:
            del principals_section[pid]

    for p in incoming:
        if not isinstance(p, dict):
            continue
        pid = (p.get("id") or "").strip()
        if not pid:
            continue
        if pid not in principals_section or not isinstance(
            principals_section.get(pid), dict
        ):
            principals_section[pid] = CommentedMap()
        sub = principals_section[pid]

        display = p.get("display_name") or ""
        if display:
            sub["display_name"] = display
        elif "display_name" in sub:
            del sub["display_name"]

        acts = p.get("acts_on_behalf_of") or ""
        if acts:
            sub["acts_on_behalf_of"] = acts
        elif "acts_on_behalf_of" in sub:
            del sub["acts_on_behalf_of"]

        slash = p.get("slash_commands")
        if slash in (None, ""):
            if "slash_commands" in sub:
                del sub["slash_commands"]
        else:
            sub["slash_commands"] = slash

        channels_in = p.get("channels") or []
        new_channels = CommentedSeq()
        for ch in channels_in:
            if not isinstance(ch, dict):
                continue
            entry = CommentedMap()
            entry["transport"] = ch.get("transport", "")
            entry["address"] = ch.get("address", "")
            if ch.get("durable"):
                entry["durable"] = True
            if ch.get("preferred"):
                entry["preferred"] = True
            # Flow style keeps each channel on one line, matching the
            # hand-written file.
            entry.fa.set_flow_style()
            new_channels.append(entry)
        sub["channels"] = new_channels

        for k, v in (p.get("_extras") or {}).items():
            if k not in sub:
                sub[k] = v

    import io as _io

    buf = _io.StringIO()
    y.dump(doc, buf)
    new_text = buf.getvalue()
    try:
        yaml.safe_load(new_text)
    except Exception as e:
        return {"ok": False, "stage": "serialize",
                "error": f"{type(e).__name__}: {e}"}

    bak = PRINCIPALS_YAML.with_suffix(
        PRINCIPALS_YAML.suffix + f".bak-pre-apply-{int(time.time())}"
    )
    if PRINCIPALS_YAML.exists():
        bak.write_bytes(original_text.encode("utf-8"))
    PRINCIPALS_YAML.write_text(new_text)
    diff = _diff(original_text, new_text, "principals.yaml")

    bounced: list[dict[str, Any]] = []
    for svc in CONFIG_FILES["principals.yaml"]["services_to_bounce"]:
        try:
            bounced.append(_service_action(svc, "restart"))
        except HTTPException as e:
            bounced.append({"name": svc, "ok": False, "error": e.detail})
    if bounced and not any(b.get("ok") for b in bounced):
        PRINCIPALS_YAML.write_text(original_text)
        return {
            "ok": False,
            "stage": "bounce",
            "error": "all service bounces failed; file rolled back",
            "bounced": bounced,
            "backup": str(bak),
        }
    return {"ok": True, "diff": diff, "bounced": bounced, "backup": str(bak)}


# ─────────────────────────────────────────────────────────────────────
# 8. Inference monitor (llama-server /slots scrubbing + polling)
# ─────────────────────────────────────────────────────────────────────

# PRIVACY INVARIANT (hard):
#   Jason explicitly said "don't look at any content in the message
#   streams the servers are processing." We NEVER touch `prompt`,
#   `content`, message bodies, or anything string-shaped from /slots.
#
# The only way we touch /slots is through `_scrub_slot()` below, which
# builds a new dict using an explicit allowlist. Even if a future
# llama.cpp build adds a new string field, it CANNOT reach the
# frontend — missing-from-allowlist means dropped.
_SLOT_ALLOWED_FIELDS: tuple[str, ...] = (
    "id",
    "n_ctx",
    "is_processing",
    "id_task",
    "n_prompt_tokens",
    "n_prompt_tokens_processed",
    "n_prompt_tokens_cache",
    # llama.cpp may add these later; already numeric, keep allowlisted
    # so they flow through if present:
    "n_past",
    "n_decoded",
    "release_queued",
    "speculative",
)
# Nested next_token[0] — also strict allowlist.
_SLOT_NEXT_TOKEN_ALLOWED: tuple[str, ...] = (
    "has_next_token",
    "n_remain",
    "n_decoded",
)

# Per-slot tracking state for tok/s derivation. Keyed by
# (server_name, slot_id). Resets on task_id change.
_INFERENCE_SLOT_STATE: dict[tuple[str, int], dict[str, Any]] = {}

# Rolling history for sparklines + /api/inference/history endpoint.
_INFERENCE_HISTORY: deque[dict[str, Any]] = deque(maxlen=INFERENCE_HISTORY_MAX_ROWS)

# Cached /props response per server. Keyed by server name.
_INFERENCE_PROPS_CACHE: dict[str, dict[str, Any]] = {}

# Last scrubbed /slots snapshot per server (written by poller, read by endpoint).
_INFERENCE_SLOTS_SNAPSHOT: dict[str, dict[str, Any]] = {}

# Per-host alice-hostinfo snapshot. Keyed by (gpu_url, host_url) tuple
# (one upstream service covers both, so they collapse to the same host
# in practice, but we key on the pair so a weird override that splits
# them still works). Value is {"ts": float, "gpu": {...}, "host": {...},
# "unreachable": None | "reason"}.
_INFERENCE_HOSTINFO_SNAPSHOT: dict[tuple[str, str], dict[str, Any]] = {}

# Background poll task handle.
_INFERENCE_POLL_TASK: asyncio.Task[None] | None = None
_INFERENCE_HTTP_CLIENT: httpx.AsyncClient | None = None


def _scrub_slot(raw: dict[str, Any]) -> dict[str, Any]:
    """Build a new dict from `raw` using only the allowlist.

    Returns a fresh dict — the original is never passed downstream.
    """
    out: dict[str, Any] = {}
    for k in _SLOT_ALLOWED_FIELDS:
        if k in raw:
            v = raw[k]
            # Defense in depth: allowlist values are bool/int/float —
            # anything stringy gets dropped.
            if isinstance(v, (bool, int, float)):
                out[k] = v
    nt_raw = raw.get("next_token")
    if isinstance(nt_raw, list) and nt_raw and isinstance(nt_raw[0], dict):
        nt_out: dict[str, Any] = {}
        for k in _SLOT_NEXT_TOKEN_ALLOWED:
            if k in nt_raw[0]:
                v = nt_raw[0][k]
                if isinstance(v, (bool, int, float)):
                    nt_out[k] = v
        out["next_token"] = nt_out
    return out


def _derive_slot_state(scrubbed: dict[str, Any]) -> str:
    """Map scrubbed /slots fields to a UI-level state string."""
    if scrubbed.get("release_queued"):
        return "release_pending"
    if not scrubbed.get("is_processing"):
        return "idle"
    nt = scrubbed.get("next_token") or {}
    n_decoded = nt.get("n_decoded")
    if n_decoded is None:
        n_decoded = scrubbed.get("n_decoded", 0)
    if n_decoded and n_decoded > 0:
        return "generating"
    return "prompt_processing"


def _systemctl_status(service: str) -> dict[str, Any]:
    """Return {status, uptime_s} for a unit. Tries user scope then system.

    Uses `systemctl show --property=LoadState,ActiveState,...` so we can
    tell a genuine inactive-but-present unit from a not-loaded-in-this-scope
    unit and fall through accordingly.
    """
    def _probe(scope: list[str]) -> tuple[str | None, float | None]:
        try:
            r = subprocess.run(
                [
                    "systemctl",
                    *scope,
                    "show",
                    service,
                    "--property=LoadState,ActiveState,ActiveEnterTimestampMonotonic",
                ],
                capture_output=True,
                text=True,
                timeout=1.0,
            )
            props: dict[str, str] = {}
            for line in r.stdout.splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    props[k] = v
            load_state = props.get("LoadState", "")
            if load_state in ("not-found", "", "masked"):
                return (None, None)
            state = props.get("ActiveState") or "unknown"
            uptime = None
            mono_raw = props.get("ActiveEnterTimestampMonotonic", "0")
            try:
                mono_us = int(mono_raw)
            except ValueError:
                mono_us = 0
            if mono_us > 0:
                try:
                    with open("/proc/uptime") as f:
                        boot_up_s = float(f.read().split()[0])
                    uptime = max(0.0, boot_up_s - (mono_us / 1_000_000))
                except Exception:
                    pass
            return (state, uptime)
        except Exception:
            return (None, None)

    for scope in (["--user"], []):
        state, uptime = _probe(scope)
        if state is not None:
            return {"status": state, "uptime_s": uptime}
    return {"status": "unknown", "uptime_s": None}


async def _get_http_client() -> httpx.AsyncClient:
    global _INFERENCE_HTTP_CLIENT
    if _INFERENCE_HTTP_CLIENT is None:
        _INFERENCE_HTTP_CLIENT = httpx.AsyncClient(
            timeout=httpx.Timeout(INFERENCE_SLOT_TIMEOUT_S),
        )
    return _INFERENCE_HTTP_CLIENT


def _resolve_hostinfo_urls(server: dict[str, Any]) -> tuple[str, str]:
    """(gpu_url, host_url) — alice-hostinfo on the llama-server's own host
    (``host``, default 127.0.0.1)."""
    base = f"http://{server.get('host') or '127.0.0.1'}:{HOSTINFO_DEFAULT_PORT}"
    return f"{base}/api/v1/gpu", f"{base}/api/v1/host"


async def _fetch_hostinfo(server: dict[str, Any]) -> dict[str, Any]:
    """Cached per-host alice-hostinfo fetch. Returns
    {"gpu": {...}, "host": {...}, "unreachable": None | str}.

    Cache keyed by (gpu_url, host_url) with TTL HOSTINFO_CACHE_TTL_S so
    two llama-servers on the same host only trigger one upstream pair
    per poll cycle.
    """
    gpu_url, host_url = _resolve_hostinfo_urls(server)
    key = (gpu_url, host_url)
    now = time.time()
    cached = _INFERENCE_HOSTINFO_SNAPSHOT.get(key)
    if cached and (now - cached.get("ts", 0.0)) < HOSTINFO_CACHE_TTL_S:
        return cached

    client = await _get_http_client()
    out: dict[str, Any] = {"ts": now, "gpu": None, "host": None, "unreachable": None}
    try:
        r_gpu = await client.get(gpu_url, timeout=HOSTINFO_TIMEOUT_S)
        r_gpu.raise_for_status()
        out["gpu"] = r_gpu.json()
    except Exception as e:
        out["unreachable"] = f"{type(e).__name__}: {str(e)[:80]}"
    try:
        r_host = await client.get(host_url, timeout=HOSTINFO_TIMEOUT_S)
        r_host.raise_for_status()
        out["host"] = r_host.json()
    except Exception as e:
        if out["unreachable"] is None:
            out["unreachable"] = f"{type(e).__name__}: {str(e)[:80]}"
    _INFERENCE_HOSTINFO_SNAPSHOT[key] = out
    return out


def _empty_remote_gpu() -> dict[str, Any]:
    return {
        "device": "none",
        "name": None,
        "vram_bytes_used": 0,
        "vram_bytes_total": 0,
        "vram_used_pct": 0.0,
        "gtt_bytes_used": 0,
        "gtt_bytes_total": 0,
        "gtt_used_pct": 0.0,
        "busy_pct": None,
        "temp_c": None,
        "power_w": None,
    }


def _empty_remote_host() -> dict[str, Any]:
    return {
        "hostname": None,
        "load_avg_1m": None,
        "load_avg_5m": None,
        "load_avg_15m": None,
        "ram_bytes_used": 0,
        "ram_bytes_total": 0,
        "ram_bytes_available": 0,
        "swap_bytes_used": 0,
        "swap_bytes_total": 0,
    }


async def _fetch_llama_slots(server: dict[str, Any]) -> list[dict[str, Any]]:
    client = await _get_http_client()
    host = server.get("host", "127.0.0.1")
    port = server["port"]
    r = await client.get(f"http://{host}:{port}/slots")
    r.raise_for_status()
    data = r.json()
    if not isinstance(data, list):
        raise RuntimeError("slots: expected list")
    return data


async def _fetch_llama_props(server: dict[str, Any]) -> dict[str, Any]:
    name = server["name"]
    cached = _INFERENCE_PROPS_CACHE.get(name)
    now = time.time()
    if cached and (now - cached["ts"]) < INFERENCE_PROPS_CACHE_TTL_S:
        return cached["props"]
    try:
        client = await _get_http_client()
        host = server.get("host", "127.0.0.1")
        r = await client.get(f"http://{host}:{server['port']}/props")
        r.raise_for_status()
        props = r.json()
        trimmed = {
            "model_alias": props.get("model_alias"),
            "total_slots": props.get("total_slots"),
            "build_info": props.get("build_info"),
        }
        _INFERENCE_PROPS_CACHE[name] = {"ts": now, "props": trimmed}
        return trimmed
    except Exception as e:
        _INFERENCE_PROPS_CACHE[name] = {
            "ts": now,
            "props": {"model_alias": None, "total_slots": None, "error": str(e)[:80]},
        }
        return _INFERENCE_PROPS_CACHE[name]["props"]


def _compute_tok_per_sec(
    key: tuple[str, int],
    task_id: int | None,
    n_decoded: int,
    now: float,
) -> tuple[float | None, float | None]:
    """Return (tok_per_sec_last_3s, tok_per_sec_cumulative).

    Resets state when task_id changes.
    """
    st = _INFERENCE_SLOT_STATE.get(key)
    if task_id is None:
        if st is not None:
            _INFERENCE_SLOT_STATE.pop(key, None)
        return (None, None)

    if st is None or st.get("task_id") != task_id:
        _INFERENCE_SLOT_STATE[key] = {
            "task_id": task_id,
            "ts_task_start": now,
            "n_decoded_start": n_decoded,
            "tps_window": deque(maxlen=16),
        }
        st = _INFERENCE_SLOT_STATE[key]

    st["tps_window"].append((now, n_decoded))
    elapsed = now - st["ts_task_start"]
    cum: float | None = None
    if elapsed > 0.05:
        cum = max(0.0, (n_decoded - st["n_decoded_start"]) / elapsed)
    recent: float | None = None
    cutoff = now - 3.0
    window = [(t, n) for (t, n) in st["tps_window"] if t >= cutoff]
    if len(window) >= 2:
        (t0, n0), (t1, n1) = window[0], window[-1]
        dt = t1 - t0
        if dt > 0.05:
            recent = max(0.0, (n1 - n0) / dt)
    return (recent, cum)


_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _server_snapshot(server: dict[str, Any], props: dict[str, Any]) -> dict[str, Any]:
    """Build the per-server block in /api/inference/state."""
    snap = _INFERENCE_SLOTS_SNAPSHOT.get(server["name"]) or {}
    unreachable = snap.get("unreachable")
    if (server.get("host") or "127.0.0.1") in _LOOPBACK_HOSTS:
        svc = _systemctl_status(server["service"])
    else:
        # The unit lives in another host's systemd — this host can't see it.
        # The /slots probe is the only liveness signal we have.
        status = "unknown" if not snap else ("unreachable" if unreachable else "active")
        svc = {"status": status, "uptime_s": None}
    scrubbed_slots = snap.get("slots") or []

    out_slots: list[dict[str, Any]] = []
    total_slots = props.get("total_slots")

    if not scrubbed_slots and total_slots:
        for i in range(int(total_slots)):
            out_slots.append(
                {
                    "id": i,
                    "state": "unreachable" if unreachable else "idle",
                    "task_id": None,
                    "n_past": 0,
                    "n_prompt_tokens_processed": 0,
                    "n_prompt_tokens_cache": 0,
                    "n_prompt_tokens_total": 0,
                    "prompt_progress_pct": 0.0,
                    "n_decoded": 0,
                    "n_decoded_target": None,
                    "tokens_per_sec_last_3s": None,
                    "tokens_per_sec_cumulative": None,
                }
            )
    else:
        now = time.time()
        for s in scrubbed_slots:
            slot_id = s.get("id")
            if slot_id is None:
                continue
            state = _derive_slot_state(s)
            nt = s.get("next_token") or {}
            n_decoded = nt.get("n_decoded")
            if n_decoded is None:
                n_decoded = s.get("n_decoded", 0) or 0
            n_prompt_total = s.get("n_prompt_tokens", 0) or 0
            n_prompt_proc = s.get("n_prompt_tokens_processed", 0) or 0
            n_cache = s.get("n_prompt_tokens_cache", 0) or 0
            if state == "generating" and n_decoded:
                # Once decoding starts /slots' n_prompt_tokens = prompt +
                # n_decoded; the prompt alone is the difference.
                n_prompt_total = max(0, n_prompt_total - int(n_decoded))
            prompt_estimate = None
            progress = 0.0
            if state == "generating":
                # Prompt phase is over — the bar should read full.
                progress = 100.0
            else:
                # While the prompt is still being ingested, /slots'
                # n_prompt_tokens only counts tokens queued so far. Prefer
                # the hostinfo journal estimate of the real total.
                if state == "prompt_processing":
                    prompt_estimate = _prompt_estimate_for(
                        server, int(slot_id), s.get("id_task"), n_prompt_proc, now
                    )
                if prompt_estimate is not None:
                    n_prompt_total = prompt_estimate["total"]
                    # The joint solve leaves a few-hundred-token residual
                    # when nothing was cached — only show a real hit.
                    if prompt_estimate["cache_tokens"] >= 0.01 * n_prompt_total:
                        n_cache = max(n_cache, prompt_estimate["cache_tokens"])
                    progress = prompt_estimate["progress_pct"]
                    # Lets the in-flight client heuristic size-match now.
                    cur_task = _SLOT_TASKS_ACTIVE.get((server["name"], int(slot_id)))
                    if cur_task is not None and cur_task.get("task_id") == s.get("id_task"):
                        cur_task["n_prompt_est"] = prompt_estimate["total"]
                elif n_prompt_total > 0:
                    done = max(n_prompt_proc, n_cache)
                    progress = round(100.0 * min(done, n_prompt_total) / n_prompt_total, 1)
            n_remain_raw = nt.get("n_remain")
            n_remain = int(n_remain_raw) if isinstance(n_remain_raw, (int, float)) else None
            # Derive a generation target when llama reported a finite budget.
            # n_remain<0 means "unlimited" per llama.cpp — leave target as None.
            if n_remain is not None and n_remain >= 0:
                n_decoded_target = int(n_decoded or 0) + n_remain
            else:
                n_decoded_target = None
            task_id = s.get("id_task")
            key = (server["name"], int(slot_id))
            recent, cum = _compute_tok_per_sec(key, task_id, int(n_decoded or 0), now)
            out_slots.append(
                {
                    "id": slot_id,
                    "state": "unreachable" if unreachable else state,
                    "task_id": task_id,
                    "n_past": n_prompt_proc,
                    "n_prompt_tokens_processed": n_prompt_proc,
                    "n_prompt_tokens_cache": n_cache,
                    "n_prompt_tokens_total": n_prompt_total,
                    "prompt_progress_pct": progress,
                    "prompt_total_known": state == "generating" or prompt_estimate is not None,
                    "prompt_estimate": prompt_estimate,
                    "n_decoded": int(n_decoded or 0),
                    "n_decoded_target": n_decoded_target,
                    "tokens_per_sec_last_3s": round(recent, 2) if recent is not None else None,
                    "tokens_per_sec_cumulative": round(cum, 2) if cum is not None else None,
                    "task": _slot_task_view(server["name"], int(slot_id), now),
                    "last_task": _slot_last_task_view(server["name"], int(slot_id), now),
                }
            )

    n_ctx = 0
    if scrubbed_slots:
        n_ctx = scrubbed_slots[0].get("n_ctx", 0) or 0

    # Pull the per-host cached alice-hostinfo snapshot. The poller
    # refreshes it; here we only read what's already cached so the
    # endpoint stays non-blocking and consistent across servers that
    # share a host.
    gpu_url, host_url = _resolve_hostinfo_urls(server)
    host_snap = _INFERENCE_HOSTINFO_SNAPSHOT.get((gpu_url, host_url)) or {}
    remote_gpu = host_snap.get("gpu") or _empty_remote_gpu()
    remote_host = host_snap.get("host") or _empty_remote_host()
    hostinfo_unreachable = host_snap.get("unreachable")

    return {
        "name": server["name"],
        "port": server["port"],
        "service": server["service"],
        "service_status": svc["status"],
        "uptime_s": svc["uptime_s"],
        "model": props.get("model_alias") or server["name"],
        "build_info": props.get("build_info"),
        "n_ctx": n_ctx,
        "n_slots": props.get("total_slots") or len(out_slots),
        "reachable": unreachable is None,
        "unreachable_reason": unreachable,
        "slots": out_slots,
        # Per-server host/GPU readings — reflect wherever this llama-server
        # actually runs (via alice-hostinfo on that host), not the host
        # that happens to run alice-console. Two servers sharing a host
        # see the same numbers (cached once per poll tick).
        "host": server.get("host") or "127.0.0.1",
        "gpu": remote_gpu,
        "host_info": remote_host,
        "hostinfo_unreachable": hostinfo_unreachable,
    }


async def _inference_poll_once() -> None:
    """One sweep: hit /slots on each server, update snapshots + history.

    Also hits alice-hostinfo on each unique llama-server host so the
    per-server GPU/VRAM/GTT + RAM/load records stay fresh for the
    `/api/inference/state` endpoint.
    """
    now = time.time()

    # Refresh hostinfo for each unique host in LLAMA_SERVERS. Two
    # servers on the same host collapse via the cache key (gpu_url,
    # host_url) — only one upstream pair is fetched per tick.
    seen_host_keys: set[tuple[str, str]] = set()
    host_gpu_for_history: dict[str, dict[str, Any]] = {}
    for server in LLAMA_SERVERS:
        key = _resolve_hostinfo_urls(server)
        if key in seen_host_keys:
            continue
        seen_host_keys.add(key)
        try:
            snap = await _fetch_hostinfo(server)
        except Exception as e:  # defensive — _fetch_hostinfo swallows its own
            snap = {
                "ts": now,
                "gpu": _empty_remote_gpu(),
                "host": _empty_remote_host(),
                "unreachable": f"{type(e).__name__}: {str(e)[:80]}",
            }
            _INFERENCE_HOSTINFO_SNAPSHOT[key] = snap
        gpu_for_host = snap.get("gpu") or _empty_remote_gpu()
        host_key_name = server.get("host") or "127.0.0.1"
        host_gpu_for_history[host_key_name] = gpu_for_host

    for server in LLAMA_SERVERS:
        try:
            raw_slots = await _fetch_llama_slots(server)
            scrubbed = [_scrub_slot(s) for s in raw_slots]
            _INFERENCE_SLOTS_SNAPSHOT[server["name"]] = {
                "ts": now,
                "slots": scrubbed,
                "unreachable": None,
            }
            await _fetch_llama_props(server)
            _track_slot_tasks(server, scrubbed, now)
            for s in scrubbed:
                slot_id = s.get("id")
                if slot_id is None:
                    continue
                state = _derive_slot_state(s)
                nt = s.get("next_token") or {}
                n_decoded = nt.get("n_decoded", 0) or 0
                task_id = s.get("id_task")
                key = (server["name"], int(slot_id))
                recent, _cum = _compute_tok_per_sec(
                    key, task_id, int(n_decoded or 0), now
                )
                _INFERENCE_HISTORY.append(
                    {
                        "ts": now,
                        "kind": "slot",
                        "server": server["name"],
                        "slot_id": slot_id,
                        "state": state,
                        "tok_per_sec": round(recent, 2) if recent is not None else None,
                    }
                )
        except Exception as e:
            _INFERENCE_SLOTS_SNAPSHOT[server["name"]] = {
                "ts": now,
                "slots": [],
                "unreachable": f"{type(e).__name__}: {str(e)[:80]}",
            }
            for k in list(_INFERENCE_SLOT_STATE.keys()):
                if k[0] == server["name"]:
                    _INFERENCE_SLOT_STATE.pop(k, None)

    await _refresh_spendlog(now)
    await _refresh_proxy(now)
    await _refresh_llama_progress(now)

    # One GPU row per unique host so the sparkline stays coherent even
    # when alice-console sits on a different machine from the llama-server.
    for host_name, gpu in host_gpu_for_history.items():
        _INFERENCE_HISTORY.append(
            {
                "ts": now,
                "kind": "gpu",
                "host": host_name,
                "gpu_pct": gpu.get("busy_pct"),
                "vram_pct": gpu.get("vram_used_pct"),
                "gtt_pct": gpu.get("gtt_used_pct"),
            }
        )


async def _inference_poll_loop() -> None:
    """Forever-loop polling at INFERENCE_POLL_INTERVAL_S."""
    await asyncio.sleep(0.5)
    while True:
        started = time.monotonic()
        try:
            await _inference_poll_once()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # pragma: no cover
            log.warning("inference poll failed: %r", e)
        elapsed = time.monotonic() - started
        delay = max(0.1, INFERENCE_POLL_INTERVAL_S - elapsed)
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            raise


# ─────────────────────────────────────────────────────────────────────
# 8a. Prompt-processing total estimate (alice-hostinfo journal metadata)
# ─────────────────────────────────────────────────────────────────────
#
# llama.cpp's /slots can't say how big a prompt is until it's fully
# ingested. alice-hostinfo on the llama host follows the servers' journals
# and parses ONLY the numeric `print_timing` / `select` / `release` lines
# (strict regexes) into a total estimate + ETA per (port, slot, task) —
# GET http://<host>:9621/api/v1/llama/progress. We re-filter its rows to
# a numeric allowlist. Unavailable → slots fall back to /slots numbers.

LLAMA_PROGRESS_HOSTINFO_PORT = 9621
LLAMA_PROGRESS_STALE_S = 30.0
_LLAMA_PROGRESS_KEEP: tuple[str, ...] = (
    "port", "slot", "task", "n_tokens", "progress", "done_tokens", "est_total",
    "est_total_lo", "est_total_hi", "est_approx", "cache_tokens",
    "pp_tps_recent", "eta_s", "n_samples", "age_s",
)
_LLAMA_PROGRESS_CACHE: dict[str, dict[str, Any]] = {}


def _llama_progress_host(server: dict[str, Any]) -> str:
    return str(server.get("host") or "127.0.0.1")


async def _refresh_llama_progress(now: float) -> None:
    for host in sorted({_llama_progress_host(s) for s in LLAMA_SERVERS}):
        entry = _LLAMA_PROGRESS_CACHE.setdefault(host, {"rows": {}, "fetched_at": None, "error": None})
        try:
            client = await _get_http_client()
            r = await client.get(
                f"http://{host}:{LLAMA_PROGRESS_HOSTINFO_PORT}/api/v1/llama/progress", timeout=1.5
            )
            r.raise_for_status()
            data = r.json()
            rows: dict[tuple[int, int, int], dict[str, Any]] = {}
            for raw in data.get("tasks") or []:
                if not isinstance(raw, dict) or raw.get("phase") != "prompt":
                    continue
                row = {k: raw.get(k) for k in _LLAMA_PROGRESS_KEEP
                       if isinstance(raw.get(k), (bool, int, float)) or raw.get(k) is None}
                try:
                    rows[(int(row["port"]), int(row["slot"]), int(row["task"]))] = row
                except (KeyError, TypeError, ValueError):
                    continue
            entry.update(rows=rows, fetched_at=now, error=None)
        except Exception as e:
            entry.update(rows={}, error=type(e).__name__)


def _prompt_estimate_for(
    server: dict[str, Any], slot_id: int, task_id: Any, n_processed: int, now: float
) -> dict[str, Any] | None:
    """Estimated prompt total for an in-flight prompt-processing slot, or
    None (endpoint down, task not seen in the journal yet, or no bounded
    estimate yet)."""
    entry = _LLAMA_PROGRESS_CACHE.get(_llama_progress_host(server))
    if not entry or entry.get("fetched_at") is None or task_id is None:
        return None
    fetched_age = max(0.0, now - entry["fetched_at"])
    if fetched_age > LLAMA_PROGRESS_STALE_S:
        return None
    row = entry["rows"].get((int(server["port"]), int(slot_id), int(task_id)))
    if not row or not row.get("est_total"):
        return None
    total = int(row["est_total"])
    cache = int(row.get("cache_tokens") or 0)
    # /slots' processed count can be a chunk ahead of the last log line.
    done = min(total, max(int(row.get("done_tokens") or 0), cache + int(n_processed or 0)))
    eta = row.get("eta_s")
    if eta is not None:
        eta = max(0.0, float(eta) - fetched_age)
    return {
        "total": total,
        "total_lo": row.get("est_total_lo"),
        "total_hi": row.get("est_total_hi"),
        "approx": bool(row.get("est_approx")),
        "done_tokens": done,
        "cache_tokens": cache,
        "progress_pct": round(100.0 * done / total, 1) if total else 0.0,
        "eta_s": round(eta, 1) if eta is not None else None,
        "pp_tps_recent": row.get("pp_tps_recent"),
        "source": "alice-hostinfo journal estimate",
    }


# ─────────────────────────────────────────────────────────────────────
# 8b. Slot-task tracking + LiteLLM request attribution
# ─────────────────────────────────────────────────────────────────────
#
# Answers "what is each slot working on / who sent it". PRIVACY: only
# numbers + ids. Slot data comes from _scrub_slot() (numeric allowlist);
# request data comes from alice-hostinfo's /api/v1/litellm/recent, which
# SELECTs an explicit metadata column list (no messages / response /
# request body). We re-filter those rows through _SPENDLOG_KEEP here too.
#
# Exact vs heuristic:
#   exact     — slot id, id_task, prompt/cache/decoded token counts (from
#               /slots); every column of a LiteLLM row (request_id, times,
#               model, client IP, token counts).
#   observed  — slot task start = first poll that saw the task (±poll
#               interval; later than reality if the console restarted
#               mid-task).
#   matched   — finished slot task ↔ LiteLLM row when the prompt-token
#               count is identical and the end times agree within
#               SPENDLOG_MATCH_WINDOW_S. Strong, but still an inference.
#   heuristic — client of an *in-flight* slot (LiteLLM only logs on
#               completion): nearest-size recent request on the same port,
#               or the only client seen on that port recently. And the
#               main / "auxiliary (small, paired)" labels (size + timing).

_SPENDLOG_DEFAULT_HOST = str(LLAMA_SERVERS[0].get("host") or "127.0.0.1")
SPENDLOG_URL = os.environ.get(
    "ALICE_CONSOLE_SPENDLOG_URL",
    f"http://{_SPENDLOG_DEFAULT_HOST}:9621/api/v1/litellm/recent?limit=80",
).strip()
SPENDLOG_REFRESH_S = 5.0
# Browser-facing LiteLLM admin UI (alice-litellm on aimax1, port 4000).
# LiteLLM 1.85.1's Logs view keeps its "Request ID" filter in component
# state — it reads no URL params besides ?page= — so there is no
# per-request deep link. We open the Logs tab and the frontend copies the
# request id to the clipboard for pasting into that filter.
# The address a browser reaches it at; empty: no links.
LITELLM_UI_URL = os.environ.get("ALICE_CONSOLE_LITELLM_UI_URL", "").strip().rstrip("/")
LITELLM_UI_LOGS_URL = f"{LITELLM_UI_URL}/ui/?page=logs" if LITELLM_UI_URL else ""
SPENDLOG_DISPLAY_ROWS = 20
SPENDLOG_MATCH_WINDOW_S = 15.0
SPENDLOG_GROUP_GAP_S = 8.0
SPENDLOG_CLIENT_LOOKBACK_S = 15 * 60
_SPENDLOG_KEEP = (
    "request_id", "startTime", "endTime", "completionStartTime", "model",
    "model_group", "api_base", "requester_ip_address", "prompt_tokens",
    "completion_tokens", "status", "user_agent",
)

_SLOT_TASKS_ACTIVE: dict[tuple[str, int], dict[str, Any]] = {}
_SLOT_TASKS_FINISHED: deque[dict[str, Any]] = deque(maxlen=400)
_SPENDLOG_CACHE: dict[str, Any] = {"ts": 0.0, "rows": [], "error": None, "fetched_at": None}

# alice-llm-proxy (aimax1 :4100) — the LiteLLM replacement. Its metadata
# API knows each request's exact backend port + slot from the moment it
# arrives (the proxy pins slots), so slot tiles and table rows get exact
# request ids — in flight included — and a per-request viewer link
# (/requests/<id>, behind the proxy's own login). Metadata only here.
LLM_PROXY_URL = os.environ.get(
    "ALICE_CONSOLE_LLM_PROXY_URL", f"http://{_SPENDLOG_DEFAULT_HOST}:4100"
).strip().rstrip("/")
LLM_PROXY_PUBLIC_URL = os.environ.get(
    "ALICE_CONSOLE_LLM_PROXY_PUBLIC_URL", ""
).strip().rstrip("/")
LLM_PROXY_REFRESH_S = 2.0
# pi provider id for the proxy in pi-models.json (renamed from "litellm" at cutover, 2026-12-17).
LLM_PROXY_PROVIDER = os.environ.get("ALICE_CONSOLE_LLM_PROXY_PROVIDER", "llm-proxy")
_PROXY_KEEP = (
    "request_id", "client_ip", "client_name", "alias", "backend", "backend_port",
    "slot", "affinity", "stream", "start_ts", "first_token_ts", "end_ts",
    "prompt_tokens", "completion_tokens", "cached_tokens", "status", "phase",
)
_PROXY_CACHE: dict[str, Any] = {"ts": 0.0, "rows": [], "error": None, "fetched_at": None}

try:
    from zoneinfo import ZoneInfo

    _ET = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover — tzdata missing
    _ET = timezone.utc


def _client_name(ip: str | None, user_agent: str | None = None) -> str:
    """Map a requester IP (+ User-Agent) to a human name. Unknown IPs pass
    through. Bazzite runs two callers from one IP — Bazzite Alice (pi, Node
    OpenAI SDK) and Hermes (Python OpenAI SDK); mirrors the proxy's
    config.yaml `clients:` rules for LiteLLM rows."""
    if not ip:
        return "unknown"
    if ip == "10.20.30.199":
        ua = (user_agent or "").lower()
        if "openai/js" in ua:
            return "Bazzite Alice"
        if "openai/python" in ua:
            return "Bazzite / Hermes"
        return "Bazzite"
    if ip.startswith("172.18."):
        return "alice container"
    if ip in ("127.0.0.1", "::1", "localhost"):
        return "aimax-local"
    if ip == "10.20.30.177":
        return "aimax1 host"
    return ip


def _row_client(r: dict[str, Any]) -> str:
    """Caller label for a request row: the proxy's own attribution when the
    row came from alice-llm-proxy, else IP + UA (LiteLLM spend log)."""
    px = r.get("_proxy")
    return (px or {}).get("client_name") or r.get("client_name") or _client_name(
        r.get("requester_ip_address"), r.get("user_agent")
    )


def _parse_utc(v: Any) -> float | None:
    """LiteLLM stores naive-UTC timestamps; return unix seconds."""
    if not isinstance(v, str) or not v:
        return None
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _port_of(api_base: Any) -> int | None:
    m = re.search(r":(\d{2,5})(?:/|$)", api_base or "") if isinstance(api_base, str) else None
    return int(m.group(1)) if m else None


def _fmt_et(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=_ET).strftime("%H:%M:%S")


def _track_slot_tasks(server: dict[str, Any], scrubbed: list[dict[str, Any]], now: float) -> None:
    """Record first/last-seen + token counts for each (slot, id_task)."""
    seen: set[tuple[str, int]] = set()
    for s in scrubbed:
        sid = s.get("id")
        if sid is None:
            continue
        key = (server["name"], int(sid))
        task_id = s.get("id_task")
        busy = bool(s.get("is_processing")) and task_id is not None
        cur = _SLOT_TASKS_ACTIVE.get(key)
        if cur is not None and (not busy or cur["task_id"] != task_id):
            _SLOT_TASKS_FINISHED.append(_SLOT_TASKS_ACTIVE.pop(key))
            cur = None
        if not busy:
            continue
        seen.add(key)
        nt = s.get("next_token") or {}
        if cur is None:
            cur = _SLOT_TASKS_ACTIVE[key] = {
                "server": server["name"],
                "port": int(server["port"]),
                "slot_id": int(sid),
                "task_id": task_id,
                "first_seen": now,
            }
        cur["last_seen"] = now
        n_raw = int(s.get("n_prompt_tokens") or 0)
        n_dec = int(nt.get("n_decoded") or s.get("n_decoded") or 0)
        cur["n_cache"] = int(s.get("n_prompt_tokens_cache") or 0)
        cur["n_decoded"] = n_dec
        # llama.cpp semantics (observed on our build): while the prompt is
        # still being ingested, n_prompt_tokens = tokens queued so far
        # (grows in n_batch chunks) — only a lower bound. Once decoding
        # starts it reads prompt + n_decoded, so the true prompt size is
        # n_prompt_tokens - n_decoded and matches LiteLLM's prompt_tokens.
        if n_dec > 0:
            cur["n_prompt"] = n_raw - n_dec
            cur["prompt_exact"] = True
        elif not cur.get("prompt_exact"):
            cur["n_prompt"] = n_raw
            cur["prompt_exact"] = False
    # Slots that vanished from the response entirely → finished.
    for key in [k for k in _SLOT_TASKS_ACTIVE if k[0] == server["name"] and k not in seen]:
        _SLOT_TASKS_FINISHED.append(_SLOT_TASKS_ACTIVE.pop(key))


def _proxy_viewer_url(request_id: Any) -> str | None:
    if not request_id or not LLM_PROXY_PUBLIC_URL:
        return None
    return f"{LLM_PROXY_PUBLIC_URL}/requests/{request_id}"


async def _refresh_proxy(now: float) -> None:
    """Pull alice-llm-proxy's recent + in-flight request metadata."""
    if not LLM_PROXY_URL or now - _PROXY_CACHE["ts"] < LLM_PROXY_REFRESH_S:
        return
    _PROXY_CACHE["ts"] = now
    try:
        client = await _get_http_client()
        r = await client.get(f"{LLM_PROXY_URL}/api/v1/requests/recent?limit=60", timeout=3.0)
        r.raise_for_status()
        data = r.json()
        rows = []
        for raw in data.get("rows") or []:
            if not isinstance(raw, dict) or not raw.get("request_id"):
                continue
            row = {k: raw.get(k) for k in _PROXY_KEEP}
            row["viewer_url"] = _proxy_viewer_url(row["request_id"])
            rows.append(row)
        _PROXY_CACHE.update(rows=rows, error=None, fetched_at=now)
    except Exception as e:
        _PROXY_CACHE["error"] = f"{type(e).__name__}: {str(e)[:80]}"


def _proxy_request_on_slot(port: int, slot_id: int, *, in_flight: bool,
                           near_ts: float | None = None) -> dict[str, Any] | None:
    """Exact proxy request on (port, slot): the in-flight one, or the most
    recent finished one that ended within SPENDLOG_MATCH_WINDOW_S of
    `near_ts` (the slot task's last-seen time)."""
    best = None
    for r in _PROXY_CACHE["rows"]:
        if r.get("backend_port") != port or r.get("slot") != slot_id:
            continue
        live = r.get("phase") not in (None, "done")
        if in_flight != live:
            continue
        if not in_flight:
            if near_ts is None or r.get("end_ts") is None:
                continue
            if abs(r["end_ts"] - near_ts) > SPENDLOG_MATCH_WINDOW_S:
                continue
        if best is None or (r.get("start_ts") or 0) > (best.get("start_ts") or 0):
            best = r
    if best is None:
        return None
    return {
        "request_id": best["request_id"],
        "viewer_url": best.get("viewer_url"),
        "client": best.get("client_name") or _client_name(best.get("client_ip")),
        "client_ip": best.get("client_ip"),
        "model": best.get("alias"),
        "phase": best.get("phase"),
        "status": best.get("status"),
        "affinity": best.get("affinity"),
    }


async def _refresh_spendlog(now: float) -> None:
    if not SPENDLOG_URL or now - _SPENDLOG_CACHE["ts"] < SPENDLOG_REFRESH_S:
        return
    _SPENDLOG_CACHE["ts"] = now
    try:
        client = await _get_http_client()
        r = await client.get(SPENDLOG_URL, timeout=6.0)
        r.raise_for_status()
        data = r.json()
        if not data.get("ok"):
            raise RuntimeError(str(data.get("error") or "upstream error")[:60])
        rows = []
        for raw in data.get("rows") or []:
            if not isinstance(raw, dict):
                continue
            row = {k: raw.get(k) for k in _SPENDLOG_KEEP}
            row["start_ts"] = _parse_utc(row["startTime"])
            row["end_ts"] = _parse_utc(row["endTime"])
            row["first_token_ts"] = _parse_utc(row["completionStartTime"])
            row["port"] = _port_of(row["api_base"])
            rows.append(row)
        _SPENDLOG_CACHE.update(rows=rows, error=None, fetched_at=now)
    except Exception as e:
        _SPENDLOG_CACHE["error"] = f"{type(e).__name__}: {str(e)[:80]}"


def _match_task_to_row(task: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Finished slot task ↔ LiteLLM row: same port, identical prompt
    tokens, end times within SPENDLOG_MATCH_WINDOW_S. Closest end wins."""
    best, best_dt = None, None
    if not task.get("prompt_exact"):
        return None
    for r in rows:
        if r.get("port") != task["port"] or r.get("prompt_tokens") != task.get("n_prompt"):
            continue
        if r.get("end_ts") is None:
            continue
        dt = abs(r["end_ts"] - task["last_seen"])
        if dt <= SPENDLOG_MATCH_WINDOW_S and (best_dt is None or dt < best_dt):
            best, best_dt = r, dt
    if best is None:
        return None
    return {"row": best, "end_delta_s": round(best_dt or 0.0, 1)}


def _attribute_active_slot(task: dict[str, Any], rows: list[dict[str, Any]], now: float) -> dict[str, Any]:
    """Guess the client of an in-flight slot task. Always heuristic."""
    n = int(task.get("n_prompt") or 0)
    sized = bool(task.get("prompt_exact"))
    if not sized and task.get("n_prompt_est"):
        # Journal-based estimate (alice-hostinfo) — within a few % of the
        # real total, well inside the size tolerance below.
        n, sized = int(task["n_prompt_est"]), True
    recent = [
        r for r in rows
        if r.get("port") == task["port"] and r.get("end_ts")
        and now - r["end_ts"] <= SPENDLOG_CLIENT_LOOKBACK_S
    ]
    if n > 0 and sized:
        tol = max(8000, int(0.10 * n))
        cands = [r for r in recent if r.get("prompt_tokens") and abs(n - r["prompt_tokens"]) <= tol]
        if cands:
            r = min(cands, key=lambda r: abs(n - r["prompt_tokens"]) / n + (now - r["end_ts"]) / 600)
            delta = n - r["prompt_tokens"]
            return {
                "kind": "heuristic",
                "client": _row_client(r),
                "client_ip": r.get("requester_ip_address"),
                "basis": (
                    f"{'estimated ' if not task.get('prompt_exact') else ''}"
                    f"prompt size within {abs(delta):,} tokens of request "
                    f"{str(r.get('request_id') or '')[-8:]} ({int(now - r['end_ts'])}s ago)"
                ),
                "request_id": r.get("request_id"),
            }
    callers = {(r.get("requester_ip_address"), _row_client(r)) for r in recent}
    if len(callers) == 1:
        ip, name = next(iter(callers))
        return {
            "kind": "heuristic",
            "client": name,
            "client_ip": ip,
            "basis": f"only client on :{task['port']} in the last {SPENDLOG_CLIENT_LOOKBACK_S // 60} min",
            "request_id": None,
        }
    return {
        "kind": "unknown",
        "client": None,
        "client_ip": None,
        "basis": (
            "no completed LiteLLM request of similar size yet (logged on completion)"
            if sized else
            "prompt still loading — size unknown until generation starts; multiple clients recently"
        ),
        "request_id": None,
    }


def _task_litellm_link(task: dict[str, Any], rows: list[dict[str, Any]], finished: bool) -> dict[str, Any]:
    """LiteLLM Logs link for a slot tile. request_id only on an exact
    match (finished task, identical prompt tokens, end within window);
    in-flight tasks never have one — LiteLLM logs on completion."""
    m = _match_task_to_row(task, rows) if finished else None
    row = m["row"] if m else None
    return {
        "logs_url": LITELLM_UI_LOGS_URL,
        "request_id": row.get("request_id") if row else None,
        "client": _row_client(row) if row else None,
        "end_delta_s": m["end_delta_s"] if m else None,
    }


def _slot_task_view(server_name: str, slot_id: int, now: float) -> dict[str, Any] | None:
    task = _SLOT_TASKS_ACTIVE.get((server_name, int(slot_id)))
    if task is None:
        return None
    rows = _SPENDLOG_CACHE["rows"]
    return {
        "first_seen_unix": int(task["first_seen"]),
        "first_seen_et": _fmt_et(task["first_seen"]),
        "elapsed_s": round(now - task["first_seen"], 1),
        "prompt_tokens": task.get("n_prompt"),
        "prompt_exact": bool(task.get("prompt_exact")),
        "attribution": _attribute_active_slot(task, rows, now),
        "litellm": _task_litellm_link(task, rows, finished=False),
        "proxy": _proxy_request_on_slot(task["port"], task["slot_id"], in_flight=True),
    }


def _slot_last_task_view(server_name: str, slot_id: int, now: float) -> dict[str, Any] | None:
    """Most recent finished task on an idle slot (within the client
    lookback), with its exact LiteLLM match once the spend log has it."""
    if (server_name, int(slot_id)) in _SLOT_TASKS_ACTIVE:
        return None
    for task in reversed(_SLOT_TASKS_FINISHED):
        if task["server"] != server_name or task["slot_id"] != int(slot_id):
            continue
        if now - task["last_seen"] > SPENDLOG_CLIENT_LOOKBACK_S:
            return None
        return {
            "task_id": task["task_id"],
            "finished_et": _fmt_et(task["last_seen"]),
            "finished_ago_s": round(now - task["last_seen"], 1),
            "prompt_tokens": task.get("n_prompt"),
            "prompt_exact": bool(task.get("prompt_exact")),
            "litellm": _task_litellm_link(task, _SPENDLOG_CACHE["rows"], finished=True),
            "proxy": _proxy_request_on_slot(
                task["port"], task["slot_id"], in_flight=False, near_ts=task["last_seen"]
            ),
        }
    return None


def _proxy_rows_as_spendlog() -> list[dict[str, Any]]:
    """alice-llm-proxy rows in the LiteLLM row shape (so grouping, roles
    and overlap counts treat both sources the same) + exact slot/link."""
    out = []
    for p in _PROXY_CACHE["rows"]:
        if p.get("start_ts") is None:
            continue
        out.append({
            "request_id": p["request_id"],
            "start_ts": p["start_ts"],
            "end_ts": p.get("end_ts"),
            "first_token_ts": p.get("first_token_ts"),
            "model_group": p.get("alias"),
            "requester_ip_address": p.get("client_ip"),
            "prompt_tokens": p.get("prompt_tokens"),
            "completion_tokens": p.get("completion_tokens"),
            "status": p.get("status"),
            "port": p.get("backend_port"),
            "_proxy": p,
        })
    return out


def _recent_requests_view(now: float) -> dict[str, Any]:
    rows = sorted(
        (r for r in list(_SPENDLOG_CACHE["rows"]) + _proxy_rows_as_spendlog()
         if r.get("start_ts") is not None),
        key=lambda r: r["start_ts"],
    )
    # Group: same client, start within SPENDLOG_GROUP_GAP_S of the
    # previous row in the group (ascending order).
    groups: list[list[dict[str, Any]]] = []
    last_by_client: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        # Per caller, not per IP: one IP can host several (Bazzite).
        key = f'{r.get("requester_ip_address") or "?"}|{_row_client(r)}'
        g = last_by_client.get(key)
        if g is not None and r["start_ts"] - g[-1]["start_ts"] <= SPENDLOG_GROUP_GAP_S:
            g.append(r)
        else:
            g = [r]
            groups.append(g)
            last_by_client[key] = g
    finished = list(_SLOT_TASKS_FINISHED)
    out: list[dict[str, Any]] = []
    for gi, g in enumerate(groups):
        biggest = max((x.get("prompt_tokens") or 0) for x in g)
        for r in g:
            pt = r.get("prompt_tokens") or 0
            role = None
            if len(g) > 1:
                small = pt < 0.10 * biggest and pt < 8000
                role = "auxiliary (small, paired)" if small else "main"
            overlaps = sum(
                1 for o in rows
                if o is not r and o.get("port") == r.get("port")
                and o.get("end_ts") and r.get("end_ts")
                and o["start_ts"] < r["end_ts"] and r["start_ts"] < o["end_ts"]
            )
            slot_match = None
            px = r.get("_proxy")
            if px is not None and isinstance(px.get("slot"), int):
                slot_match = {"server": px.get("backend"), "slot_id": px["slot"],
                              "task_id": None, "exact": True}
            for t in ([] if px is not None else reversed(finished)):
                m = _match_task_to_row(t, [r])
                if m:
                    slot_match = {
                        "server": t["server"], "slot_id": t["slot_id"],
                        "task_id": t["task_id"], "end_delta_s": m["end_delta_s"],
                    }
                    break
            dur = (r["end_ts"] - r["start_ts"]) if r.get("end_ts") else None
            ttft = (r["first_token_ts"] - r["start_ts"]) if r.get("first_token_ts") else None
            out.append({
                "request_id": r.get("request_id"),
                "start_unix": r["start_ts"],
                "start_et": _fmt_et(r["start_ts"]),
                "model": r.get("model_group") or r.get("model"),
                "port": r.get("port"),
                "client": _row_client(r),
                "client_ip": r.get("requester_ip_address"),
                "prompt_tokens": r.get("prompt_tokens"),
                "completion_tokens": r.get("completion_tokens"),
                "duration_s": round(dur, 1) if dur is not None else None,
                "ttft_s": round(ttft, 1) if ttft is not None and ttft >= 0 else None,
                "status": r.get("status"),
                "group": gi,
                "group_size": len(g),
                "role": role,
                "overlaps": overlaps,
                "slot_match": slot_match,
                "source": "proxy" if px is not None else "litellm",
                "viewer_url": px.get("viewer_url") if px is not None else None,
                "phase": px.get("phase") if px is not None else None,
            })
    out.sort(key=lambda x: x["start_unix"], reverse=True)
    return {
        "source": SPENDLOG_URL or None,
        "ok": _SPENDLOG_CACHE["error"] is None and bool(SPENDLOG_URL),
        "error": _SPENDLOG_CACHE["error"] if SPENDLOG_URL else "disabled (ALICE_CONSOLE_SPENDLOG_URL empty)",
        "fetched_age_s": round(now - _SPENDLOG_CACHE["fetched_at"], 1) if _SPENDLOG_CACHE["fetched_at"] else None,
        "litellm_logs_url": LITELLM_UI_LOGS_URL,
        "proxy": {
            "url": LLM_PROXY_PUBLIC_URL or None,
            "ok": _PROXY_CACHE["error"] is None and bool(LLM_PROXY_URL),
            "error": _PROXY_CACHE["error"],
        },
        "rows": out[:SPENDLOG_DISPLAY_ROWS],
    }


# ─────────────────────────────────────────────────────────────────────
# 9. App bootstrap + routes
# ─────────────────────────────────────────────────────────────────────


from .secrets_page import MAX_BODY as _SECRETS_MAX_BODY  # noqa: E402
from .voice import MAX_AUDIO_BYTES as _VOICE_MAX_AUDIO  # noqa: E402

# One clip plus multipart framing.
_VOICE_MAX_BODY = _VOICE_MAX_AUDIO + 64 * 1024

# No /docs, /redoc or /openapi.json: the schema is a map of every
# privileged endpoint and nothing here consumes it.
app = FastAPI(
    title=APP_NAME, version=APP_VERSION, docs_url=None, redoc_url=None, openapi_url=None
)
# Deny-by-default session gate + CSRF origin check + security headers
# (backend/security.py). Every route not on security.PUBLIC_PATHS needs a
# session even if it forgets Depends(require_session). Tests that
# override require_session bypass the gate the same way.
app.add_middleware(
    _security.SecurityMiddleware,
    session_ok=_session_ok,
    cookie_name=SESSION_COOKIE,
    bypass=lambda: require_session in app.dependency_overrides,
    # Role gate: household principals reach only principals.HOUSEHOLD_ROUTES.
    authorize=_session_route_allowed,
    # Open sockets are held to the same, every few seconds.
    holder=_session_holder,
    plain_http=_gate,
    # Same ceiling _parse_chat_post enforces for the biggest legit body.
    max_body=CHAT_MAX_FILES * CHAT_MAX_FILE_BYTES + 1_000_000,
    too_large_detail=f"upload too large (limit {CHAT_MAX_FILE_BYTES // (1024 * 1024)} MB per file)",
    # Voice clips: the 20 MB cap in voice.py only runs after the whole
    # multipart body is on disk, so refuse bigger bodies up front.
    prefix_caps=(("/api/voice/", _VOICE_MAX_BODY), ("/api/secrets", _SECRETS_MAX_BODY)),
)

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"


# ---------- shared <alice-chat> ----------
#
# Micro-frontend migration (Phase 1): mount the shared chat web
# component at /shared/alice-chat/. Falls back silently if the bundle
# dir has been stripped (dev installs that skipped it etc.) so the
# console still boots.
try:
    import sys as _sys
    _REPO_ROOT = Path(__file__).resolve().parents[3]
    if str(_REPO_ROOT) not in _sys.path:
        _sys.path.insert(0, str(_REPO_ROOT))
    from web_components.alice_chat.mount import mount_alice_chat as _mount_alice_chat  # noqa: E402

    _mount_alice_chat(app)
except Exception as _e:  # pragma: no cover — logged, non-fatal
    logging.getLogger(__name__).warning(
        "alice-console: shared <alice-chat> not mounted: %r", _e
    )



# ---------- static ----------
#
# Cache policy (an unversioned alice-chat.js once outlived a deploy on
# Jason's iPhone: no Cache-Control → Safari / Cloudflare heuristic caching):
#   * index.html / login.html — ``no-cache``, and every same-origin
#     ``src=``/``href=`` .js/.css URL in them carries ``?v=<sha256[:12]>``
#     of the file's current bytes (computed at serve time).
#   * a .js/.css request WITH ``?v=`` — ``private, max-age=1y, immutable``
#     (the URL changes whenever the bytes do; ``private`` keeps it out of
#     Cloudflare's edge cache).
#   * the shared ``alice-chat.js`` module is served with its own relative
#     imports versioned the same way (``from "./chat-helpers.js?v=…"``), so
#     a new page never pulls a stale helper module from any cache — the
#     Cloudflare token can't purge, so every URL a new page loads is new.
#   * a .js/.css request WITHOUT ``?v=`` (old pages, marked.min.js) —
#     ``no-cache``: revalidated by ETag on every load, so never stale.

_ALICE_CHAT_PREFIX = "/shared/alice-chat/"
_ASSET_URL_RE = re.compile(r'((?:src|href)=")(/[A-Za-z0-9_./-]+\.(?:js|css))(")')
_ASSET_VERSIONS: dict[tuple[str, int, int], str] = {}


def _asset_path(url: str) -> Path | None:
    """Static asset URL → its file (frontend dir or the shared <alice-chat> bundle)."""
    if url.startswith(_ALICE_CHAT_PREFIX):
        base = Path(__file__).resolve().parents[3] / "web_components" / "alice_chat" / "src"
        rel = url[len(_ALICE_CHAT_PREFIX):]
    else:
        base, rel = FRONTEND_DIR, url.lstrip("/")
    p = (base / rel).resolve()
    if p.is_file() and base.resolve() in p.parents:
        return p
    return None


def asset_version(path: Path) -> str:
    """sha256[:12] of the file's bytes (memoised on mtime + size)."""
    st = path.stat()
    key = (str(path), st.st_mtime_ns, st.st_size)
    v = _ASSET_VERSIONS.get(key)
    if v is None:
        v = hashlib.sha256(path.read_bytes()).hexdigest()[:12]
        _ASSET_VERSIONS[key] = v
    return v


def versioned_html(name: str) -> str:
    """A frontend page with ``?v=<content hash>`` on its .js/.css URLs."""
    html = _parts.page((FRONTEND_DIR / name).read_text(encoding="utf-8"))

    def sub(m: re.Match) -> str:
        p = _asset_path(m.group(2))
        return m.group(0) if p is None else f"{m.group(1)}{m.group(2)}?v={asset_version(p)}{m.group(3)}"

    return _ASSET_URL_RE.sub(sub, html)


_JS_IMPORT_RE = re.compile(r'(\bfrom\s*")(\./[A-Za-z0-9_.-]+\.js)(")')
_VERSIONED_MODULES = {_ALICE_CHAT_PREFIX + "alice-chat.js"}


def versioned_module(url: str) -> bytes | None:
    """A shared ES module with ``?v=<content hash>`` on its relative imports."""
    p = _asset_path(url)
    if p is None:
        return None
    src = p.read_text(encoding="utf-8")

    def sub(m: re.Match) -> str:
        dep = (p.parent / m.group(2)).resolve()
        if not dep.is_file() or p.parent not in dep.parents:
            return m.group(0)
        return f"{m.group(1)}{m.group(2)}?v={asset_version(dep)}{m.group(3)}"

    return _JS_IMPORT_RE.sub(sub, src).encode("utf-8")


_NO_CACHE = "no-cache"
_IMMUTABLE = "private, max-age=31536000, immutable"


@app.middleware("http")
async def _asset_cache_headers(request: Request, call_next):
    path = request.url.path
    resp = await call_next(request)
    if "cache-control" not in resp.headers and path.endswith((".js", ".mjs", ".css")):
        versioned = bool(request.query_params.get("v")) and resp.status_code == 200
        resp.headers["Cache-Control"] = _IMMUTABLE if versioned else _NO_CACHE
    return resp


@app.get(_ALICE_CHAT_PREFIX + "alice-chat.js", include_in_schema=False)
async def alice_chat_module(request: Request) -> Response:
    body = versioned_module(_ALICE_CHAT_PREFIX + "alice-chat.js")
    if body is None:
        raise HTTPException(status_code=404)
    versioned = bool(request.query_params.get("v"))
    return Response(
        content=body, media_type="application/javascript",
        headers={"Cache-Control": _IMMUTABLE if versioned else _NO_CACHE,
                 "ETag": '"' + hashlib.sha256(body).hexdigest()[:32] + '"'},
    )


# Ahead of the /shared/alice-chat static mount (registered earlier), so
# this route — not StaticFiles — answers for the bundle's entry module.
app.router.routes.insert(0, app.router.routes.pop())


def _app_page(session: str | None) -> Response:
    """The app, and whose sign-in it is: what the browser still has of somebody else's goes first
    (frontend/app.js)."""
    who = (_session_payload(session) or {}).get("p", "")
    html = versioned_html("index.html").replace("<html ", f'<html data-person="{who}" ', 1)
    return HTMLResponse(html, headers={"Cache-Control": _NO_CACHE})


@app.get("/", include_in_schema=False)
async def index(
    m: str = "",
    session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
) -> Response:
    # If no session cookie, redirect to /login so Jason lands on the
    # form; the SPA otherwise 401s every /api call and shows nothing.
    if not _session_ok(session):
        if _first_run.state(AUTH_FILE) != "done":      # nobody yet, or a reset code is waiting
            return RedirectResponse(url="/welcome", status_code=302)
        # ``?m=<row>``: a tapped alert; the sign-in comes back to that message.
        back = f"?next=/%3Fm%3D{m}%23chat" if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", m) else ""
        return RedirectResponse(url=f"/login{back}", status_code=302)
    return _app_page(session)


@app.get("/review/{slug}", include_in_schema=False)
async def review_page(
    slug: str,
    session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
) -> Response:
    """The app, opened on one review page (frontend/review.js). Signed out:
    the login page, which comes back here."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", slug):
        raise HTTPException(status_code=404, detail="not found")
    if not _session_ok(session):
        return RedirectResponse(url=f"/login?next=/review/{slug}", status_code=302,
                                headers={"Cache-Control": "no-store"})
    return _app_page(session)


@app.get("/login", include_in_schema=False)
async def login_form() -> Response:
    html = versioned_html("login.html")
    if passkey_only():
        html = html.replace('<body class="login-page">', '<body class="login-page" data-passkey-only="1">', 1)
    return HTMLResponse(html, headers={"Cache-Control": _NO_CACHE})


app_mount_static = StaticFiles(directory=FRONTEND_DIR)


@app.get("/app.js", include_in_schema=False)
async def app_js() -> Response:
    return FileResponse(FRONTEND_DIR / "app.js", media_type="application/javascript")


@app.get("/nav.js", include_in_schema=False)
async def nav_js() -> Response:
    return FileResponse(FRONTEND_DIR / "nav.js", media_type="application/javascript")


@app.get("/review.js", include_in_schema=False)
async def review_js() -> Response:
    return FileResponse(FRONTEND_DIR / "review.js", media_type="application/javascript")


@app.get("/read_aloud.js", include_in_schema=False)
async def read_aloud_js() -> Response:
    return FileResponse(FRONTEND_DIR / "read_aloud.js", media_type="application/javascript")


@app.get("/model_notes.js", include_in_schema=False)
async def model_notes_js() -> Response:
    return FileResponse(FRONTEND_DIR / "model_notes.js", media_type="application/javascript")


@app.get("/in_app.js", include_in_schema=False)
async def in_app_js() -> Response:
    return FileResponse(FRONTEND_DIR / "in_app.js", media_type="application/javascript")


@app.get("/connection.js", include_in_schema=False)
async def connection_js() -> Response:
    return FileResponse(FRONTEND_DIR / "connection.js", media_type="application/javascript")


@app.get("/pi_models_form.js", include_in_schema=False)
async def pi_models_form_js() -> Response:
    return FileResponse(FRONTEND_DIR / "pi_models_form.js", media_type="application/javascript")


@app.get("/voice_config.js", include_in_schema=False)
async def voice_config_js() -> Response:
    return FileResponse(FRONTEND_DIR / "voice_config.js", media_type="application/javascript")


@app.get("/style.css", include_in_schema=False)
async def style_css() -> Response:
    return FileResponse(FRONTEND_DIR / "style.css", media_type="text/css")


@app.get("/favicon.ico", include_in_schema=False)
async def favicon() -> Response:
    p = FRONTEND_DIR / "favicon.ico"
    if p.exists():
        return FileResponse(p)
    return Response(status_code=204)


# Home-screen app (PWA). Public: browsers fetch these before / without a
# console session (security.PUBLIC_PATHS). ``no-cache`` = ETag revalidation,
# so an icon or manifest change shows up on the next launch.
_PWA_FILES = {
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/apple-touch-icon.png": ("icons/apple-touch-icon.png", "image/png"),
    "/icons/icon-192.png": ("icons/icon-192.png", "image/png"),
    "/icons/icon-512.png": ("icons/icon-512.png", "image/png"),
    "/icons/icon-maskable-512.png": ("icons/icon-maskable-512.png", "image/png"),
}


def _pwa_route(rel: str, ctype: str):
    async def serve() -> Response:
        return FileResponse(FRONTEND_DIR / rel, media_type=ctype,
                            headers={"Cache-Control": _NO_CACHE})
    return serve


for _url, (_rel, _ctype) in _PWA_FILES.items():
    app.add_api_route(_url, _pwa_route(_rel, _ctype), methods=["GET"], include_in_schema=False)


# ---------- auth ----------


# Fixed dummy so an unknown username still pays the full scrypt cost.
_DUMMY_AUTH = {
    "salt": "AAAAAAAAAAAAAAAAAAAAAA",
    "hash": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
}


def _principal_for_username(username: str) -> "_principals.Principal | None":
    """Login username → principal: the primary's is ``auth.json``'s
    ``username``; everyone else's is their id."""
    ps = _principals_map()
    prim = _principals.primary(ps)
    try:
        prim_user = str(_load_auth().get("username") or "")
    except Exception:
        prim_user = ""
    if prim_user and hmac.compare_digest(username.encode(), prim_user.encode()):
        return prim
    p = ps.get(username)
    return p if p is not None and not p.primary else None


@app.post("/login")
async def login_post(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
) -> Response:
    if passkey_only():
        raise HTTPException(status_code=403, detail="password sign-in is off: use your passkey")
    # Per-IP and per-attempted-username buckets; no global bucket (a spray
    # from many addresses must not lock everyone out).
    if _parts.home():
        username = _first_run.login_name(username)     # "Carol " is carol, as when it was chosen
    ip = _security.LIMITER.guard(request, global_cap=False)
    ukey = _security.guard_principal(username)
    p = _principal_for_username(username)
    auth: dict[str, Any] | None = None
    if p is not None:
        try:
            auth = _load_auth_for(p)
        except (OSError, ValueError):
            auth = None
    # Always pay the scrypt cost, so a wrong username isn't faster.
    pw_ok = _password_ok(auth or _DUMMY_AUTH, password)
    user_ok = auth is not None and hmac.compare_digest(
        username.encode(), str(auth.get("username") or "").encode()
    )
    if not (user_ok and pw_ok):
        _security.LIMITER.fail(ip, global_cap=False)
        _security.PRINCIPAL_LIMITER.fail(ukey, global_cap=False)
        log.warning("login failed from %s", ip)
        raise HTTPException(status_code=401, detail="bad credentials")
    _security.LIMITER.success(ip)
    _security.PRINCIPAL_LIMITER.success(ukey)
    resp = JSONResponse({"ok": True, "redirect": "/"})
    _issue_session(request, resp, auth, p, auth_at=time.time())
    log.info("login ok: %s (password)", p.id)
    return resp


@app.post("/logout")
async def logout(
    request: Request,
    session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
) -> Response:
    """Ends this session, here and for every copy of its cookie; other devices stay signed in.
    Body (optional): ``{"endpoint"}``, this browser's push subscription. It ends with the
    session: the next one at this browser may be somebody else."""
    s = _session_payload(session)
    resp = JSONResponse({"ok": True})
    if s is not None:
        if endpoint := await _push.endpoint_in(request):
            app.state.push.store.delete_endpoint(str(s.get("u") or ""), endpoint)
        try:
            _ended.end(AUTH_FILE, s, SESSION_TTL_SECONDS)
        except OSError as e:     # the browser forgets it all the same
            log.error("sign-out: the session couldn't be ended (%s)", type(e).__name__)
            resp = JSONResponse({"detail": "Signed out here, but not on the server."}, status_code=500)
    resp.delete_cookie(
        SESSION_COOKIE, path="/", httponly=True, samesite="strict",
        secure=_security.is_https(request),
    )
    return resp


@app.get("/api/me")
async def me(request: Request, session: dict[str, Any] = Depends(require_session)) -> dict[str, Any]:
    p = _session_principal(session)
    return {
        "lan": _security.is_lan_request(request),
        "username": session["u"],
        "principal": p.id,
        "display_name": p.display_name,
        "role": p.role,
        "passkey_only": passkey_only(),
        "exp": session["exp"],
        "app": APP_NAME,
        "version": APP_VERSION,
        "instance": ALICE_CONSOLE_INSTANCE,
        "chat_mode": CHAT_MODE,
        "chat_trace": CHAT_TRACE and p.is_owner,
        # The status site keeps reactions on the default thread only.
        "chat_react": CHAT_MODE != "podman-exec" and not p.chat_thread,
        "avatar_version": _avatar.avatar_version(_sys_ic.modules[__name__], session["u"]),
    }


# ---------- chat ----------
#
# Two modes, selected by ALICE_CONSOLE_CHAT_MODE:
#   - "statussite" (default) → proxy to status-site :8095 (production on
#     aimax1 — single source of truth lives in status-site's .chat.jsonl).
#   - "podman-exec" → shell out to alice-client inside an experimental
#     container, keep a local JSONL log at CHAT_PODMAN_LOG. Used by the
#     Bazzite experimental-alice instance where status-site isn't running.


def _chat_podman_append(row: dict[str, Any]) -> None:
    CHAT_PODMAN_LOG.parent.mkdir(parents=True, exist_ok=True)
    with CHAT_PODMAN_LOG.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _chat_podman_update(row_id: str, **fields: Any) -> dict[str, Any] | None:
    """Rewrite one stored row in place (atomic replace); ``None`` values
    delete the key. Returns the updated row, or None if it's gone
    (rewound / deleted meanwhile)."""
    if not row_id or not CHAT_PODMAN_LOG.exists():
        return None
    lines = CHAT_PODMAN_LOG.read_text(encoding="utf-8").splitlines(keepends=True)
    updated = None
    for i, line in enumerate(lines):
        if row_id not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("id") != row_id:
            continue
        for k, v in fields.items():
            if v is None:
                row.pop(k, None)
            else:
                row[k] = v
        lines[i] = json.dumps(row, ensure_ascii=False) + "\n"
        updated = row
        break
    if updated is None:
        return None
    tmp = CHAT_PODMAN_LOG.with_name(CHAT_PODMAN_LOG.name + ".tmp")
    tmp.write_text("".join(lines), encoding="utf-8")
    os.replace(tmp, CHAT_PODMAN_LOG)
    return updated


def _chat_podman_read(limit: int = 200) -> list[dict[str, Any]]:
    if not CHAT_PODMAN_LOG.exists():
        return []
    rows: list[dict[str, Any]] = []
    with CHAT_PODMAN_LOG.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
    return rows[-limit:]


def _container_attach_path(host_path: str) -> str:
    """Map a staged attachment's host path to its in-container path."""
    if CHAT_ATTACH_CONTAINER_DIR:
        try:
            rel = Path(host_path).relative_to(CHAT_ATTACH_DIR)
        except ValueError:
            return host_path
        return str(Path(CHAT_ATTACH_CONTAINER_DIR) / rel)
    return host_path


# Same wording as status-site's CHAT_VOICE_NOTE (statussite mode puts it
# in the chat surface); podman-exec mode prefixes it to the prompt.
CHAT_VOICE_NOTE = (
    "(Voice message: transcribed from speech, so words may be misheard, and your "
    "reply will be read aloud to him. Don't take a short or garbled voice message "
    "as approval for anything consequential; ask him to confirm.)"
)

# A message left by holding the circle in the phone app. Same wording as status-site's CHAT_NOTE_NOTE.
CHAT_NOTE_NOTE = (
    "(Voice note: {name} held the circle in the app, spoke and let go{when}. {name} isn't waiting for an answer and won't "
    "hear one. Start on whatever there is to do in it. Write back only if there is something to say, short, as text. "
    "Transcribed from speech, so words may be misheard: don't take a short or garbled one as approval for anything "
    "consequential; ask {name} to confirm.)"
)
#: What the app writes in front of it for a console that doesn't know notes (status-site: chat_note).
_NOTE_RE = re.compile(r"^Note(?: \(([^()]{1,80})\))?: ")


def chat_note(text: str) -> tuple[str, str]:
    """(his words, what the app says about them: "said Tue Dec 30, 14:05")."""
    m = _NOTE_RE.match(text)
    return (text[m.end():], m.group(1) or "") if m else (text, "")


def speaker_note(speaker: str | None) -> str:
    """One line for Alice about who spoke a voice message (same wording as
    status-site's ``chat_speaker_note``)."""
    if not speaker:
        return ""
    if speaker == "unknown":
        return ("(Speaker: unrecognized voice. It didn't match anyone enrolled for voice ID, "
                "so it may be someone else in the room. Don't act on anything consequential "
                "from it without confirming.)")
    if speaker == "short":
        return "(Speaker: too short to identify by voice.)"
    if speaker == "multiple":
        return ("(Speakers: more than one voice in this clip, so it's split into lines by voice ID. "
                "A line starting with an enrolled name (\"Jason:\", \"Katie:\") was identified by voice; "
                "\"Name?:\" is probably them, not certain; \"Unrecognized voice:\" matched no one enrolled, "
                "so don't act on anything consequential from it without confirming; \"(overlapping):\" "
                "is two voices at once, words not attributed to anyone; \"Name (overlapping):\" was pulled out of two "
                "voices at once by speech separation, so its words are less reliable.)")
    if speaker.startswith("probably:"):
        name = speaker.split(":", 1)[1].capitalize()
        return (f"(Speaker: probably {name} by voice, but not certain (a short or unclear clip). "
                f"If it matters, check it's {name}.)")
    if speaker.startswith("unconfirmed:"):
        name = speaker.split(":", 1)[1].capitalize()
        return (f"(Speaker: says they're {name}. Unconfirmed voice: not verified by voice ID or "
                "by Jason/Katie, so treat them as an unknown person. Chat freely, but don't act "
                "on anything consequential from them.)")
    return f"(Speaker: {speaker.capitalize()}, identified by voice.)"


MENTIONS_PY = Path(__file__).resolve().parents[3] / "src/core/mentions.py"


SECRET_NET_PY = Path(__file__).resolve().parents[3] / "src/core/secret_net.py"
_SECRET_NET: Any = None


def _secret_net() -> Any:
    """core.secret_net, or None when it is switched off or can't be loaded."""
    global _SECRET_NET
    import importlib.util

    try:
        if _SECRET_NET is None:
            spec = importlib.util.spec_from_file_location("alice_console_secret_net", SECRET_NET_PY)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _SECRET_NET = mod
        return _SECRET_NET if _SECRET_NET.enabled(STATUS_KEY_FILE.parent) else None
    except Exception as e:  # noqa: BLE001: a message must always arrive
        log.error("secret net not there, messages go through unchecked: %s", type(e).__name__)
        return None


def _without_secrets(value: Any) -> Any:
    """What somebody said in private doesn't pass the status site, so it is cut here (calls/kept.py)."""
    net = _secret_net()
    return net.clean(value) if net is not None else value


def _plain_mentions(text: str) -> str:
    """core.mentions.plain_mentions. A host that only has the console's own
    files doesn't have that module; there every ``@`` gets the space."""
    import importlib.util

    if not MENTIONS_PY.is_file():
        return text.replace("@", "@ ")
    spec = importlib.util.spec_from_file_location("alice_console_mentions", MENTIONS_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.plain_mentions(text)


def _podman_prompt(
    text: str, attachments: list[dict[str, Any]] | None, *, voice: bool = False,
    speaker: str | None = None, reply: dict[str, str] | None = None,
    about: dict[str, str] | None = None, spoken_over: dict[str, Any] | None = None,
    secret_note: str = "", note: str | None = None,
) -> str:
    """Prompt for alice-client (sent on stdin): the text, plus — when attachments
    are present — their in-container paths (via CHAT_ATTACH_CONTAINER_DIR)
    as a short reference section so Alice can read them if addressed.
    ``voice``: the text is a speech transcript (see CHAT_VOICE_NOTE)."""
    reply = reply or {}
    notes = "\n".join(n for n in (about_note(about),
                                   reply_note(reply.get("reply_label"), reply.get("reply_quote")),
                                   CHAT_NOTE_NOTE.format(name="Jason", when=f" ({note})" if note else "") if note is not None
                                   else CHAT_VOICE_NOTE if voice else "", speaker_note(speaker),
                                   spoken_over_note(spoken_over), secret_note) if n)
    # The todo, the quoted reply and the file names may be anybody's words.
    notes = _plain_mentions(notes)
    prompt = f"{notes}\n{text}" if notes and text else text
    if attachments:
        vf = _video_frames_mod()
        lines = []
        for a in attachments:
            lines.append(
                f"- {_container_attach_path(a['path'])} "
                f"({a.get('name') or Path(a['path']).name}, {a.get('bytes', 0)} bytes)"
            )
            if a.get("video") is not None and vf is not None:
                lines.extend(vf.describe_for_prompt(a, _container_attach_path))
        suffix = "\n\nAttachments (readable paths, may be empty if not needed):\n" + _plain_mentions("\n".join(lines))
        prompt = (prompt + suffix) if prompt else suffix.lstrip("\n")
    return prompt


def _podman_client_cmd() -> list[str]:
    """argv for one podman-exec chat turn. Carries NO message content:
    the prompt (text + attachment paths) goes to alice-client on stdin
    via ``-p -`` (see _podman_turn), so it never shows up in ``ps`` /
    ``/proc/<pid>/cmdline`` on the host or inside the container.
    Requires an alice-client with the ``prompt-stdin`` feature."""
    return [
        *CONTAINER_CMD,
        "exec",
        "-i",
        "-u",
        CHAT_PODMAN_USER,
        "-e",
        f"ALICE_CLI_SOCKET={CHAT_PODMAN_SOCKET}",
        "-e",
        # Mid-turn steering (jcronq/alice#966): a message sent while a
        # chat turn runs is injected into it instead of queueing.
        "ALICE_CLI_CONVERSATION=alice-console",
        # Owner opt-in: redacted thinking/tool trace (see CHAT_TRACE).
        *(["-e", "ALICE_CLI_TRACE=1"] if CHAT_TRACE else []),
        # Open-mic voice mode (the send's _VOICE_MODE; the turn task
        # inherits the request's context) → Speaking lowers this
        # turn's thinking level. A mode name, never message content.
        *(["-e", f"ALICE_CLI_VOICE_MODE={_VOICE_MODE.get()}"] if _VOICE_MODE.get() in VOICE_MODES else []),
        ALICE_CONTAINER,
        CHAT_PODMAN_CLIENT,
        "--socket",
        CHAT_PODMAN_SOCKET,
        # Raw wire events (one JSON object per line): live drafts,
        # tool steps, per-reply finals. Parsed in _podman_turn.
        "--json",
        "-p",
        "-",
    ]


# ---------- live chat events (podman-exec) ----------
#
# POST /api/chat returns 202 as soon as the user row is stored (a POST
# held open for a whole Alice turn got dropped by iPhone Safari →
# "send failed: Load failed" for messages that had in fact landed). The
# turn runs in a background task that reads ``alice-client --json`` and
# publishes browser events on ``/api/chat/stream``:
#
#   {"type": "chat.turn",  "turn_id", "phase": "start", "since"}
#   {"type": "chat.turn",  "turn_id", "phase": "end", "outcome": "done"|"error"|"lost"}
#   {"type": "chat.step",  "turn_id", "tool": <name>, "phase": "start"|"end"|"progress",
#    "detail"?: <tool status line, e.g. "waiting on ComfyUI · position 7">}
#   {"type": "chat.activity", "turn_id", "state": "thinking"|"writing"}
#   {"type": "chat.draft", "turn_id", "reply_index", "text"}   # whole text so far
#   {"type": "chat.draft_cancel", "turn_id", "reply_index"}
#   {"type": "chat.looking", "turn_id", "on"}   # conversation mode only: a tool has begun since her last words
#   {"type": "chat.message", "row": {..., "turn_id", "reply_index"}}  # final, stored
#   {"type": "chat.trace", "turn_id", "step": {id, kind, ...}}   # CHAT_TRACE only
#
# Metadata only: tool *names* and an activity word, never tool inputs,
# prompts or thinking text — unless CHAT_TRACE is on, in which case
# ``chat.trace`` carries the daemon's redacted thinking / tool-call steps
# and the turn's final trace is stored as a ``variant: "trace"`` row. A client that misses events (dropped SSE)
# re-syncs from the snapshot sent on reconnect (open drafts, working
# state + start time) and the ``GET /api/chat`` poll.
#
# No timeout anywhere on this path. Partial reply text is never thrown
# away: a draft still open when the turn ends (error, lost connection)
# is stored as a ``partial`` row in place of the bubble.


class _ChatHub:
    """In-process fan-out of chat events to SSE subscribers."""

    def __init__(self) -> None:
        self._subs: set[asyncio.Queue] = set()
        self.drafts: dict[str, dict[str, Any]] = {}
        self.active_turns: set[str] = set()
        # run id -> epoch seconds the console started that send's
        # alice-client (covers a message queued behind another turn).
        self.runs: dict[str, float] = {}
        self.activity: str | None = None
        self.step: str | None = None
        self.detail: str | None = None
        # turn_id -> live trace row (CHAT_TRACE only), steps upserted by id.
        self.traces: dict[str, dict[str, Any]] = {}

    def trace_row(self, turn_id: str | None) -> dict[str, Any] | None:
        return self.traces.get(str(turn_id or ""))

    def begin_run(self, run_id: str, since: float) -> None:
        self.runs[run_id] = since

    def end_run(self, run_id: str) -> None:
        self.runs.pop(run_id, None)
        if not self.runs and not self.active_turns:
            self.activity = None
            self.step = None
            self.detail = None

    def open_drafts(self, turn_id: str | None) -> list[dict[str, Any]]:
        return [d for d in self.drafts.values() if d.get("turn_id") == turn_id]

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=1024)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)

    def snapshot(self) -> dict[str, Any]:
        working = bool(self.active_turns or self.runs)
        snap: dict[str, Any] = {
            "type": "snapshot",
            "drafts": list(self.drafts.values()),
            "working": working,
        }
        if self.traces:
            snap["traces"] = [_trace_public(t) for t in self.traces.values()]
        if working:
            if self.runs:
                snap["since"] = min(self.runs.values())
            if self.activity:
                snap["activity"] = self.activity
            if self.step:
                snap["step"] = self.step
            if self.detail:
                snap["detail"] = self.detail
        return snap

    def publish(self, ev: dict[str, Any]) -> None:
        t = ev.get("type")
        key = f"{ev.get('turn_id')}:{ev.get('reply_index')}"
        if t == "chat.draft":
            self.drafts[key] = ev
        elif t == "chat.draft_cancel":
            self.drafts.pop(key, None)
        elif t == "chat.message":
            row = ev.get("row") or {}
            self.drafts.pop(f"{row.get('turn_id')}:{row.get('reply_index')}", None)
        elif t == "chat.activity":
            self.activity = ev.get("state")
            if self.activity == "thinking":
                self.step = None
                self.detail = None
        elif t == "chat.step":
            live = ev.get("phase") in ("start", "progress")
            self.step = ev.get("tool") if live else None
            self.detail = ev.get("detail") if live and ev.get("phase") == "progress" else None
            self.activity = None
        elif t == "chat.trace":
            tid = str(ev.get("turn_id") or "")
            step = ev.get("step") or {}
            tr = self.traces.setdefault(tid, _new_trace_row(tid))
            if step.get("id") is not None:
                _window_put(tr["_steps"], step["id"], step)
        elif t == "chat.turn":
            tid = str(ev.get("turn_id") or "")
            if ev.get("phase") == "start":
                self.active_turns.add(tid)
            else:
                self.active_turns.discard(tid)
                self.activity = None
                self.step = None
                self.detail = None
                # The final trace row was stored by the turn task first.
                self.traces.pop(tid, None)
                # Open drafts were persisted as partial rows by the turn
                # task before this event; nothing is lost by dropping them.
                for k in [k for k, d in self.drafts.items() if d.get("turn_id") == ev.get("turn_id")]:
                    self.drafts.pop(k, None)
        for q in list(self._subs):
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:
                # Slow consumer: it re-syncs via snapshot + poll.
                pass


def _window_put(steps: dict[Any, Any], sid: Any, step: dict[str, Any]) -> None:
    """Upsert ``step``; keep only the NEWEST ``CHAT_TRACE_MAX_STEPS``.
    Same sliding window as the daemon (drafts.TRACE_MAX_STEPS): a cap that
    kept the first N froze the live block on long turns."""
    if sid not in steps:
        while steps and len(steps) >= CHAT_TRACE_MAX_STEPS:
            steps.pop(next(iter(steps)))
    steps[sid] = step


def _new_trace_row(turn_id: str) -> dict[str, Any]:
    return {
        "id": f"trace:{turn_id}",
        "from": "alice",
        "variant": "trace",
        "turn_id": turn_id,
        "at": _now_iso(),
        "_steps": {},
    }


def _trace_public(tr: dict[str, Any]) -> dict[str, Any]:
    """Wire/storage shape of a hub trace row (ordered ``steps`` list)."""
    out = {k: v for k, v in tr.items() if not k.startswith("_")}
    out["steps"] = list(tr.get("_steps", {}).values())
    return out


_TRACE_STEP_KINDS = ("thinking", "tool")
_TRACE_STEP_STATES = ("running", "done", "error")


def _clean_trace_step(step: Any) -> dict[str, Any] | None:
    """Allowlist + cap one daemon trace step. None if malformed."""
    if not isinstance(step, dict) or step.get("kind") not in _TRACE_STEP_KINDS:
        return None
    sid = str(step.get("id") or "")[:80]
    if not sid:
        return None
    out: dict[str, Any] = {"id": sid, "kind": step["kind"]}
    state = step.get("state")
    out["state"] = state if state in _TRACE_STEP_STATES else "done"
    for k in ("started", "ended"):
        v = step.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = float(v)
    for k, cap in CHAT_TRACE_FIELD_CAPS.items():
        v = step.get(k)
        if v is None:
            continue
        v = str(v)
        out[k] = v if len(v) <= cap else v[:cap] + "\n… [truncated]"
    return out


def _trace_append(row: dict[str, Any]) -> None:
    """Append a finished turn's trace to the sidecar; keep the newest
    CHAT_TRACE_KEEP turns."""
    CHAT_TRACE_LOG.parent.mkdir(parents=True, exist_ok=True)
    with CHAT_TRACE_LOG.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    try:
        lines = CHAT_TRACE_LOG.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    if len(lines) > CHAT_TRACE_KEEP * 1.2:
        tmp = CHAT_TRACE_LOG.with_name(CHAT_TRACE_LOG.name + ".tmp")
        tmp.write_text("\n".join(lines[-CHAT_TRACE_KEEP:]) + "\n", encoding="utf-8")
        tmp.replace(CHAT_TRACE_LOG)


def _trace_read() -> dict[str, dict[str, Any]]:
    """turn_id -> stored trace row (newest wins)."""
    out: dict[str, dict[str, Any]] = {}
    if not CHAT_TRACE_LOG.exists():
        return out
    with CHAT_TRACE_LOG.open("r", encoding="utf-8") as fh:
        for line in fh:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("turn_id"):
                out[str(row["turn_id"])] = row
    return out


def _merge_traces(msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Insert each stored trace row just before the first message of its
    turn. A trace whose turn has no row left in this window (rewound
    away, or paged out) is not shown."""
    traces = _trace_read()
    if not traces:
        return msgs
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for m in msgs:
        tid = str(m.get("turn_id") or "")
        if tid and tid not in seen and tid in traces:
            seen.add(tid)
            out.append(traces[tid])
        out.append(m)
    return out


def _store_trace(st: "_TurnState", outcome: str) -> None:
    """Persist the turn's trace (if any) and publish it as a final row,
    which replaces the live block in place (same ``trace:<turn>`` id)."""
    tr = _CHAT_HUB.trace_row(st.turn_id)
    if not tr or not tr.get("_steps"):
        return
    row = _trace_public(tr)
    starts = [s["started"] for s in row["steps"] if isinstance(s.get("started"), float)]
    now = time.time()
    row["ended_at"] = _now_iso()
    if starts:
        row["duration_s"] = round(max(0.0, now - min(starts)), 1)
    row["outcome"] = outcome
    for s in row["steps"]:
        if s.get("state") == "running":
            s["state"] = "done" if s.get("kind") == "thinking" else "interrupted"
    _trace_append(row)
    _CHAT_HUB.publish({"type": "chat.message", "row": row})


# ---------- statussite-mode trace (status-chat surface turns) ----------


def _status_trace_fold(rows: list[dict[str, Any]], turns: dict[str, dict[str, Any]]) -> set[str]:
    """Fold ``.chat-trace.jsonl`` rows into ``turns`` (in place); returns
    the turn ids touched. Mirrors status_site.chat_trace.fold."""
    touched: set[str] = set()
    for r in rows:
        if not isinstance(r, dict) or not r.get("turn_id"):
            continue
        tid = str(r["turn_id"])[:80]
        touched.add(tid)
        t = turns.setdefault(tid, {
            "turn_id": tid, "at": str(r.get("at") or ""), "message_at": "",
            "steps": {}, "done": False, "outcome": None, "ended_at": None,
        })
        kind = r.get("kind")
        if kind == "begin":
            t["at"] = str(r.get("at") or t["at"])
            t["message_at"] = str(r.get("message_at") or "")
        elif kind == "step":
            step = r.get("step")
            if isinstance(step, dict) and step.get("id"):
                _window_put(t["steps"], str(step["id"]), dict(step))
        elif kind == "append":
            step = t["steps"].get(str(r.get("id")))
            if step is not None:
                text = str(step.get("text") or "") + str(r.get("text") or "")
                cap = CHAT_TRACE_FIELD_CAPS["text"] * 2
                step["text"] = text[:cap] if len(text) > cap else text
        elif kind == "end":
            t["done"] = True
            t["outcome"] = str(r.get("outcome") or "ok")
            t["ended_at"] = r.get("at")
    return touched


# Folded ``.chat-trace.jsonl`` turns, kept across calls: the sidecar is
# MBs and GET /api/chat used to re-read + re-fold all of it per request.
# Appends fold in only the new bytes; a new inode / shrink / in-place
# rewrite re-folds from scratch.
_STATUS_TRACE_CACHE: dict[str, Any] = {}


def _status_trace_read(path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Folded turns (shared: callers must not mutate them)."""
    path = path or CHAT_STATUS_TRACE_LOG
    c = _STATUS_TRACE_CACHE
    try:
        st = path.stat()
    except OSError:
        c.clear()
        return {}
    sig = (str(path), st.st_ino)
    if c.get("sig") == sig and c.get("size") == st.st_size and c.get("mtime") == st.st_mtime_ns:
        return c["turns"]
    grown = c.get("sig") == sig and st.st_size > c.get("size", 0) and st.st_size >= c.get("offset", 0)
    turns: dict[str, dict[str, Any]] = c["turns"] if grown else {}
    offset = c.get("offset", 0) if grown else 0
    try:
        with path.open("rb") as f:
            f.seek(offset)
            blob = f.read()
    except OSError:
        c.clear()
        return {}
    end = blob.rfind(b"\n") + 1  # complete lines only
    text = blob[:end].decode("utf-8", errors="replace")
    _status_trace_fold([_json_or_none(ln) for ln in text.splitlines()], turns)
    c.update(sig=sig, size=st.st_size, mtime=st.st_mtime_ns, offset=offset + end, turns=turns)
    return turns


def _json_or_none(line: str) -> Any:
    try:
        return json.loads(line)
    except ValueError:
        return None


def _status_trace_finished(t: dict[str, Any], now: float | None = None) -> bool:
    if t.get("done"):
        return True
    now = time.time() if now is None else now
    stamps = [s.get("ended") or s.get("started") for s in t["steps"].values()]
    stamps = [x for x in stamps if isinstance(x, (int, float))]
    began = _parse_iso_ts(t.get("at"))
    last = max(stamps + ([began] if began is not None else []), default=None)
    return last is not None and now - last > CHAT_STATUS_TRACE_STALE_S


def _parse_iso_ts(s: Any) -> float | None:
    """The console runs on Python 3.10, whose ``fromisoformat`` takes neither ``Z`` nor an
    offset without a colon. His messages are stamped ``-0500``, Alice's ``-05:00``."""
    text = re.sub(r"([+-]\d\d)(\d\d)$", r"\1:\2", re.sub(r"Z$", "+00:00", str(s)))
    try:
        return datetime.fromisoformat(text).timestamp()
    except (ValueError, OverflowError):
        return None


def _status_trace_steps(t: dict[str, Any]) -> list[dict[str, Any]]:
    return [c for c in (_clean_trace_step(s) for s in t["steps"].values()) if c is not None]


def _status_trace_row(t: dict[str, Any], now: float | None = None) -> dict[str, Any]:
    """Final ``variant: "trace"`` row (same shape as podman-mode's stored
    rows) plus ``after_at`` — the Chat-tab message the turn answered,
    which the component anchors the block under."""
    steps = _status_trace_steps(t)
    outcome = t.get("outcome") or ("interrupted" if not t.get("done") else "ok")
    for s in steps:
        if s.get("state") == "running":
            s["state"] = "done" if s.get("kind") == "thinking" else "interrupted"
    row: dict[str, Any] = {
        "id": f"trace:{t['turn_id']}",
        "from": "alice",
        "variant": "trace",
        "turn_id": t["turn_id"],
        "at": t.get("at") or "",
        "after_at": t.get("message_at") or "",
        "steps": steps,
        "outcome": outcome,
    }
    if t.get("ended_at"):
        row["ended_at"] = t["ended_at"]
    starts = [s["started"] for s in steps if isinstance(s.get("started"), float)]
    ends = [s.get("ended") or s.get("started") for s in steps]
    ends = [x for x in ends if isinstance(x, float)]
    end_ts = _parse_iso_ts(t.get("ended_at")) or (max(ends) if ends else None)
    if starts and end_ts is not None:
        row["duration_s"] = round(max(0.0, end_ts - min(starts)), 1)
    return row


def _merge_status_traces(msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Insert each finished trace right below the Chat-tab message its
    turn answered. A trace whose message isn't in this window (rewound
    away, deleted, paged out) is not shown — it never floats."""
    turns = _status_trace_read()
    if not turns:
        return msgs
    now = time.time()
    by_msg: dict[str, list[dict[str, Any]]] = {}
    for t in turns.values():
        if t.get("message_at") and t["steps"] and _status_trace_finished(t, now):
            by_msg.setdefault(t["message_at"], []).append(_status_trace_row(t, now))
    if not by_msg:
        return msgs
    out: list[dict[str, Any]] = []
    for m in msgs:
        out.append(m)
        if str(m.get("from") or "").lower() in ("jason", "user"):
            out.extend(by_msg.pop(str(m.get("at") or ""), ()))
    return out


class _StatusTraceTail:
    """Tails ``.chat-trace.jsonl`` for one SSE connection and turns new
    rows into the podman-mode wire events: ``chat.trace`` per changed
    step of a running turn, then one final ``chat.message`` trace row
    when the turn ends. Survives the daemon's atomic compaction (new
    inode → re-fold, re-emit only what changed)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.inode: int | None = None
        self.offset = 0
        self.partial = b""
        self.turns: dict[str, dict[str, Any]] = {}
        self.sent: dict[str, dict[str, Any]] = {}   # tid -> {sid: cleaned step}
        self.finals: set[str] = set()
        self.primed = False

    def poll(self, now: float | None = None) -> list[dict[str, Any]]:
        now = time.time() if now is None else now
        try:
            st = self.path.stat()
        except OSError:
            self.primed = True  # no file yet: every turn from now on is new
            return []
        touched: set[str] = set()
        if st.st_ino != self.inode or st.st_size < self.offset:
            self.inode, self.offset, self.partial = st.st_ino, 0, b""
            self.turns = {}
            touched = None  # type: ignore[assignment]  # everything
        if st.st_size > self.offset:
            try:
                with self.path.open("rb") as fh:
                    fh.seek(self.offset)
                    chunk = fh.read(st.st_size - self.offset)
            except OSError:
                return []
            self.offset += len(chunk)
            data = self.partial + chunk
            lines = data.split(b"\n")
            self.partial = lines.pop()
            rows = [_json_or_none(ln.decode("utf-8", "replace")) for ln in lines if ln.strip()]
            t2 = _status_trace_fold(rows, self.turns)
            if touched is not None:
                touched |= t2
        ids = list(self.turns) if touched is None else list(touched)
        # Live turns also need a re-check for staleness.
        ids += [tid for tid in self.turns if tid not in self.finals and tid not in ids]
        events: list[dict[str, Any]] = []
        for tid in ids:
            t = self.turns.get(tid)
            if t is None or tid in self.finals:
                continue
            if _status_trace_finished(t, now):
                self.finals.add(tid)
                self.sent.pop(tid, None)
                if self.primed and t["steps"]:
                    events.append({"type": "chat.message", "row": _status_trace_row(t, now)})
                continue
            sent = self.sent.setdefault(tid, {})
            for step in _status_trace_steps(t):
                if sent.get(step["id"]) != step:
                    sent[step["id"]] = step
                    events.append({
                        "type": "chat.trace", "turn_id": tid,
                        "after_at": t.get("message_at") or "", "step": step,
                    })
        self.primed = True
        return events


def _sse_frame(ev: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode()


_CHAT_HUB = _ChatHub()
_CHAT_TASKS: set[asyncio.Task] = set()
# Jason's rows waiting behind a running turn (ids). The stored row carries
# ``queued: true`` (survives a browser reload); this set says the wait is
# still live, so a console restart (which ends every send) never leaves a
# bubble stuck on "Queued".
_QUEUED_ROWS: set[str] = set()
# Live podman-exec sends by Jason's row id (for /api/chat/cancel-queued).
_LIVE_SENDS: dict[str, "_TurnState"] = {}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _store_alice_row(text: str, **extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": uuid.uuid4().hex,
        "from": "alice",
        "text": text,
        "at": _now_iso(),
        "source": "podman-exec",
        # Every podman-exec Alice row comes out of one of his turns (there is
        # no unprompted feed here): voice modes read replies aloud, never
        # ``kind: "status"`` posts.
        "kind": "reply",
    }
    row.update({k: v for k, v in extra.items() if v is not None})
    _chat_podman_append(row)
    _CHAT_HUB.publish({"type": "chat.message", "row": row})
    return row


class _TurnState:
    def __init__(self) -> None:
        self.turn_id: str | None = None
        self.replies = 0
        self.chunks: list[str] = []
        self.error: str | None = None
        self.steered = False
        self.queued = False  # daemon diverted it into the running turn
        self.user_row_id: str | None = None  # Jason's stored row for this send
        self.prompt: str = ""  # exactly what alice-client sent (retract key)
        self.retracted = False  # taken back while queued (Edit): no reply
        self.done = False  # saw the daemon's "done" (vs. connection lost)


# The Jason row Alice's running turn last took in (its own message, or one
# steered into it). Reply rows carry it as ``in_reply_to_id`` so voice modes
# know which of his messages a reply answers (a superseded one's answer is
# never read aloud). One daemon turn at a time per console conversation.
_LAST_INGESTED_ROW: str | None = None


def _handle_client_event(ev: dict[str, Any], st: _TurnState) -> None:
    """Map one alice-client wire event to stored rows / browser events."""
    t = ev.get("type")
    tid = ev.get("turn_id") or st.turn_id
    global _LAST_INGESTED_ROW
    if t == "turn_start":
        # A queued message that rolled over into its own turn: read now.
        _set_row_queued(st, False)
        _LAST_INGESTED_ROW = st.user_row_id or _LAST_INGESTED_ROW
        st.turn_id = ev.get("turn_id") or st.turn_id
        _CHAT_HUB.publish({
            "type": "chat.turn", "turn_id": st.turn_id, "phase": "start", "since": time.time(),
        })
    elif t == "activity":
        # Metadata only ("thinking" / "writing") — never thinking text.
        state = ev.get("state")
        if state in ("thinking", "writing"):
            _CHAT_HUB.publish({"type": "chat.activity", "turn_id": tid, "state": state})
    elif t == "done":
        st.done = True
    elif t == "draft":
        st.turn_id = st.turn_id or ev.get("turn_id")
        _CHAT_HUB.publish({
            "type": "chat.draft", "turn_id": tid,
            "reply_index": ev.get("reply_index"), "text": str(ev.get("text") or ""),
        })
    elif t == "draft_cancel":
        _CHAT_HUB.publish({
            "type": "chat.draft_cancel", "turn_id": tid, "reply_index": ev.get("reply_index"),
        })
    elif t == "reply":
        st.replies += 1
        # ``_imported`` = Alice's attachments, already copied into
        # CHAT_ATTACH_DIR by _podman_turn (see _import_reply_attachments).
        atts = ev.get("_imported") or None
        _store_alice_row(
            str(ev.get("text") or ""), turn_id=tid, reply_index=ev.get("reply_index"),
            attachments=atts, files=[a["name"] for a in atts] if atts else None,
            in_reply_to_id=_LAST_INGESTED_ROW,
        )
    elif t == "chunk":
        # Daemons without ``reply`` events: the joined chunks are the reply.
        if not st.replies:
            st.chunks.append(str(ev.get("text") or ""))
    elif t in ("tool_call_start", "tool_call_end"):
        name = ev.get("name")
        _CHAT_HUB.publish({
            "type": "chat.step", "turn_id": tid,
            "tool": str(name)[:64] if name else None,
            "phase": "start" if t == "tool_call_start" else "end",
        })
        if t == "tool_call_start" and _VOICE_MODE.get() == "conversation" and not str(name).endswith("send_message"):
            _CHAT_HUB.publish({"type": "chat.looking", "turn_id": tid, "on": True})     # until her next words
    elif t == "tool_progress":
        # Metadata only: tool name + the tool's own short status line.
        name = ev.get("name")
        detail = " ".join(str(ev.get("message") or "").split())[:120]
        _CHAT_HUB.publish({
            "type": "chat.step", "turn_id": tid,
            "tool": str(name)[:64] if name else None,
            "phase": "progress", "detail": detail or None,
        })
    elif t == "trace":
        # Owner opt-in only (CHAT_TRACE): a redacted thinking / tool step.
        # Without the knob a stray trace event is dropped like the
        # lifecycle ``thinking_chunk`` / ``tool_use`` events are.
        if CHAT_TRACE and tid:
            step = _clean_trace_step(ev.get("step"))
            if step is not None:
                _CHAT_HUB.publish({"type": "chat.trace", "turn_id": tid, "step": step})
    elif t == "queued":
        # This message was diverted into Alice's running turn; Jason's own
        # bubble shows "Queued" until ``steered`` (delivered at her next
        # step) or ``turn_start`` (it became the next turn).
        if not st.queued:
            st.queued = True
            _set_row_queued(st, True)
    elif t == "retracted":
        # Jason took this queued message back (Edit) before Alice saw it.
        st.retracted = True
        _QUEUED_ROWS.discard(st.user_row_id or "")
    elif t == "steered":
        st.steered = True
        _set_row_queued(st, False)
        _LAST_INGESTED_ROW = st.user_row_id or _LAST_INGESTED_ROW
    elif t == "error":
        st.error = str(ev.get("message") or "unspecified")[:500]


def _set_row_queued(st: _TurnState, on: bool) -> None:
    """Flip ``queued`` on this send's stored row and push the row so the
    bubble switches in place (same ``client_id`` key)."""
    rid = st.user_row_id
    if not rid or on == (rid in _QUEUED_ROWS):
        return
    if on:
        _QUEUED_ROWS.add(rid)
    else:
        _QUEUED_ROWS.discard(rid)
    try:
        row = _chat_podman_update(rid, queued=True if on else None)
    except OSError:
        log.warning("could not update queued state of a chat row", exc_info=True)
        return
    if row is not None:
        _CHAT_HUB.publish({"type": "chat.message", "row": row})


def _live_queued(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``queued`` only while that send is really still waiting. Also drops
    the old "↪ Delivered — queued" notice bubbles stored before Jason's
    own bubble carried the state."""
    out = []
    for r in rows:
        if r.get("variant") == "notice" and str(r.get("text") or "").startswith("↪ Delivered"):
            continue
        if r.get("queued") and r.get("id") not in _QUEUED_ROWS:
            r = {k: v for k, v in r.items() if k != "queued"}
        out.append(r)
    return out


# Alice's outbound files: the daemon's ``reply`` event names durable
# in-container copies (speaking ``<outbox>/chat/``). Copy each out into
# CHAT_ATTACH_DIR so the reply row serves it like an upload.
_REPLY_ATTACH_CP_TIMEOUT_S = 120


async def _copy_out_of_container(src: str, dest: Path) -> bool:
    """``<runtime> cp <container>:<src> <dest>`` — or a plain copy when
    ``src`` is under the CHAT_ATTACH_DIR mount."""
    if CHAT_ATTACH_CONTAINER_DIR:
        try:
            rel = Path(src).relative_to(CHAT_ATTACH_CONTAINER_DIR)
        except ValueError:
            rel = None
        if rel is not None and ".." not in rel.parts:
            host = CHAT_ATTACH_DIR / rel
            if host.is_file():
                await asyncio.to_thread(shutil.copyfile, host, dest)
                return True
    proc = await asyncio.create_subprocess_exec(
        *CONTAINER_CMD, "cp", f"{ALICE_CONTAINER}:{src}", str(dest),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, err = await asyncio.wait_for(proc.communicate(), timeout=_REPLY_ATTACH_CP_TIMEOUT_S)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        log.warning("reply attachment copy timed out")
        return False
    if proc.returncode != 0:
        log.warning("reply attachment copy failed: %s", err.decode("utf-8", "replace")[-200:])
        return False
    return dest.is_file()


async def _import_reply_attachments(items: Any) -> list[dict[str, Any]]:
    """Copy Alice's reply attachments into CHAT_ATTACH_DIR.

    Returns attachment entries in the same shape as Jason's uploads
    (``name, path, bytes, content_type, url`` + ``video`` / ``poster_url``)
    so <alice-chat> renders them with the same code. A file that can't
    be copied (gone, too big) is skipped — the text reply still lands.
    """
    if not isinstance(items, list):
        return []
    CHAT_ATTACH_DIR.mkdir(parents=True, exist_ok=True, mode=0o755)
    out: list[dict[str, Any]] = []
    for it in items[:CHAT_MAX_FILES]:
        if not isinstance(it, dict) or not isinstance(it.get("path"), str):
            continue
        src = it["path"]
        name = _safe_filename(str(it.get("name") or Path(src).name))
        dest = CHAT_ATTACH_DIR / f"{_ulid_ish()}-{name}"
        try:
            ok = await _copy_out_of_container(src, dest)
        except OSError as e:
            log.warning("reply attachment copy failed: %s", e)
            ok = False
        if not ok:
            continue
        size = dest.stat().st_size
        if size > CHAT_MAX_FILE_BYTES:
            log.warning("reply attachment over the size limit; skipped")
            with contextlib.suppress(OSError):
                dest.unlink()
            continue
        with contextlib.suppress(OSError):
            os.chmod(dest, 0o644)
        ctype = it.get("content_type") or mimetypes.guess_type(name)[0] or "application/octet-stream"
        att: dict[str, Any] = {
            "name": name,
            "path": str(dest),
            "bytes": size,
            "content_type": ctype,
            "url": _CHAT_ATTACHMENT_PROXY_PREFIX + dest.name,
        }
        staged = [{"name": name, "path": str(dest), "content_type": ctype}]
        await asyncio.to_thread(_annotate_podman_videos, staged)
        if staged[0].get("video") is not None:
            att["video"] = staged[0]["video"]
            frames = att["video"].get("frames") or []
            if frames:
                att["poster_url"] = _CHAT_ATTACHMENT_PROXY_PREFIX + Path(frames[0]["path"]).name
        out.append(att)
    return out


async def _podman_turn(prompt: str, user_row_id: str | None = None) -> None:
    """Run one ``alice-client --json -p -`` and store its reply rows.

    The prompt is written to the client's stdin, then stdin is closed
    (EOF ends the prompt) — it is never passed in argv.

    Runs until alice-client exits — no deadline. The daemon ends the
    turn (``done``) or the socket closes (daemon/container died): the
    latter is reported as a lost connection. Either way any reply text
    that already streamed is kept (stored as a ``partial`` row).
    """
    st = _TurnState()
    st.user_row_id = user_row_id
    st.prompt = prompt
    if user_row_id:
        _LIVE_SENDS[user_row_id] = st
    run_id = uuid.uuid4().hex
    _CHAT_HUB.begin_run(run_id, time.time())
    try:
        proc = await asyncio.create_subprocess_exec(
            *_podman_client_cmd(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=16 * 1024 * 1024,
        )
    except BaseException:
        _CHAT_HUB.end_run(run_id)
        raise
    try:
        proc.stdin.write(prompt.encode("utf-8"))
        await proc.stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        # Client died before reading; its exit code/stderr is reported below.
        pass
    finally:
        proc.stdin.close()
    stderr_task = asyncio.ensure_future(proc.stderr.read())
    try:
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            raw = line.decode("utf-8", errors="replace")
            try:
                ev = json.loads(raw)
            except ValueError:
                ev = None
            if isinstance(ev, dict):
                if ev.get("type") == "reply" and ev.get("attachments"):
                    ev["_imported"] = await _import_reply_attachments(ev["attachments"])
                _handle_client_event(ev, st)
            elif raw.strip():
                # Not the JSON wire (e.g. a client without --json):
                # plain stdout is the reply text.
                _handle_client_event({"type": "chunk", "text": raw}, st)
        await proc.wait()
        try:
            err = (await asyncio.wait_for(stderr_task, timeout=5)).decode("utf-8", "replace").strip()
        except (asyncio.TimeoutError, Exception):  # noqa: BLE001
            err = ""
        _finish_turn(st, proc.returncode, err)
    finally:
        _CHAT_HUB.end_run(run_id)
        if user_row_id and _LIVE_SENDS.get(user_row_id) is st:
            _LIVE_SENDS.pop(user_row_id, None)
        if proc.returncode is None:
            # The console itself is going down mid-turn: leave the daemon's
            # turn alone, just stop reading.
            with contextlib.suppress(ProcessLookupError):
                proc.kill()


def _keep_partial_drafts(st: _TurnState) -> int:
    """Store every still-open draft of this turn as a ``partial`` row (it
    replaces the bubble in place, keyed by turn_id + reply_index)."""
    kept = 0
    for d in sorted(_CHAT_HUB.open_drafts(st.turn_id), key=lambda d: d.get("reply_index") or 0):
        text = str(d.get("text") or "").strip()
        if not text:
            continue
        _store_alice_row(
            text, turn_id=st.turn_id, reply_index=d.get("reply_index"), partial=True,
        )
        kept += 1
    return kept


def _finish_turn(st: _TurnState, returncode: int | None, err: str) -> None:
    if st.retracted:
        # Taken back before delivery: no reply, no "empty response" row.
        with contextlib.suppress(Exception):
            _set_row_queued(st, False)
        return
    lost = not st.done and not st.steered
    outcome = "lost" if lost else ("error" if st.error else "done")
    # Never leave the bubble on "Queued" once this send is over.
    with contextlib.suppress(Exception):
        _set_row_queued(st, False)
    try:
        kept = _keep_partial_drafts(st)
        if st.replies or kept:
            pass
        else:
            text = "".join(st.chunks).strip()
            if text:
                _store_alice_row(text, turn_id=st.turn_id)
            elif lost or st.error:
                pass  # notice below
            elif st.steered:
                pass  # delivered into the running turn: its reply answers it
            elif returncode:
                _store_alice_row(
                    f"[alice-client: {err[-500:] or f'exited {returncode}'}]", error=True
                )
            else:
                _store_alice_row("[alice returned empty response]", turn_id=st.turn_id)
        if lost:
            detail = f" ({err[-200:]})" if err else ""
            _store_alice_row(
                "[connection to Alice lost before her turn finished"
                + (" — the partial reply above is kept" if kept else "")
                + f"]{detail}",
                error=True, turn_id=st.turn_id, lost=True,
            )
        elif st.error:
            _store_alice_row(f"[alice error: {st.error}]", error=True, turn_id=st.turn_id)
        with contextlib.suppress(Exception):
            _store_trace(st, outcome)
    finally:
        if _VOICE_MODE.get() == "conversation":
            _CHAT_HUB.publish({"type": "chat.looking", "turn_id": st.turn_id, "on": False})
        _CHAT_HUB.publish({
            "type": "chat.turn", "turn_id": st.turn_id, "phase": "end", "outcome": outcome,
        })


async def _podman_turn_task(prompt: str, user_row_id: str | None = None) -> None:
    global _CHAT_INFLIGHT
    _CHAT_INFLIGHT += 1
    try:
        await _podman_turn(prompt, user_row_id)
    except Exception as e:  # noqa: BLE001
        log.exception("podman chat turn failed")
        with contextlib.suppress(Exception):
            _store_alice_row(f"[alice-console: chat turn failed ({type(e).__name__})]", error=True)
    finally:
        _CHAT_INFLIGHT -= 1


def _start_podman_turn(prompt: str, user_row_id: str | None = None) -> asyncio.Task:
    task = asyncio.create_task(_podman_turn_task(prompt, user_row_id), name="podman-chat-turn")
    _CHAT_TASKS.add(task)
    task.add_done_callback(_CHAT_TASKS.discard)
    return task


def _ulid_ish() -> str:
    """Lex-sortable, millisecond-precision id for attachment filenames.

    Not a real ULID (no Crockford base32), but good enough: 13 timestamp
    chars + 6 hex chars of randomness. Beats a bare uuid because the
    staged files sort chronologically on disk.
    """
    return f"{int(time.time() * 1000):013d}-{secrets.token_hex(3)}"


def _safe_filename(raw: str) -> str:
    """Sanitize a client-supplied filename for disk storage.

    Strips path separators, control characters and leading dots; caps
    length; falls back to ``attachment`` on empty/suspicious input.
    """
    name = Path(raw or "").name  # drop any directory component
    name = re.sub(r"[\x00-\x1f\x7f]", "", name)
    name = name.lstrip(".") or "attachment"
    if len(name) > 160:
        stem, _, ext = name.rpartition(".")
        if stem and len(ext) <= 16:
            name = stem[: 160 - len(ext) - 1] + "." + ext
        else:
            name = name[:160]
    return name


def _chat_mime(name: str, declared: str | None) -> str | None:
    """The allowed MIME type for an upload, or ``None`` if not allowed.

    Accepts the browser's declared type or, failing that, the type the
    filename implies — iOS / desktop browsers often declare
    ``application/octet-stream`` (or nothing) for archives and HEIC.
    """
    ctype = (declared or "").split(";")[0].strip().lower()
    guess, enc = mimetypes.guess_type(name)
    if guess is None and enc in ("gzip", "x-gzip"):  # bare .gz is an "encoding"
        guess = "application/gzip"
    # The stored name keeps its extension, and status-site serves by
    # extension: ``x.html`` declared ``image/png`` would be stored as
    # HTML. Serving neutralises it anyway; refuse it up front too (an
    # explicitly allowed active type, e.g. SVG, still goes through and is
    # served as a download).
    if guess and _is_active_type(guess) and guess not in CHAT_MIME_ALLOW:
        return None
    if not CHAT_MIME_ALLOW or ctype in CHAT_MIME_ALLOW:
        return ctype or guess or "application/octet-stream"
    if guess and guess in CHAT_MIME_ALLOW:
        return guess
    return None


def _too_big_detail(name: str) -> str:
    return f"{name} is over the {CHAT_MAX_FILE_BYTES // (1024 * 1024)} MB limit"


_STAGE_CHUNK = 1024 * 1024


def _video_frames_mod() -> Any:
    """The shared frame extractor (web_components/alice_chat/video_frames.py),
    or ``None`` if the bundle isn't importable."""
    try:
        from web_components.alice_chat import video_frames

        return video_frames
    except Exception:  # pragma: no cover — bundle stripped
        return None


async def _stage_chat_attachments(
    uploads: list[UploadFile],
) -> list[dict[str, Any]]:
    """Copy uploads to ``CHAT_ATTACH_DIR`` in 1 MB chunks, validating each.

    Starlette has already spooled each part to a temp file, so nothing
    here holds a whole file in memory. Returns ``[{name, path, bytes,
    content_type}]``. Validates every file before writing any; on error
    removes whatever was staged. Raises HTTPException on client errors.
    """
    if not uploads:
        return []
    if len(uploads) > CHAT_MAX_FILES:
        raise HTTPException(
            status_code=413, detail=f"at most {CHAT_MAX_FILES} attachments"
        )
    checked: list[tuple[UploadFile, str, str]] = []
    for up in uploads:
        name = _safe_filename(up.filename or "attachment")
        ctype = _chat_mime(name, up.content_type)
        if ctype is None:
            raise HTTPException(
                status_code=415,
                detail=f"{name}: file type not allowed ({up.content_type or 'unknown'})",
            )
        size = getattr(up, "size", None)
        if size is not None and size > CHAT_MAX_FILE_BYTES:
            raise HTTPException(status_code=413, detail=_too_big_detail(name))
        checked.append((up, name, ctype))
    # 0o755: in podman-exec mode the container's alice user (another uid)
    # reads these through the bind mount (the PR #948 lesson).
    CHAT_ATTACH_DIR.mkdir(parents=True, exist_ok=True, mode=0o755)
    staged: list[dict[str, Any]] = []
    try:
        for up, name, ctype in checked:
            path = CHAT_ATTACH_DIR / f"{_ulid_ish()}-{name}"
            n = 0
            with open(path, "wb") as out:
                staged.append(
                    {"name": name, "path": str(path), "bytes": 0, "content_type": ctype}
                )
                while True:
                    chunk = await up.read(_STAGE_CHUNK)
                    if not chunk:
                        break
                    n += len(chunk)
                    if n > CHAT_MAX_FILE_BYTES:
                        raise HTTPException(status_code=413, detail=_too_big_detail(name))
                    out.write(chunk)
            staged[-1]["bytes"] = n
    except BaseException:
        _discard_staged(staged)
        raise
    return staged


def _discard_staged(staged: list[dict[str, Any]]) -> None:
    for f in staged:
        with contextlib.suppress(OSError):
            Path(f["path"]).unlink()


def _annotate_podman_videos(staged: list[dict[str, Any]]) -> None:
    """podman-exec mode: extract frames next to each staged video with the
    host's ffmpeg (Alice's container has none). Frames land in
    ``CHAT_ATTACH_DIR`` so the container sees them via the same mount."""
    vf = _video_frames_mod()
    for f in staged:
        if vf is None or not vf.is_video(f["name"], f.get("content_type")):
            continue
        f["video"] = vf.process_video(f["path"])


# The quoted reply's snippet + "Alice, 9:48 PM" label, from the same POST
# (a ContextVar so _parse_chat_post's return shape stays put).
_REPLY_META: contextvars.ContextVar[dict[str, str]] = contextvars.ContextVar("reply_meta", default={})
#: <alice-chat>'s open-mic voice mode for this send (set by _parse_chat_post):
#: Speaking lowers its thinking level for these turns. Typed chat and
#: push-to-talk carry none.
_VOICE_MODE: contextvars.ContextVar[str | None] = contextvars.ContextVar("voice_mode", default=None)
VOICE_MODES = ("conversation", "table", "fireside")


def _voice_mode(raw: Any) -> str | None:
    """The client's open-mic mode, None without one. A mode this version doesn't
    know (a page still open from another version) counts as ``fireside``, where
    others are in the room: dropping it would pass the words off as the owner's
    own message."""
    v = str(raw or "").strip().lower()
    return None if not v else v if v in VOICE_MODES else "fireside"


# Left by holding the circle in the phone app: nobody waits for an answer.
_IS_NOTE: contextvars.ContextVar[bool] = contextvars.ContextVar("is_note", default=False)

# Conversation mode: he spoke while she was thinking or answering. What of his
# words is unanswered, and what he had heard of her answer ("" = nothing).
_SPOKEN_OVER: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("spoken_over", default=None)


def _spoken_over(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    before = raw.get("before")
    heard = raw.get("heard")
    return {"before": [str(x)[:8000] for x in (before if isinstance(before, list) else [])[:20]],
            **({"heard": heard[-2000:]} if isinstance(heard, str) else {})}


def spoken_over_note(d: dict[str, Any] | None) -> str:
    """podman-exec prompt line (the status site writes its own into the surface)."""
    out = []
    if d and "heard" in d:
        out.append(f'(He spoke while you were answering. All that was heard of your answer: "{d["heard"]}")'
                   if d["heard"] else "(He spoke before anything of your answer was heard.)")
    if d and d["before"]:
        out.append("(He said this just before, and you haven't answered it yet. Give one answer to all of it: "
                   + " / ".join(f'"{x}"' for x in d["before"]) + ")")
    return "\n".join(out)


# Conversation mode: one message stitched from several clips →
# ``[{token, inherit?}]`` (speaker.chat_voice_multi). Same ContextVar trick.
_VOICE_TOKENS: contextvars.ContextVar[list[dict[str, Any]]] = contextvars.ContextVar("voice_tokens", default=[])


def _voice_tokens(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    out = []
    for t in (raw if isinstance(raw, list) else [])[:8]:
        if isinstance(t, dict) and isinstance(t.get("token"), str):
            inh = t.get("inherit")
            out.append({"token": t["token"][:64], "inherit": str(inh)[:80] if inh else None})
    return out


def _reply_meta(quote: Any, label: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    q = " ".join(str(quote or "").split())[:200]
    lab = " ".join(str(label or "").split())[:60]
    if q:
        out["reply_quote"] = q
        if lab:
            out["reply_label"] = lab
    return out


# "Ask Alice about this todo": the browser sends only ``about: {kind, id,
# title}``; the item itself is looked up server-side in the sender's own
# Tasks list (backend/nav.py::resolve_about) — so a household member can't
# reference an item she can't see, and Speaking gets the status site's
# title + full text, not whatever the browser claimed.
_ABOUT_REQ: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar("about_req", default=None)
_ABOUT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
ABOUT_GONE_NOTE = "(Not on the to-do list right now: done, snoozed, or the list is unavailable.)"


def _about_req(raw: Any) -> dict[str, str] | None:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else None
        except ValueError:
            return None
    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("kind") or "").strip().lower()
    iid = str(raw.get("id") or "").strip()
    if kind not in ("ask", "woy", "task") or not _ABOUT_ID_RE.match(iid):
        return None
    return {"kind": kind, "id": iid, "title": " ".join(str(raw.get("title") or "").split())[:200]}


async def _resolve_about(s: dict[str, Any] | None,
                         principal: "_principals.Principal | None") -> dict[str, str] | None:
    """The request's ``about`` → ``{kind: ask|task, id, title, excerpt, text}``.

    Not on the sender's list: the owner keeps the reference (he sees every
    item; it was done/snoozed meanwhile, or this host has no Tasks list),
    marked as gone; anyone else loses it (can't be verified as theirs)."""
    req = _ABOUT_REQ.get()
    if not req:
        return None
    item = await _NAV_ROUTER.about_item(s or {}, req["kind"], req["id"])
    if item:
        return item
    if principal is not None and not principal.is_owner:
        log.info("chat about: %s:%s not on %s's list; reference dropped", req["kind"], req["id"], principal.id)
        return None
    return {"kind": "ask" if req["kind"] == "ask" else "task", "id": req["id"],
            "title": req["title"] or req["id"], "excerpt": "", "text": ABOUT_GONE_NOTE}


def about_row(about: dict[str, str] | None) -> dict[str, str] | None:
    """The stored-row / bubble-chip shape (no full text)."""
    if not about:
        return None
    out = {k: about[k] for k in ("kind", "id", "title")}
    if about.get("excerpt"):
        out["excerpt"] = about["excerpt"]
    return out


def about_note(about: dict[str, str] | None) -> str:
    """podman-exec prompt line (the status site writes its own into the surface)."""
    if not about:
        return ""
    body = " ".join(str(about.get("text") or about.get("excerpt") or "").split())[:1500]
    return f"(Asking about todo {about['id']}: {about['title']}" + (f" — {body}" if body else "") + ")"


def reply_note(label: str | None, quote: str | None) -> str:
    """(Replying to Alice, 9:48 PM: "…") — what the message answers."""
    if not quote:
        return ""
    q = " ".join(str(quote).split())[:200]
    return f'(Replying to {label}: "{q}")' if label else f'(Replying to: "{q}")'


async def _parse_chat_post(
    request: Request,
) -> tuple[str, list[dict[str, Any]], str | None, str | None, bool, str | None]:
    """Normalize JSON-and-multipart POST bodies into
    ``(text, files, reply_to, client_id, voice, voice_token)``.

    ``voice_token``: /api/voice/transcribe's single-use handle on its
    speaker-ID verdict for the clip (backend/speaker.py).

    ``voice`` is ``input == "voice"``: <alice-chat> voice mode marks
    transcribed messages so Speaking knows they may be misheard.

    Multipart form shape: ``text`` field + repeated ``attachments`` file
    parts. JSON shape: ``{text, reply_to?, client_id?}`` (no attachments).
    ``client_id`` is the <alice-chat> echo identity (alice#968), stored on
    the row so the optimistic bubble and the persisted row reconcile by
    id, not text; capped at 64 chars.
    """
    ctype = (request.headers.get("content-type") or "").lower()
    if ctype.startswith("multipart/"):
        # Refuse an oversized body before spooling a byte of it.
        try:
            declared = int(request.headers.get("content-length") or 0)
        except ValueError:
            declared = 0
        if declared > CHAT_MAX_FILES * CHAT_MAX_FILE_BYTES + 1_000_000:
            raise HTTPException(
                status_code=413,
                detail=f"upload too large (limit {CHAT_MAX_FILE_BYTES // (1024 * 1024)} MB per file)",
            )
        form = await request.form(max_files=CHAT_MAX_FILES + 1)
        text = str(form.get("text") or "").strip()
        reply_to = str(form.get("reply_to") or "").strip() or None
        client_id = str(form.get("client_id") or "").strip()[:64] or None
        # Duck-type: fastapi.UploadFile ≠ starlette.UploadFile at
        # runtime (FastAPI 0.100+ wraps the starlette type), so
        # ``isinstance`` on the fastapi alias skips real uploads.
        _REPLY_META.set(_reply_meta(form.get("reply_quote"), form.get("reply_label")))
        _ABOUT_REQ.set(_about_req(form.get("about")))
        _VOICE_MODE.set(_voice_mode(form.get("voice_mode")))
        _VOICE_TOKENS.set(_voice_tokens(form.get("voice_tokens")))
        uploads = [
            v
            for v in form.getlist("attachments")
            if hasattr(v, "read") and getattr(v, "filename", None)
        ]
        files = await _stage_chat_attachments(uploads)
        return (text, files, reply_to, client_id, str(form.get("input") or "") == "voice",
                str(form.get("voice_token") or "")[:64] or None)
    body = await request.json()
    _REPLY_META.set(_reply_meta(body.get("reply_quote"), body.get("reply_label")))
    _ABOUT_REQ.set(_about_req(body.get("about")))
    _VOICE_MODE.set(_voice_mode(body.get("voice_mode")))
    _VOICE_TOKENS.set(_voice_tokens(body.get("voice_tokens")))
    _SPOKEN_OVER.set(_spoken_over(body.get("spoken_over")))
    _IS_NOTE.set(body.get("input") == "voice" and body.get("note") is True)
    text = (body.get("text") or "").strip()
    reply_to = (body.get("reply_to") or "").strip() or None
    client_id = str(body.get("client_id") or "").strip()[:64] or None
    return (text, [], reply_to, client_id, body.get("input") == "voice",
            str(body.get("voice_token") or "")[:64] or None)


def _chat_ts(row: dict[str, Any]) -> float | None:
    at = row.get("at")
    return float(at) if isinstance(at, (int, float)) else _parse_iso_ts(at)


def _sort_messages_chrono(msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Chronological (oldest-first). status-site already emits in order,
    but an upstream pagination tweak that reversed the slice would
    silently reorder the thread — cheap belt-and-braces so the UI's
    append-only render stays correct. A row without a readable time stays
    behind the one it followed: moving all of them to the end once put
    everything he had said below everything she had."""
    out, last = [], float("-inf")
    for m in msgs or []:
        ts = _chat_ts(m)
        last = last if ts is None else ts
        out.append((last, m))
    out.sort(key=lambda x: x[0])
    return [m for _, m in out]


# status-site returns attachment ``url`` fields like ``/chat-upload/<date>/<file>``,
# which only resolves when the browser is talking to status-site directly;
# in alice-console it's not, so a bare proxy of that URL 404s after a
# hard refresh. Rewrite each attachment ``url`` to our own session-gated
# proxy route so images survive a hard reload. In podman-exec mode the
# attachments live under ``CHAT_ATTACH_DIR`` and are derived locally (no
# upstream to rewrite); we attach a ``url`` to each attachment entry so
# the same frontend render path works for both backends.
_CHAT_UPLOAD_PREFIX = "/chat-upload/"
_CHAT_ATTACHMENT_PROXY_PREFIX = "/api/chat/attachments/"


def _rewrite_statussite_attachment_urls(
    msgs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    for m in msgs:
        if not isinstance(m, dict):
            continue
        for att in m.get("attachments") or []:
            if not isinstance(att, dict):
                continue
            for field_ in ("url", "poster_url"):
                url = att.get(field_)
                if isinstance(url, str) and url.startswith(_CHAT_UPLOAD_PREFIX):
                    att[field_] = _CHAT_ATTACHMENT_PROXY_PREFIX + url[len(_CHAT_UPLOAD_PREFIX):]
    return msgs


def _podman_attachment_stored_name(att: dict[str, Any]) -> str | None:
    """Return the on-disk basename of a podman-mode attachment, if any.

    ``path`` points at ``CHAT_ATTACH_DIR/<ulid>-<name>``; we expose the
    basename so the client can hit ``/api/chat/attachments/<basename>``
    without leaking the full host path. Falls back to ``name`` when the
    stored path is missing (older rows written before this fix).
    """
    raw = att.get("path") or ""
    if raw:
        try:
            p = Path(raw)
        except (TypeError, ValueError):
            return None
        return p.name
    name = att.get("name")
    if isinstance(name, str) and name:
        return name
    return None


def _decorate_podman_attachments(
    msgs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Attach ``url`` + ``content_type`` to every podman-mode attachment.

    Covers both freshly-written rows (handled on write) and history rows
    persisted before this fix landed (no ``url`` on disk). Mutates in
    place and returns ``msgs`` for chainability.
    """
    for m in msgs:
        if not isinstance(m, dict):
            continue
        for att in m.get("attachments") or []:
            if not isinstance(att, dict):
                continue
            if not att.get("url"):
                basename = _podman_attachment_stored_name(att)
                if basename:
                    att["url"] = _CHAT_ATTACHMENT_PROXY_PREFIX + basename
            if not att.get("content_type"):
                guess, _ = mimetypes.guess_type(att.get("name") or att.get("url") or "")
                if guess:
                    att["content_type"] = guess
    return msgs


# Identical history GETs in flight share one upstream request: every open
# tab / component polling at once used to fan out into ~8 identical
# status-site fetches in the same millisecond.
_HISTORY_INFLIGHT: dict[tuple, asyncio.Future] = {}


async def _statussite_history(params: dict[str, Any]) -> dict[str, Any]:
    key = tuple(sorted(params.items()))
    fut = _HISTORY_INFLIGHT.get(key)
    if fut is not None:
        return await asyncio.shield(fut)
    fut = asyncio.get_running_loop().create_future()
    _HISTORY_INFLIGHT[key] = fut
    try:
        c = await _chat_client()
        r = await c.get("/api/chat", params=params, headers=_reading())
        r.raise_for_status()
        data = r.json()
        fut.set_result(data)
        return data
    except BaseException as e:
        fut.set_exception(e)
        fut.exception()  # retrieved: no "never retrieved" warning when nobody else waits
        raise
    finally:
        _HISTORY_INFLIGHT.pop(key, None)


# ---------- per-principal chat threads ----------
#
# The primary principal (Jason) has the default thread — status-site's
# ``.chat.jsonl``, unchanged. Every other principal has their own
# (``?thread=<id>`` on status-site: ``.chat-<id>.jsonl``), so nobody sees
# anyone else's conversation, and status-site tags the Speaking surface
# with who sent it. Rows in a non-default thread are stored ``from: <id>``;
# <alice-chat> only knows "the local user" (``jason``/``user``) vs Alice,
# so the console maps them to ``user`` on the way out.

_THREAD_UNAVAILABLE = "not available on this account's chat"


def _chat_thread(s: dict[str, Any]) -> str:
    """'' = the default (primary's) thread; else the session principal's own."""
    return _session_principal(s).chat_thread


def _require_default_thread(s: dict[str, Any]) -> None:
    if _chat_thread(s):
        raise HTTPException(status_code=400, detail=_THREAD_UNAVAILABLE)


def _thread_rows_for_client(msgs: list[Any], thread: str) -> list[Any]:
    for m in msgs:
        if isinstance(m, dict) and m.get("from") == thread:
            m["from"] = "user"
    return msgs


def _thread_frame_for_client(frame: bytes, thread: str) -> bytes:
    """One SSE frame from status-site's thread stream, sender mapped."""
    if not frame.startswith(b"data: "):
        return frame
    try:
        ev = json.loads(frame[6:].strip())
    except ValueError:
        return frame
    row = ev.get("row") if isinstance(ev, dict) else None
    if isinstance(row, dict) and row.get("from") == thread:
        row["from"] = "user"
        return b"data: " + json.dumps(ev, ensure_ascii=False).encode() + b"\n\n"
    return frame


@app.get("/api/chat")
async def chat_get(
    request: Request = None,  # type: ignore[assignment]  # None: direct calls (tests)
    _s: dict[str, Any] = Depends(require_session),
    before: str | None = None,
    limit: int | None = None,
) -> Any:
    data = await _chat_get_data(_s, before, limit)
    if _shows_private(request):
        _with_words(_s, data.get("messages") or [])
    if request is None:
        return data
    return _revalidated_json(request, data)


def _revalidated_json(request: Request, data: Any) -> Response:
    """JSON with a body-hash ETag; a matching ``If-None-Match`` gets a
    bodiless 304. Every open console polls history every few seconds
    through the tunnel, and it's almost always unchanged."""
    body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    etag = 'W/"' + hashlib.blake2b(body, digest_size=12).hexdigest() + '"'
    inm = request.headers.get("if-none-match") or ""
    if any(t.strip().removeprefix("W/") == etag[2:] for t in inm.split(",")):
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})
    return Response(
        body,
        media_type="application/json",
        headers={"ETag": etag, "Cache-Control": "no-cache"},
    )


async def _chat_get_data(
    _s: dict[str, Any], before: str | None, limit: int | None
) -> dict[str, Any]:
    thread = _chat_thread(_s)
    if thread:
        if CHAT_MODE == "podman-exec":
            raise HTTPException(status_code=403, detail=_THREAD_UNAVAILABLE + " on this host")
        tparams: dict[str, Any] = {"thread": thread, "limit": limit if limit and limit > 0 else 200}
        if before:
            tparams["before"] = before
        try:
            data = copy.deepcopy(await _statussite_history(tparams))
        except httpx.HTTPError as e:
            return {"messages": [], "error": f"status-site unreachable: {e}"}
        msgs = _sort_messages_chrono(data.get("messages") or [])
        data["messages"] = _thread_rows_for_client(_rewrite_statussite_attachment_urls(msgs), thread)
        return data
    if CHAT_MODE == "podman-exec":
        msgs = _sort_messages_chrono(_chat_podman_read(limit=limit if limit and limit > 0 else 200))
        msgs = _live_queued(_decorate_podman_attachments(msgs))
        if CHAT_TRACE:
            msgs = _merge_traces(msgs)
        return {"messages": _clusters.apply_relabels(msgs)}
    params: dict[str, Any] = {"limit": limit if limit and limit > 0 else 200}
    if before:
        params["before"] = before
    try:
        data = copy.deepcopy(await _statussite_history(params))
    except httpx.HTTPError as e:
        return {"messages": [], "error": f"status-site unreachable: {e}"}
    msgs = _sort_messages_chrono(data.get("messages") or [])
    data["messages"] = _clusters.apply_relabels(_rewrite_statussite_attachment_urls(msgs))
    if CHAT_TRACE:
        with contextlib.suppress(Exception):
            data["messages"] = _merge_status_traces(data["messages"])
    return data


# Match ``<date>/<filename>`` with the same shape status-site enforces on
# its ``/chat-upload/<date>/<file>`` handler — one date segment and one
# filename segment, no traversal, no leading dot on the filename.
_CHAT_ATTACHMENT_DATED_RE = re.compile(
    r"^(?:alice/)?(?P<date>\d{4}-\d{2}-\d{2})/(?P<fname>[^/\x00][^/]*)$"
)
# ``alice/<date>/<file>`` = Alice's own files (status-chat --attach).

# Download button + safe inline serving. Same rules as status-site's
# /chat-upload: ``?download=1`` → attachment under the original name;
# anything a browser could run as script on this origin is always a
# download.
_INLINE_SAFE_PREFIXES = ("image/", "video/", "audio/")
_INLINE_SAFE_TYPES = ("application/pdf", "text/plain")
_STORED_NAME_PREFIX = re.compile(r"^(?:\d{8}-\d{6}-\d+-|\d{13}-[0-9a-f]{6}-|[0-9a-f]{12}-)")


def _inline_safe(ctype: str) -> bool:
    ctype = (ctype or "").split(";")[0].strip().lower()
    if ctype == "image/svg+xml":
        return False
    return ctype.startswith(_INLINE_SAFE_PREFIXES) or ctype in _INLINE_SAFE_TYPES


def _original_filename(stored: str) -> str:
    return _STORED_NAME_PREFIX.sub("", stored, count=1) or stored


# Types a browser would execute or render as a document. Attachments never
# go out with one of these: a same-origin .js would satisfy the console's
# ``script-src 'self'``, an .html would render on our origin.
_ACTIVE_TYPES = {
    "text/html", "application/xhtml+xml", "image/svg+xml", "text/xml", "application/xml",
    "text/javascript", "application/javascript", "application/x-javascript",
    "application/ecmascript", "text/ecmascript", "module", "text/css",
}


def _is_active_type(ctype: str | None) -> bool:
    """A type a browser would run or render as a document. Any XML type
    counts (``*/xml``, ``*+xml``): an XML document can carry XHTML script."""
    base = (ctype or "").split(";")[0].strip().lower()
    return (
        base in _ACTIVE_TYPES
        or "javascript" in base
        or "html" in base
        or base.endswith(("/xml", "+xml"))
    )


def _served_ctype(ctype: str | None) -> str:
    base = (ctype or "").split(";")[0].strip().lower()
    if not base or _is_active_type(base):
        return "application/octet-stream"
    return ctype or "application/octet-stream"


def _content_disposition(download: bool, ctype: str, stored_name: str) -> str:
    from urllib.parse import quote

    kind = "attachment" if download or not _inline_safe(ctype) else "inline"
    name = _original_filename(stored_name)
    ascii_name = re.sub(r"[^A-Za-z0-9._ -]", "_", name) or "download"
    return f"{kind}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name, safe='')}"
# Podman-mode attachments are a flat ``<ulid>-<safe-name>`` in ``CHAT_ATTACH_DIR``.
_CHAT_ATTACHMENT_FLAT_RE = re.compile(r"^(?!\.)[^/\x00]+$")


def _podman_attachment_path(name: str) -> Path | None:
    """Resolve a flat basename inside ``CHAT_ATTACH_DIR`` safely."""
    if not _CHAT_ATTACHMENT_FLAT_RE.match(name):
        return None
    try:
        root = CHAT_ATTACH_DIR.resolve()
    except OSError:
        return None
    try:
        candidate = (root / name).resolve()
        candidate.relative_to(root)
    except (OSError, ValueError):
        return None
    if not candidate.is_file():
        return None
    return candidate


@app.get("/api/chat/attachments/{path:path}")
async def chat_attachment_proxy(
    path: str,
    request: Request,
    download: str | None = None,
    _s: dict[str, Any] = Depends(require_session),
) -> Response:
    """Session-gated route for attachment bytes.

    Two backends:

    * podman-exec — read from ``CHAT_ATTACH_DIR / <flat-basename>``. The
      path is a single segment matching what ``_chat_post`` stored
      into ``user_row['attachments'][i]['url']``.
    * status-site proxy — forward to status-site's
      ``/chat-upload/<date>/<file>?k=<key>`` with the shared key already
      appended, after confirming the caller has a valid alice-console
      session. Same gate as every other chat route.
    """
    if ".." in path.split("/"):
        raise HTTPException(status_code=404, detail="not found")
    want_dl = bool(download) and download != "0"
    thread = _chat_thread(_s)
    if thread:
        # Uploads share one store: a non-default thread may fetch only the
        # files its own messages reference (never Jason's, by guessed name).
        if CHAT_MODE == "podman-exec":
            raise HTTPException(status_code=404, detail="not found")
        try:
            own = await _statussite_history({"thread": thread})
        except httpx.HTTPError:
            raise HTTPException(status_code=502, detail="status-site unreachable")
        own_msgs = _rewrite_statussite_attachment_urls(copy.deepcopy(own.get("messages") or []))
        want = _CHAT_ATTACHMENT_PROXY_PREFIX + path
        refs = {
            a.get(k)
            for msg in own_msgs if isinstance(msg, dict)
            for a in (msg.get("attachments") or []) if isinstance(a, dict)
            for k in ("url", "poster_url")
        }
        if want not in refs:
            raise HTTPException(status_code=404, detail="not found")

    if CHAT_MODE == "podman-exec":
        if "/" in path:
            raise HTTPException(status_code=404, detail="not found")
        fpath = _podman_attachment_path(path)
        if fpath is None:
            raise HTTPException(status_code=404, detail="not found")
        ctype = _served_ctype(mimetypes.guess_type(fpath.name)[0])
        # FileResponse streams and answers Range with 206 — <video> on
        # iOS Safari won't play without it.
        return FileResponse(
            fpath,
            media_type=ctype,
            headers={
                "Content-Disposition": _content_disposition(want_dl, ctype, fpath.name),
                "X-Content-Type-Options": "nosniff",
            },
        )

    m = _CHAT_ATTACHMENT_DATED_RE.match(path)
    # %, ?, #, \ would survive into the status-site URL and be decoded
    # (or re-parsed) there: a double-encoded ``%2e%2e`` is a traversal.
    if not m or m.group("fname").startswith(".") or re.search(r"[%?#\\\x00-\x1f]", path):
        raise HTTPException(status_code=404, detail="not found")
    return await _status_file(request, f"/chat-upload/{path}", m.group("fname"), want_dl)


async def _status_file(request: Request, path: str, fname: str, want_dl: bool = False) -> Response:
    """Stream a key-protected status-site file to a signed-in caller."""
    key = _status_key()
    if not key:
        raise HTTPException(status_code=503, detail="status-site key missing")
    c = await _chat_client()
    # Stream the bytes through and pass Range both ways: videos are big
    # and iOS Safari's <video> only plays sources that answer 206.
    fwd = {"Range": request.headers["range"]} if request.headers.get("range") else {}
    try:
        req = c.build_request("GET", path, params={"k": key}, headers=fwd)
        r = await c.send(req, stream=True)
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail="status-site unreachable") from e
    if r.status_code not in (200, 206):
        code = r.status_code
        await r.aclose()
        if code == 416:
            raise HTTPException(status_code=416, detail="range not satisfiable")
        raise HTTPException(status_code=code, detail="not found")
    headers = {
        k: r.headers[k]
        for k in ("content-length", "content-range", "accept-ranges", "last-modified")
        if k in r.headers
    }
    headers["cache-control"] = "private, max-age=3600"
    ctype = _served_ctype(r.headers.get("content-type"))
    headers["content-disposition"] = _content_disposition(want_dl, ctype, fname)
    headers["x-content-type-options"] = "nosniff"

    async def body():
        # Browsers drop media requests all the time (seeking, preload); a
        # background task doesn't run then, and the connection would leak.
        try:
            async for chunk in r.aiter_raw():
                yield chunk
        finally:
            await r.aclose()

    return StreamingResponse(body(), status_code=r.status_code, media_type=ctype, headers=headers)


# Chat POSTs currently being handled. /healthz exposes it so the deploy
# script only restarts the console when no chat send is in flight (a
# podman-exec send holds its POST open for the whole Alice turn).
_CHAT_INFLIGHT = 0


@app.post("/api/chat")
async def chat_post(
    request: Request, _s: dict[str, Any] = Depends(require_session)
) -> Response:
    global _CHAT_INFLIGHT
    _CHAT_INFLIGHT += 1
    try:
        return await _chat_post(request, _chat_thread(_s), _session_principal(_s), _s)
    finally:
        _CHAT_INFLIGHT -= 1


def _without_private_quote(meta: dict[str, str], person: str, thread: str | None, reply_to: str) -> dict[str, str]:
    """He answers something from a private call: the quote is written down as the marker."""
    if meta.get("reply_quote") and CHAT_MODE == "statussite":
        there = [r.get("text") for r in _last_rows(_chat_log_of(thread)) if r.get("at") == reply_to]
        if (_SAID in there or not there) and _KEPT.quoted(person, meta["reply_quote"]):
            meta["reply_quote"] = _SAID
    return meta


async def _chat_post(
    request: Request, thread: str = "", principal: "_principals.Principal | None" = None,
    session: dict[str, Any] | None = None,
) -> Response:
    if thread and CHAT_MODE == "podman-exec":
        raise HTTPException(status_code=403, detail=_THREAD_UNAVAILABLE + " on this host")
    text, files, reply_to, client_id, voice, voice_token = await _parse_chat_post(request)
    if not text and not files:
        _discard_staged(files)
        raise HTTPException(status_code=400, detail="empty message")
    if thread and reply_to:
        # <alice-chat> labels the local user's bubbles "Jason"; in someone
        # else's thread that would tell Alice the quote was Jason's.
        rm = dict(_REPLY_META.get() or {})
        lab = str(rm.get("reply_label") or "")
        if lab.startswith("Jason") and principal is not None:
            rm["reply_label"] = principal.display_name + lab[len("Jason"):]
            _REPLY_META.set(rm)
    if reply_to and principal is not None and _REPLY_META.get():
        _REPLY_META.set(_without_private_quote(dict(_REPLY_META.get()), principal.id, thread or None, reply_to))
    about = await _resolve_about(session, principal)
    said, note = chat_note(text) if _IS_NOTE.get() else (text, None)
    if not said and not files:
        raise HTTPException(status_code=400, detail="empty message")
    # Who spoke (server's verdict on the transcribed clip), or None when
    # speaker ID is off / it isn't a voice message.
    vtoks = _VOICE_TOKENS.get()
    if vtoks:
        speaker, voice_clip = _speaker.chat_voice_multi(voice, vtoks, said)
    else:
        speaker, voice_clip = _speaker.chat_voice(voice, voice_token, said)

    if CHAT_MODE == "podman-exec":
        # In statussite mode the status site does this, where it writes the row.
        text = said
        secret_note = ""
        if (net := _secret_net()) is not None:
            text = net.clean(text)
            _REPLY_META.set(net.clean(dict(_REPLY_META.get() or {})))
            _SPOKEN_OVER.set(net.clean(_SPOKEN_OVER.get()))
            cut = [f for f in files if await asyncio.to_thread(net.clean_file, Path(f["path"]))]
            for f in cut:
                f["bytes"] = Path(f["path"]).stat().st_size
            if cut or net.MARK in text:
                secret_note = net.note("Jason")
        if client_id:
            # A retried send whose first POST did land (dropped response):
            # don't run the turn twice.
            dup = next(
                (r for r in reversed(_chat_podman_read(limit=500))
                 if r.get("from") == "jason" and r.get("client_id") == client_id),
                None,
            )
            if dup is not None:
                return JSONResponse(
                    {"ok": True, "accepted": True, "duplicate": True,
                     "client_id": client_id, "user": dup},
                    status_code=202,
                )
        now_iso = datetime.now(timezone.utc).isoformat()
        # Frame extraction (ffmpeg) is blocking; keep the event loop free.
        await asyncio.to_thread(_annotate_podman_videos, files)
        attach_meta = []
        for f in files:
            stored_name = Path(f["path"]).name
            att: dict[str, Any] = {
                "name": f["name"],
                "path": f["path"],
                "bytes": f["bytes"],
                "url": _CHAT_ATTACHMENT_PROXY_PREFIX + stored_name,
            }
            ctype = f.get("content_type")
            if ctype:
                att["content_type"] = ctype
            if f.get("video") is not None:
                att["video"] = f["video"]
                frames = f["video"].get("frames") or []
                if frames:
                    att["poster_url"] = _CHAT_ATTACHMENT_PROXY_PREFIX + Path(frames[0]["path"]).name
            attach_meta.append(att)
        user_row = {
            "id": uuid.uuid4().hex,
            "from": "jason",
            "text": text,
            "at": now_iso,
            "source": "alice-console",
            "files": [f["name"] for f in files],
            "attachments": attach_meta,
        }
        if client_id:
            user_row["client_id"] = client_id
        if voice:
            user_row["input"] = "voice"
        if note is not None:
            user_row["note"] = note or True
        if speaker:
            user_row["speaker"] = speaker
        if voice_clip:
            user_row["voice_clip"] = voice_clip
        rmeta = _REPLY_META.get() if reply_to else {}
        if reply_to:
            user_row["reply_to"] = reply_to
            user_row.update(rmeta)
        if about:
            user_row["about"] = about_row(about)
        _chat_podman_append(user_row)
        _start_podman_turn(_podman_prompt(text, attach_meta, voice=voice, speaker=speaker,
                                          reply=rmeta, about=about, spoken_over=_SPOKEN_OVER.get(),
                                          secret_note=secret_note, note=note),
                           user_row["id"])
        # Accepted: replies (and live drafts) arrive on /api/chat/stream
        # and GET /api/chat. Never hold this POST open for the turn.
        return JSONResponse(
            {"ok": True, "accepted": True, "client_id": client_id, "user": user_row},
            status_code=202,
        )

    key = _status_key()
    if not key:
        _discard_staged(files)
        raise HTTPException(status_code=503, detail="status-site key missing")
    c = await _chat_client()
    if files:
        return await _forward_multipart_to_statussite(
            c, key, files, text=text, reply_to=reply_to, client_id=client_id, voice=voice,
            speaker=speaker, voice_clip=voice_clip, voice_mode=_VOICE_MODE.get(), thread=thread,
            about=about,
        )
    # status-site's handle_chat expects the shared key in the BODY
    # (not the ?k= query param — that's for SSE/reads only), plus
    # ``text`` and an optional ``files`` array of ``{name, data (b64)}``.
    payload: dict[str, Any] = {
        "key": key,
        "text": text,
        "source": "alice-console",
    }
    if thread:
        payload["thread"] = thread
    if about:
        payload["about"] = about
    if reply_to:
        payload["reply_to"] = reply_to
        payload.update(_REPLY_META.get())
    if client_id:
        # <alice-chat> echo identity; status-site persists it on the row.
        payload["client_id"] = client_id
    if voice:
        payload["input"] = "voice"
    if note is not None:
        payload["note"] = True           # the text goes as it came: a status site from before this shows "Note: …"
    if speaker:
        payload["speaker"] = speaker
    if voice_clip:
        payload["voice_clip"] = voice_clip
    if _VOICE_MODE.get():
        payload["voice_mode"] = _VOICE_MODE.get()
    if _SPOKEN_OVER.get():
        payload["spoken_over"] = _SPOKEN_OVER.get()
    try:
        r = await c.post("/api/chat", json=payload)
        if _VOICE_MODE.get() == "conversation" and _CALLS is not None:
            _CALLS.tell(op="wake")             # else she looks every few seconds
        return Response(
            content=r.content, status_code=r.status_code, media_type="application/json"
        )
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"status-site: {e}")


async def _forward_multipart_to_statussite(
    c: httpx.AsyncClient,
    key: str,
    files: list[dict[str, Any]],
    *,
    text: str,
    reply_to: str | None,
    client_id: str | None,
    voice: bool = False,
    speaker: str | None = None,
    voice_clip: str | None = None,
    voice_mode: str | None = None,
    thread: str = "",
    about: dict[str, str] | None = None,
) -> Response:
    """Stream staged files to status-site as ``multipart/form-data``.

    httpx reads each file object in chunks, so a 500 MB clip never sits
    in memory. status-site stores it, extracts video frames, writes the
    Speaking surface. The staged copies here are deleted afterwards —
    status-site owns the durable copy (statussite mode only).
    """
    data: dict[str, str] = {"text": text}
    if thread:
        data["thread"] = thread
    if about:
        data["about"] = json.dumps(about)
    if reply_to:
        data["reply_to"] = reply_to
        data.update(_REPLY_META.get())
    if client_id:
        data["client_id"] = client_id
    if voice:
        data["input"] = "voice"
    if speaker:
        data["speaker"] = speaker
    if voice_clip:
        data["voice_clip"] = voice_clip
    if voice_mode:
        data["voice_mode"] = voice_mode
    handles = []
    try:
        parts = []
        for f in files:
            fh = open(f["path"], "rb")
            handles.append(fh)
            parts.append(("attachments", (f["name"], fh, f.get("content_type") or "application/octet-stream")))
        r = await c.post(
            "/api/chat",
            params={"k": key},
            data=data,
            files=parts,
            # Upload + frame extraction on a long clip can take a while.
            timeout=httpx.Timeout(30.0, read=300.0, write=300.0),
        )
        return Response(content=r.content, status_code=r.status_code, media_type="application/json")
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"status-site: {e}")
    finally:
        for fh in handles:
            with contextlib.suppress(OSError):
                fh.close()
        _discard_staged(files)


# ---------- chat rewind / edit / delete ----------
#
# The display log (status-site .chat.jsonl, or CHAT_PODMAN_LOG) is only
# what the browser shows; the model's copy of the conversation is the
# speaking daemon's session inside ALICE_CONTAINER. The daemon's
# loopback-only viewer-chat ingress (/api/viewer-chat/context) mutates
# that session for real; we reach it with ``<runtime> exec`` — the same
# passwordless path the Services tab uses — and then apply the same plan
# to the display log (via status-site, which owns .chat.jsonl, in
# statussite mode). See src/alice_speaking/context_rewind.py.

_DAEMON_CALL_PY = r"""
import json, os, sys, urllib.request, urllib.error
host = os.environ.get("ALICE_VIEWER_CHAT_HOST", "127.0.0.1") or "127.0.0.1"
port = os.environ.get("ALICE_VIEWER_CHAT_PORT", "8181") or "8181"
req = urllib.request.Request(
    "http://%s:%s/api/viewer-chat/context" % (host, port),
    data=sys.stdin.buffer.read(), headers={"Content-Type": "application/json"})
try:
    r = urllib.request.urlopen(req, timeout=90); code, body = r.status, r.read()
except urllib.error.HTTPError as e:
    code, body = e.code, e.read()
except Exception as e:
    code, body = 503, json.dumps({"error": "speaking daemon unreachable (%s)" % type(e).__name__}).encode()
try:
    parsed = json.loads(body or b"{}")
except ValueError:
    parsed = {"error": "bad daemon response"}
sys.stdout.write(json.dumps({"status": code, "body": parsed}))
"""

def _daemon_context_call(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """POST ``payload`` to the speaking daemon's context route inside
    ALICE_CONTAINER (sync; run off the event loop)."""
    if CONTAINER_RUNTIME == "control":
        return _control.context(payload)
    cmd = [
        *CONTAINER_CMD, "exec", "-i", "-u", CHAT_PODMAN_USER, ALICE_CONTAINER,
        "python3", "-c", _DAEMON_CALL_PY,
    ]
    try:
        proc = subprocess.run(
            cmd, input=json.dumps(payload).encode(), capture_output=True, timeout=120
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return 503, {"error": f"container exec failed: {type(e).__name__}"}
    if proc.returncode != 0:
        return 503, {"error": "container exec failed"}
    try:
        out = json.loads(proc.stdout.decode("utf-8", "replace"))
        return int(out["status"]), dict(out["body"])
    except (ValueError, KeyError, TypeError):
        return 502, {"error": "bad daemon response"}


class _StatusSiteDisplay:
    """history_ops display adapter backed by status-site's
    ``/api/chat/history-op`` (status-site owns .chat.jsonl)."""

    def __init__(self, key: str) -> None:
        self._key = key

    def _call(self, body: dict[str, Any]) -> dict[str, Any]:
        from web_components.alice_chat import history_ops

        try:
            r = httpx.post(
                STATUS_SITE_URL.rstrip("/") + "/api/chat/history-op",
                json={"key": self._key, **body},
                timeout=30.0,
            )
        except httpx.HTTPError as e:
            raise history_ops.HistoryOpError(502, f"status-site: {e}") from e
        try:
            data = r.json()
        except ValueError:
            data = {}
        if r.status_code != 200:
            raise history_ops.HistoryOpError(
                r.status_code, str(data.get("error") or f"status-site {r.status_code}")
            )
        return data

    def window(self, target: Any) -> dict[str, Any]:
        return self._call({"op": "window", "target": target})

    def apply(self, **kw: Any) -> dict[str, Any]:
        d = self._call({"op": "apply", **kw})
        return {k: d[k] for k in ("display_rows_before", "display_rows_after") if k in d}

    def restore(self) -> bool:
        return bool(self._call({"op": "restore"}).get("restored"))


_CHAT_MUTATE_LOCK = asyncio.Lock()


@app.post("/api/chat/mutate")
async def chat_mutate(
    request: Request, _s: dict[str, Any] = Depends(require_session)
) -> Response:
    """Rewind / edit / delete a chat message in the display log AND the
    model's real context. Body: ``{action: preview|rewind|edit|delete|
    restore, op?, target: {id?, client_id?, from, at, text?}, text?}``.
    409 while a chat send or Alice turn is in flight."""
    _require_default_thread(_s)
    from web_components.alice_chat import history_ops

    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="bad json")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="expected object")
    target = body.get("target") if isinstance(body.get("target"), dict) else {}
    keys = [str(target.get(k) or "") for k in ("id", "client_id")]
    person = _session_principal(_s).id
    wanted = body.get("op") or "preview" if body.get("action") == "preview" else body.get("action")
    if wanted != "delete" and any(_KEPT.holds(person, k) for k in keys):
        # Its words would go out as something typed, and stand in the chat log.
        raise HTTPException(status_code=409, detail="A message from a private call can't be edited or sent again.")
    if isinstance(body.get("text"), str) and (net := _secret_net()) is not None:
        body["text"] = net.clean(body["text"])
    if body.get("action") != "preview" and _CHAT_INFLIGHT > 0:
        raise HTTPException(
            status_code=409, detail="Alice is mid-turn; try again when she's done"
        )
    if CHAT_MODE == "podman-exec":
        display: Any = history_ops.LocalDisplay(
            CHAT_PODMAN_LOG, CHAT_PODMAN_LOG.with_name(CHAT_PODMAN_LOG.name + ".pre-mutate")
        )
    else:
        key = _status_key()
        if not key:
            raise HTTPException(status_code=503, detail="status-site key missing")
        display = _StatusSiteDisplay(key)
    async with _CHAT_MUTATE_LOCK:
        try:
            result = await asyncio.to_thread(
                history_ops.run,
                display=display,
                body=body,
                call_daemon=_daemon_context_call,
            )
        except history_ops.HistoryOpError as e:
            raise HTTPException(status_code=e.status, detail=e.msg)
    if body.get("action") == "delete":
        for k in keys:
            _KEPT.forget(person, k)
    log.info(
        "chat mutate %s: display %s→%s rows, context %s→%s msgs",
        result.get("action"),
        result.get("display_rows_before"),
        result.get("display_rows_after"),
        result.get("message_count_before"),
        result.get("message_count_after"),
    )
    return JSONResponse(result)


def _chat_podman_remove(row_id: str) -> dict[str, Any] | None:
    """Drop one stored row (atomic replace). Returns it, or None."""
    if not row_id or not CHAT_PODMAN_LOG.exists():
        return None
    lines = CHAT_PODMAN_LOG.read_text(encoding="utf-8").splitlines(keepends=True)
    for i, line in enumerate(lines):
        if row_id not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("id") == row_id:
            del lines[i]
            tmp = CHAT_PODMAN_LOG.with_name(CHAT_PODMAN_LOG.name + ".tmp")
            tmp.write_text("".join(lines), encoding="utf-8")
            os.replace(tmp, CHAT_PODMAN_LOG)
            return row
    return None


def _delivered(detail: str = "Already delivered to Alice") -> JSONResponse:
    return JSONResponse({"detail": detail, "delivered": True}, status_code=409)


@app.post("/api/chat/cancel-queued")
async def chat_cancel_queued(
    request: Request, _s: dict[str, Any] = Depends(require_session)
) -> Response:
    """Take back one of Jason's queued messages (Edit on a queued bubble)
    so it is never delivered while he edits. Body: ``{target: {id?,
    client_id?, at?}}``. Only his own rows. 200 ``{cancelled: true, row}``
    = Alice will never see it and the row is gone from the log; 409
    ``{delivered: true}`` = it reached her first (the component falls back
    to rewind/edit). Never gated on a running turn: a queued message was
    never delivered."""
    _require_default_thread(_s)
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="bad json")
    target = body.get("target") if isinstance(body, dict) else None
    if not isinstance(target, dict):
        raise HTTPException(status_code=400, detail="target must be an object")
    want_id = str(target.get("id") or "")
    want_cid = str(target.get("client_id") or "")
    if CHAT_MODE == "podman-exec":
        row = next(
            (r for r in reversed(_chat_podman_read(limit=500))
             if isinstance(r, dict) and (
                 (want_id and r.get("id") == want_id)
                 or (want_cid and r.get("client_id") == want_cid))),
            None,
        )
        if row is None:
            raise HTTPException(status_code=404, detail="message not found")
        if row.get("from") != "jason":
            raise HTTPException(status_code=403, detail="only your own messages can be taken back")
        rid = str(row.get("id") or "")
        st = _LIVE_SENDS.get(rid)
        if st is None or st.steered or rid not in _QUEUED_ROWS:
            return _delivered()
        status, data = await asyncio.to_thread(
            _daemon_context_call, {"action": "retract_queued", "text": st.prompt}
        )
        if status == 409:
            return _delivered()
        if status != 200:
            raise HTTPException(
                status_code=502 if status < 500 else status,
                detail=str(data.get("error") or f"daemon {status}"),
            )
        st.retracted = True
        _QUEUED_ROWS.discard(rid)
        removed = _chat_podman_remove(rid) or row
        _CHAT_HUB.publish({"type": "chat.removed", "id": rid, "client_id": row.get("client_id")})
        log.info("chat: queued message taken back for editing")
        return JSONResponse({"ok": True, "cancelled": True, "row": removed})
    key = _status_key()
    if not key:
        raise HTTPException(status_code=503, detail="status-site key missing")
    c = await _chat_client()
    try:
        r = await c.post(
            "/api/chat/cancel-queued",
            json={"key": key, "target": {"id": want_id, "client_id": want_cid,
                                         "at": str(target.get("at") or "")}},
        )
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"status-site: {e}")
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code == 409:
        return _delivered()
    if r.status_code != 200:
        raise HTTPException(status_code=r.status_code, detail=str(data.get("error") or f"status-site {r.status_code}"))
    return JSONResponse({"ok": True, "cancelled": True, "row": data.get("row")})


@app.post("/api/chat/send-now")
async def chat_send_now(
    request: Request, _s: dict[str, Any] = Depends(require_session)
) -> Response:
    """"Send now" on one of Jason's queued messages: deliver it into
    Alice's running turn as a mid-turn correction instead of waiting for
    the next turn. Body: ``{target: {id?, client_id?, at?}}``. 202
    ``{requested: true}``; 409 ``{delivered: true}`` when she already has
    it. Never drops the message: with no turn to inject into it stays
    queued and becomes the next turn."""
    _require_default_thread(_s)
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="bad json")
    target = body.get("target") if isinstance(body, dict) else None
    if not isinstance(target, dict):
        raise HTTPException(status_code=400, detail="target must be an object")
    want_id = str(target.get("id") or "")
    want_cid = str(target.get("client_id") or "")
    if CHAT_MODE == "podman-exec":
        # Here a queued message was already diverted into the running
        # turn (daemon ``queued`` event): it reaches Alice at her next
        # step through the mid-turn inbox. Nothing more to do.
        row = next(
            (r for r in reversed(_chat_podman_read(limit=500))
             if isinstance(r, dict) and (
                 (want_id and r.get("id") == want_id)
                 or (want_cid and r.get("client_id") == want_cid))),
            None,
        )
        if row is None:
            raise HTTPException(status_code=404, detail="message not found")
        if str(row.get("id") or "") not in _QUEUED_ROWS:
            return _delivered()
        return JSONResponse({"ok": True, "requested": True, "already": "mid-turn"}, status_code=202)
    key = _status_key()
    if not key:
        raise HTTPException(status_code=503, detail="status-site key missing")
    c = await _chat_client()
    try:
        r = await c.post(
            "/api/chat/send-now",
            json={"key": key, "target": {"id": want_id, "client_id": want_cid,
                                         "at": str(target.get("at") or "")}},
        )
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"status-site: {e}")
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code == 409:
        return _delivered()
    if r.status_code != 200:
        raise HTTPException(status_code=r.status_code, detail=str(data.get("error") or f"status-site {r.status_code}"))
    log.info("chat: send-now requested for a queued message")
    return JSONResponse({"ok": True, "requested": True}, status_code=202)


@app.post("/api/chat/cut")
async def chat_cut(request: Request, _s: dict[str, Any] = Depends(require_session)) -> dict[str, Any]:
    """Conversation mode: he speaks again, so Alice needn't go on with her answer to
    his message ``client_id``. Body: ``{client_id, heard}``; ``heard`` is what he
    has heard of it, and stays in the chat. ``stopped: false``: this host can't end
    a turn (that needs the daemon's half of backend/calls), so the browser just
    doesn't read out what still comes."""
    body = await request.json()
    cid = str(body.get("client_id") or "") if isinstance(body, dict) else ""
    thread = _chat_thread(_s) or None
    if not cid or CHAT_MODE != "statussite" or _CALLS is None:
        return {"ok": True, "stopped": False}
    rows = await asyncio.to_thread(_last_rows, _chat_log_of(thread))
    at = next((str(r.get("at")) for r in reversed(rows)      # their own thread, and their own message
               if r.get("client_id") == cid and r.get("from") != "alice"), None)
    if at is None:
        return {"ok": True, "stopped": False}
    draft = _LIVE.get((thread, at))
    if draft is not None:
        draft.cut(str(body.get("heard") or "")[-8000:])
    return {"ok": True, "stopped": _CALLS.tell(op="cut", at=at)}


@app.post("/api/chat/react")
async def chat_react(
    request: Request, _s: dict[str, Any] = Depends(require_session)
) -> Response:
    """Add / remove an emoji reaction: ``{at, emoji, action}``, stored by the
    status site: its own chat shows the same ones, and it decides which ones
    start a turn."""
    _require_default_thread(_s)
    if CHAT_MODE == "podman-exec":
        raise HTTPException(status_code=501, detail="reactions need the status site")
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="bad json")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="expected object")
    key = _status_key()
    if not key:
        raise HTTPException(status_code=503, detail="status-site key missing")
    c = await _chat_client()
    try:
        r = await c.post("/api/chat/react", json={
            "key": key, **{k: body[k] for k in ("at", "emoji", "action") if k in body}})
        data = r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise HTTPException(status_code=502, detail="status-site unreachable") from e
    if r.status_code != 200:
        raise HTTPException(status_code=r.status_code, detail=str(data.get("error") or "status-site error"))
    return JSONResponse(data)


# Reads stay open for as long as the stream does; a status site that doesn't
# accept the connection must fail, not hang.
_STREAM_TIMEOUT = httpx.Timeout(None, connect=5.0)


def _alice_alive() -> bool | None:
    """Is the speaking daemon's event loop running? None = this host has no
    liveness file to go by."""
    try:
        return time.time() - SPEAKING_ALIVE.stat().st_mtime < SPEAKING_ALIVE_STALE_S
    except OSError:
        return None


def _activity_feed(s: dict[str, Any]) -> Any:
    """This session's live status line (``alice.activity`` events for the
    chat). Only the primary owner, the person Alice's daemon calls "you",
    gets the detailed one; everybody else sees Working / Idle."""
    try:
        from web_components.alice_chat import activity_view

        return activity_view.Feed(
            ALICE_MIND / "inner/state" / activity_view.FILE_NAME,
            detailed=_session_principal(s).primary,
        )
    except ImportError:
        log.warning("activity_view missing; no live status line")
        return None


def _is_activity_frame(frame: bytes) -> bool:
    return frame.startswith(b"data:") and b'"alice.activity"' in frame[:64]


async def _with_link(upstream: Any, activity: Any = None) -> Any:
    """Add ``console.link`` frames to a chat stream for the header mark
    (frontend/connection.js): the first as soon as the chat backend has
    answered, then every ``LINK_EVERY_S``. When the backend drops, a last
    ``chat: false`` tells the browser the console itself is fine, then the
    stream ends and the client reconnects as before.

    ``activity`` (:func:`_activity_feed`) adds the live status line, looked at
    once a second after the backend's first frame (its snapshot stays first).
    Upstream's own activity frames are dropped: this console
    knows who is looking, the status site doesn't."""
    q: asyncio.Queue = asyncio.Queue(maxsize=256)
    done = object()

    async def pump() -> None:
        try:
            async for frame in upstream:
                await q.put(frame)
        except Exception:  # noqa: BLE001 — upstream dropped; client reconnects
            log.debug("chat stream upstream dropped", exc_info=True)
        await q.put(done)

    def link(chat: bool) -> bytes:
        return _sse_frame({"type": "console.link", "chat": chat, "alice": _alice_alive()})

    loop = asyncio.get_running_loop()
    task = asyncio.create_task(pump())
    seen = 0.0     # last upstream frame; 0 = nothing yet
    beat = loop.time() + LINK_EVERY_S
    look = 0.0     # next look at the activity file
    try:
        while True:
            showing = activity is not None and seen
            if showing and loop.time() >= look:
                look = loop.time() + ACTIVITY_POLL_S
                ev = activity.poll()
                if ev is not None:
                    yield _sse_frame(ev)
            due = min(beat, look) if showing else beat
            try:
                item = await asyncio.wait_for(q.get(), timeout=max(0.0, due - loop.time()))
            except asyncio.TimeoutError:
                if loop.time() < beat:
                    continue
                beat = loop.time() + LINK_EVERY_S
                yield link(bool(seen) and loop.time() - seen < LINK_UPSTREAM_STALE_S)
                continue
            if item is done:
                yield link(False)
                return
            if _is_activity_frame(item):
                continue
            yield item
            if not seen:
                beat = loop.time() + LINK_EVERY_S
                yield link(True)
            seen = loop.time()
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
        with contextlib.suppress(Exception):
            await upstream.aclose()


@app.get("/api/chat/stream")
async def chat_stream(
    _s: dict[str, Any] = Depends(require_session),
    request: Request = None,  # type: ignore[assignment]  # None: direct calls (tests)
) -> StreamingResponse:
    """SSE — status-site proxy on production; in podman-exec mode the live
    chat events (drafts, steps, final rows) from :class:`_ChatHub`.

    The component re-fetches /api/chat on ``snapshot`` and keeps a
    belt-and-braces poll, so a dropped stream only loses the live drafts.

    A non-default thread never gets status-site's ``/api/events`` (that
    is Jason's whole status page): only its own thread's chat tail.
    """
    thread, shows = _chat_thread(_s), _shows_private(request)
    if thread:
        if CHAT_MODE == "podman-exec":
            raise HTTPException(status_code=403, detail=_THREAD_UNAVAILABLE + " on this host")
        tkey = _status_key()
        if not tkey:
            raise HTTPException(status_code=503, detail="status-site key missing")

        async def thread_gen():
            buf = b""
            async with httpx.AsyncClient(base_url=STATUS_SITE_URL, timeout=_STREAM_TIMEOUT) as c:
                async with c.stream(
                    "GET", "/api/chat/stream", params={"k": tkey, "thread": thread}
                ) as r:
                    if r.status_code != 200:
                        return
                    async for chunk in r.aiter_bytes():
                        buf += chunk
                        while b"\n\n" in buf:
                            frame, buf = buf.split(b"\n\n", 1)
                            out = _thread_frame_for_client(frame + b"\n\n", thread)
                            yield _frame_with_words(_s, out) if shows else out

        return StreamingResponse(
            _while_signed_in(request, _with_link(_with_drafts(thread_gen(), thread), _activity_feed(_s))),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
        )
    if CHAT_MODE == "podman-exec":

        async def live() -> Any:
            # Snapshot first (open drafts + working flag; the component
            # also refetches history on it), then live chat events, with
            # a comment heartbeat so intermediaries keep the stream open.
            q = _CHAT_HUB.subscribe()
            try:
                yield f"data: {json.dumps(_CHAT_HUB.snapshot())}\n\n".encode()
                while True:
                    try:
                        ev = await asyncio.wait_for(q.get(), timeout=15)
                    except asyncio.TimeoutError:
                        yield b": keepalive\n\n"
                        continue
                    except asyncio.CancelledError:
                        break
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode()
            finally:
                _CHAT_HUB.unsubscribe(q)

        return StreamingResponse(
            _while_signed_in(request, _with_link(live(), _activity_feed(_s))),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
            },
        )

    key = _status_key()
    if not key:
        raise HTTPException(status_code=503, detail="status-site key missing")

    async def gen():
        async with httpx.AsyncClient(
            base_url=STATUS_SITE_URL, timeout=_STREAM_TIMEOUT
        ) as c:
            async with c.stream("GET", "/api/events", params={"k": key}) as r:
                if r.status_code != 200:
                    return
                buf = b""
                async for chunk in r.aiter_bytes():
                    buf += chunk
                    while b"\n\n" in buf:
                        frame, buf = buf.split(b"\n\n", 1)
                        out = _chat_relevant_frame(frame + b"\n\n")
                        if out:
                            yield _frame_with_words(_s, out) if shows else out

    return StreamingResponse(
        _while_signed_in(request, _with_link(
            _with_drafts(_with_status_trace(gen()) if CHAT_TRACE else gen(), None), _activity_feed(_s))),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
        },
    )


# Status-site's /api/events carries the whole dashboard; the chat only
# needs its own section and the non-dashboard events (chat.*, …).
_DASHBOARD_SNAPSHOT_KEYS = ("sections", "todos", "workStatuses", "agentStatus")


def _chat_relevant_frame(frame: bytes) -> bytes | None:
    """One status-site SSE frame as the chat client should see it:
    other sections' ``section.update`` dropped (each one made every
    open chat refetch its whole history, through the tunnel), and the
    snapshot stripped of the dashboard payload. Comments and anything
    unparsable pass through untouched."""
    if not frame.startswith(b"data:"):
        return frame
    try:
        ev = json.loads(frame[5:].strip())
    except ValueError:
        return frame
    if not isinstance(ev, dict):
        return frame
    kind = ev.get("type")
    if kind == "section.update":
        name = str(ev.get("name") or "")
        return frame if name == "chat" or name.startswith("page:chat") else None
    if kind == "snapshot" and any(k in ev for k in _DASHBOARD_SNAPSHOT_KEYS):
        slim = {k: v for k, v in ev.items() if k not in _DASHBOARD_SNAPSHOT_KEYS}
        return b"data: " + json.dumps(slim, ensure_ascii=False).encode() + b"\n\n"
    return frame


async def _with_status_trace(upstream: Any, path: Path | None = None) -> Any:
    """Interleave status-site's SSE with this console's trace events
    (statussite mode + CHAT_TRACE). Upstream bytes are re-framed on SSE
    event boundaries so an injected frame never splits one of theirs."""
    q: asyncio.Queue = asyncio.Queue()
    done = object()

    async def pump() -> None:
        buf = b""
        try:
            async for chunk in upstream:
                buf += chunk
                while b"\n\n" in buf:
                    frame, buf = buf.split(b"\n\n", 1)
                    await q.put(frame + b"\n\n")
        except Exception:  # noqa: BLE001 — upstream dropped; client reconnects
            pass
        finally:
            await q.put(done)

    async def tail() -> None:
        tailer = _StatusTraceTail(path or CHAT_STATUS_TRACE_LOG)
        while True:
            try:
                for ev in tailer.poll():
                    await q.put(_sse_frame(ev))
            except Exception:  # noqa: BLE001
                log.debug("status trace tail failed", exc_info=True)
            await asyncio.sleep(CHAT_STATUS_TRACE_POLL_S)

    tasks = [asyncio.create_task(pump()), asyncio.create_task(tail())]
    try:
        while True:
            item = await q.get()
            if item is done:
                break
            yield item
    finally:
        for t in tasks:
            t.cancel()
        with contextlib.suppress(Exception):
            await upstream.aclose()


# ---------- config editor ----------


@app.get("/api/config")
async def config_list(
    _s: dict[str, Any] = Depends(require_session),
) -> dict[str, Any]:
    names = list(CONFIG_FILES.keys())
    summary = None
    try:
        m = _read_config_file("model.yml")
        summary = _hemisphere_summary(m.get("parsed"))
    except Exception as e:
        summary = {"error": str(e)}
    return {"files": names, "hemispheres": summary}


@app.get("/api/config/{name}")
async def config_get(
    name: str, _s: dict[str, Any] = Depends(require_session)
) -> dict[str, Any]:
    return _read_config_file(name)


@app.post("/api/config/{name}/diff")
async def config_diff(
    name: str,
    request: Request,
    _s: dict[str, Any] = Depends(require_session),
) -> dict[str, Any]:
    body = await request.json()
    proposed = body.get("text") or ""
    current = _read_config_file(name)  # redacted; diff stays redacted too
    err = _validate_proposed(name, _unredact_config_text(name, proposed))
    d = _diff(current["text"], proposed, name)
    return {
        "name": name,
        "diff": d,
        "parse_error": err,
        "changed": d != "",
    }


# Registered below the structured routes (see after
# structured_principals_apply): ``{name}`` also matches "pi-models" /
# "principals", and Starlette picks the first match, so declaring it
# here made every Providers / Principals Apply a 500 (KeyError).
async def config_apply(
    name: str,
    request: Request,
    _s: dict[str, Any] = Depends(require_session),
) -> dict[str, Any]:
    if name not in CONFIG_FILES:
        raise HTTPException(status_code=404, detail=f"unknown config: {name}")
    body = await request.json()
    proposed = _unredact_config_text(name, body.get("text") or "")
    bounce = bool(body.get("bounce", True))
    err = _validate_proposed(name, proposed)
    if err:
        return {"ok": False, "error": err, "stage": "parse"}
    try:
        _write_config(name, proposed)
    except Exception as e:
        return {"ok": False, "error": str(e), "stage": "write"}
    results = []
    if bounce:
        for svc in CONFIG_FILES[name]["services_to_bounce"]:
            results.append(_service_action(svc, "restart"))
    return {"ok": True, "bounced": results}


# ---------- structured config (forms) ----------


@app.get("/api/config/model-yml/structured")
async def structured_model_yml_get(
    _s: dict[str, Any] = Depends(require_session),
) -> dict[str, Any]:
    return _structured_model_yml()


@app.get("/api/model-options")
async def model_options_get(
    backend: str = "",
    current: str = "",
    harness: str = "",
    _s: dict[str, Any] = Depends(require_session),
) -> dict[str, Any]:
    """Dropdown options for a hemisphere card's Model field, keyed by
    the card's selected backend. See :func:`_model_options`."""
    return await _model_options(backend, current, harness)


@app.post("/api/config/model-yml/apply-hemisphere")
async def structured_model_yml_apply(
    request: Request,
    _s: dict[str, Any] = Depends(require_session),
) -> dict[str, Any]:
    body = await request.json()
    hemi = (body.get("hemisphere") or "").strip()
    if not hemi:
        raise HTTPException(status_code=400, detail="hemisphere required")
    patch = body.get("data") or {}
    if not isinstance(patch, dict):
        raise HTTPException(status_code=400, detail="data must be an object")
    return _apply_hemisphere(hemi, patch)


@app.get("/api/config/pi-models/structured")
async def structured_pi_models_get(
    _s: dict[str, Any] = Depends(require_session),
) -> dict[str, Any]:
    return _structured_pi_models()


@app.post("/api/config/pi-models/apply")
async def structured_pi_models_apply(
    request: Request,
    _s: dict[str, Any] = Depends(require_session),
) -> dict[str, Any]:
    body = await request.json()
    return _apply_pi_models(body)


@app.get("/api/config/principals/structured")
async def structured_principals_get(
    _s: dict[str, Any] = Depends(require_session),
) -> dict[str, Any]:
    return _structured_principals()


@app.post("/api/config/principals/apply")
async def structured_principals_apply(
    request: Request,
    _s: dict[str, Any] = Depends(require_session),
) -> dict[str, Any]:
    body = await request.json()
    return _apply_principals(body)


# Raw-file apply (CONFIG_FILES names: model.yml, pi-models.json, …).
# Must stay after the structured ``/api/config/<kind>/apply`` routes.
app.add_api_route("/api/config/{name}/apply", config_apply, methods=["POST"])


# ---------- services ----------


@app.get("/api/services")
async def services_list(
    _s: dict[str, Any] = Depends(require_session),
) -> dict[str, Any]:
    supervisor, ps_out = _probe_supervisor()
    if supervisor == "none":
        out = [_no_s6_status(name, ps_out) for name in SERVICE_NAMES]
        return {"container": ALICE_CONTAINER, "supervisor": "none", "services": out}
    out = []
    for name in SERVICE_NAMES:
        try:
            out.append(_service_status(name))
        except subprocess.TimeoutExpired:
            out.append({"name": name, "state": "timeout"})
    return {"container": ALICE_CONTAINER, "supervisor": "s6", "services": out}


@app.post("/api/services/{name}/{action}")
async def services_action(
    name: str,
    action: str,
    _s: dict[str, Any] = Depends(require_session),
) -> dict[str, Any]:
    if action not in {"start", "stop", "restart"}:
        raise HTTPException(status_code=400, detail="bad action")
    if _probe_supervisor()[0] == "none":
        raise HTTPException(status_code=409, detail="no s6 in this container; service actions unavailable")
    return _service_action(name, action)


# ---------- models ----------


@app.get("/api/models")
async def models_endpoint(
    _s: dict[str, Any] = Depends(require_session),
) -> dict[str, Any]:
    return {"pi_models": _pi_models(), "litellm": await _litellm_models()}


# ---------- credentials ----------


@app.get("/api/credentials")
async def credentials_list(
    _s: dict[str, Any] = Depends(require_session),
) -> dict[str, Any]:
    env, _ = _read_env_file()
    out = []
    for k in KNOWN_CREDENTIALS:
        if k in env:
            out.append({"key": k, "masked": _mask(env[k]), "set": True})
        else:
            out.append({"key": k, "masked": "<not set>", "set": False})
    # Include any extra keys actually present so Jason sees them.
    for k, v in env.items():
        if k in KNOWN_CREDENTIALS:
            continue
        if _looks_sensitive(k):
            out.append({"key": k, "masked": _mask(v), "set": True, "extra": True})
    return {"env_file": str(ENV_FILE), "credentials": out}


def _looks_sensitive(k: str) -> bool:
    k = k.upper()
    return any(
        tag in k
        for tag in ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASS", "API")
    )


@app.post("/api/credentials/{key}")
async def credentials_set(
    key: str,
    request: Request,
    _s: dict[str, Any] = Depends(require_session),
) -> dict[str, Any]:
    body = await request.json()
    value = body.get("value", "")
    if not isinstance(value, str) or not value:
        raise HTTPException(status_code=400, detail="value required")
    # A newline would smuggle extra KEY=value lines into the env file.
    if re.search(r"[\x00-\x1f\x7f]", value):
        raise HTTPException(status_code=400, detail="value must not contain control characters")
    if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", key):
        raise HTTPException(status_code=400, detail="bad key")
    _write_env_file({key: value})
    return {"ok": True, "key": key, "env_file": str(ENV_FILE)}


@app.post("/api/alice/restart")
async def alice_restart(
    _s: dict[str, Any] = Depends(require_session),
) -> dict[str, Any]:
    """Restart the whole alice container — needed to pick up new env vars."""
    r = await asyncio.to_thread(_control.restart) if CONTAINER_RUNTIME == "control" else subprocess.run(
        [*CONTAINER_CMD, "restart", ALICE_CONTAINER],
        capture_output=True,
        text=True,
        timeout=60,
    )
    return {
        "ok": r.returncode == 0,
        "stdout": r.stdout.strip(),
        "stderr": r.stderr.strip(),
    }


# ---------- inference monitor ----------


@app.get("/api/inference/state")
async def inference_state(
    _s: dict[str, Any] = Depends(require_session),
) -> dict[str, Any]:
    """Live snapshot of the configured llama-servers + GPU + host.

    Reads from the in-memory snapshot the background poller maintains.
    If a server is unreachable, its block carries unreachable_reason
    and the whole response still 200s.

    GPU/VRAM/GTT + RAM/load are per-server (see the `gpu` and
    `host_info` fields inside each `servers[*]` block), because each
    llama-server may run on a different host from the alice-console
    backend itself. The top-level `gpu` / `host` keys stay for
    backward compat and reflect the FIRST llama-server's host.
    """
    servers_out: list[dict[str, Any]] = []
    for srv in LLAMA_SERVERS:
        props = await _fetch_llama_props(srv)
        servers_out.append(_server_snapshot(srv, props))

    # Backward-compat top-level gpu/host — first server wins.
    top_gpu: dict[str, Any] = _empty_remote_gpu()
    top_host: dict[str, Any] = _empty_remote_host()
    if servers_out:
        first = servers_out[0]
        top_gpu = first.get("gpu") or top_gpu
        top_host = first.get("host_info") or top_host

    # Shim: /api/inference/state's historical top-level shape used keys
    # like `vram_total_bytes`, `vram_used_pct`, `gpu_busy_percent`
    # mirroring alice-console's _gpu_snapshot. alice-hostinfo returns
    # the new `vram_bytes_total`, `vram_bytes_used`, `busy_pct` shape.
    # Expose BOTH on the top-level so legacy frontend JS keeps working
    # if someone pulls an older bundle; the servers[*].gpu block only
    # uses the new shape.
    legacy_top_gpu = {
        **top_gpu,
        "vram_total_bytes": top_gpu.get("vram_bytes_total", 0),
        "vram_used_bytes": top_gpu.get("vram_bytes_used", 0),
        "gtt_total_bytes": top_gpu.get("gtt_bytes_total", 0),
        "gtt_used_bytes": top_gpu.get("gtt_bytes_used", 0),
    }
    legacy_top_host = {
        **top_host,
        "load_1m": top_host.get("load_avg_1m"),
        "ram_total_mb": (top_host.get("ram_bytes_total") or 0) // (1024 * 1024),
        "ram_used_mb": (top_host.get("ram_bytes_used") or 0) // (1024 * 1024),
        "ram_available_mb": (top_host.get("ram_bytes_available") or 0) // (1024 * 1024),
        "swap_used_mb": (top_host.get("swap_bytes_used") or 0) // (1024 * 1024),
    }

    return {
        "servers": servers_out,
        "gpu": legacy_top_gpu,
        "host": legacy_top_host,
        "generated_at_unix": int(time.time()),
        "recent_requests": _recent_requests_view(time.time()),
    }


@app.get("/api/inference/history")
async def inference_history(
    window_min: int = 10,
    server: str | None = None,
    _s: dict[str, Any] = Depends(require_session),
) -> dict[str, Any]:
    """Time-series for the sparkline.

    window_min: 1..60 (default 10). server: filter to one llama-server name
    (optional — gpu rows always included so sparklines work either way).
    """
    window_min = max(1, min(60, int(window_min)))
    cutoff = time.time() - (window_min * 60)
    rows: list[dict[str, Any]] = []
    for r in _INFERENCE_HISTORY:
        if r.get("ts", 0) < cutoff:
            continue
        if r.get("kind") == "slot" and server is not None and r.get("server") != server:
            continue
        rows.append(r)
    return {
        "window_min": window_min,
        "server": server,
        "poll_interval_s": INFERENCE_POLL_INTERVAL_S,
        "rows": rows,
    }


@app.on_event("startup")
async def _inference_startup() -> None:
    global _INFERENCE_POLL_TASK
    if not _parts.has("inference"):
        return
    if _INFERENCE_POLL_TASK is None or _INFERENCE_POLL_TASK.done():
        _INFERENCE_POLL_TASK = asyncio.create_task(_inference_poll_loop())
        log.info("inference poll loop started (interval=%.1fs)", INFERENCE_POLL_INTERVAL_S)


@app.on_event("shutdown")
async def _inference_shutdown() -> None:
    global _INFERENCE_POLL_TASK, _INFERENCE_HTTP_CLIENT
    if _INFERENCE_POLL_TASK is not None:
        _INFERENCE_POLL_TASK.cancel()
        try:
            await _INFERENCE_POLL_TASK
        except (asyncio.CancelledError, Exception):
            pass
        _INFERENCE_POLL_TASK = None
    if _INFERENCE_HTTP_CLIENT is not None:
        try:
            await _INFERENCE_HTTP_CLIENT.aclose()
        except Exception:
            pass
        _INFERENCE_HTTP_CLIENT = None


# ---------- health ----------


_PROXY_HEADERS = ("x-forwarded-for", "x-forwarded-proto", "x-forwarded-host", "forwarded",
                  "cf-connecting-ip", "cf-ray")


@app.get("/healthz")
async def healthz(request: Request) -> dict[str, Any]:
    # Unauthenticated: liveness + what deploy.sh's idle-wait needs, nothing
    # about the host's config (that's on /api/me behind the session).
    out: dict[str, Any] = {"ok": True, "chat_inflight": _CHAT_INFLIGHT}
    # idle_s: since the last chat / voice POST or streamed audio; deploy.sh
    # restarts only after 60 s of it (Jason may be mid-conversation). It says
    # when someone is using the console, so only a direct loopback caller
    # (deploy.sh's curl on the host) gets it — never via Caddy / the tunnel.
    if _security._peer_is_loopback(request) and not any(h in request.headers for h in _PROXY_HEADERS):
        out["idle_s"] = _voice.idle_s()
    return out


# ---------- inference cache panel (backend/inference_cache.py) ----------
import sys as _sys_ic  # noqa: E402

from . import inference_cache as _inference_cache  # noqa: E402

_inference_cache.register(app, _sys_ic.modules[__name__], require_session, FRONTEND_DIR)

# ---------- account: change password + passkeys (backend/security.py) ----------
_security.register(app, _sys_ic.modules[__name__], FRONTEND_DIR)
from . import setup_links as _setup_links  # noqa: E402

_setup_links.register(app, _sys_ic.modules[__name__], FRONTEND_DIR)

# ---------- the first sign-in, and the owner's app ----------
_first_run.register(app, _sys_ic.modules[__name__], FRONTEND_DIR)
_parts.register(app, _sys_ic.modules[__name__], FRONTEND_DIR)
from . import voice_extra as _voice_extra  # noqa: E402

_voice_extra.register(app, _sys_ic.modules[__name__], FRONTEND_DIR)

# ---------- secrets on the server (backend/secrets_page.py) ----------
from . import secrets_page as _secrets_page  # noqa: E402

_secrets_page.register(app, _sys_ic.modules[__name__])

# ---------- thinking and memory, on or off (backend/parts_page.py) ----------
from . import parts_page as _parts_page  # noqa: E402

_parts_page.register(app, _sys_ic.modules[__name__])

# ---------- account: profile picture (backend/avatar.py) ----------
from . import avatar as _avatar  # noqa: E402

_avatar.register(app, _sys_ic.modules[__name__])


# ---------- web push: notify on Alice replies (backend/push.py) ----------
#
# Far-future ``before`` = status-site's paged mode, so ``limit`` applies
# (without ``before`` it returns the whole history).
_PUSH_BEFORE = "9999-12-31T00:00:00+00:00"


async def push_recent_rows() -> list[dict[str, Any]]:
    """Newest chat rows, for the push watcher (either chat backend)."""
    if CHAT_MODE == "podman-exec":
        return _chat_podman_read(limit=_push.WATCH_ROWS)
    c = await _chat_client()
    r = await c.get("/api/chat", params={"before": _PUSH_BEFORE, "limit": _push.WATCH_ROWS}, headers=_reading())
    r.raise_for_status()
    return list(r.json().get("messages") or [])


from . import push as _push  # noqa: E402

_PUSH = _push.register(app, _sys_ic.modules[__name__], FRONTEND_DIR)

# ---------- voice mode (backend/voice.py) ----------
#
# Push-to-talk STT + spoken replies. Session-gated at the router level so
# no voice route can be registered without auth.
from . import voice as _voice  # noqa: E402
from . import speaker as _speaker  # noqa: E402

def _whose_recordings(conn: HTTPConnection, s: dict[str, Any] = Depends(require_session)) -> None:
    """In whose folder a recording of this request goes, and whose it may see (clips.py)."""
    p = _session_principal(s)
    conn.state.recordings_of = "" if p.primary else p.id


app.include_router(_voice.router, dependencies=[Depends(require_session), Depends(_whose_recordings)])
from . import stream_stt as _stream_stt  # noqa: E402


@app.middleware("http")
async def _note_activity(request: Request, call_next):
    if request.method != "GET" and request.url.path.startswith(("/api/chat", "/api/voice")):
        _voice.mark_activity()
    return await call_next(request)


# WS /api/voice/stream: streaming partial STT for conversation mode. The
# SecurityMiddleware also refuses any socket without a session / same origin.
app.include_router(_stream_stt.router, dependencies=[Depends(require_session), Depends(_whose_recordings)])
app.include_router(_speaker.router, dependencies=[Depends(require_session)])
from . import listening as _listening  # noqa: E402

app.include_router(_listening.build_router(require_session, _asset_path, asset_version))
from . import clips as _clips  # noqa: E402

app.include_router(_clips.router, dependencies=[Depends(require_session), Depends(_whose_recordings)])
from . import clusters as _clusters  # noqa: E402

app.include_router(_clusters.router, dependencies=[Depends(require_session)])
app.include_router(_clusters.relabel_router, dependencies=[Depends(require_session), Depends(_whose_recordings)])
# Table mode (rules classifier) + transcript mode (sessions, cleanup):
# small calls to the local model through alice-llm-proxy.
from . import local_llm as _local_llm  # noqa: E402
from . import table_mode as _table_mode  # noqa: E402
from . import transcripts as _transcripts  # noqa: E402
from . import fireside as _fireside  # noqa: E402

_local_llm.configure(LLM_PROXY_URL, LITELLM_MASTER_KEY)
app.include_router(_table_mode.router, dependencies=[Depends(require_session)])
app.include_router(_fireside.router, dependencies=[Depends(require_session)])
app.include_router(_transcripts.router, dependencies=[Depends(require_session)])

# Primary nav: Tasks / Activity (status-site Overview tiers) / Pages / About-you / usage.
from . import nav as _nav  # noqa: E402
_NAV_ROUTER = _nav.build_router(require_session, ALICE_MIND, STATUS_SITE_URL, _status_key)
app.include_router(_NAV_ROUTER)

# Review pages (/review/<slug>): the status site's items and answer endpoint.
from . import review as _review  # noqa: E402

_REVIEW_ROUTER = _review.build_router(
    require_session, _chat_client, _status_key, _status_file,
    answered=lambda: _NAV_ROUTER.snapshot_cache.update(snap=None),  # the next Tasks read shows it
)
app.include_router(_REVIEW_ROUTER)

# Read aloud: any of these pages as a sound (backend/reading/, frontend/read_aloud.js).
from .reading import pages as _read_pages, routes as _read_routes  # noqa: E402

_READ_ROUTER = _read_routes.build_router(
    require_session,
    _read_pages.Pages(_chat_client, _status_key, _NAV_ROUTER.page, _NAV_ROUTER.about_me, _NAV_ROUTER.model_notes, _REVIEW_ROUTER.item,
                      _NAV_ROUTER.pages),
    lambda s: _session_principal(s).id,
)
app.include_router(_READ_ROUTER)
app.on_event("shutdown")(_READ_ROUTER.close)

# The swipe-keyboard page (/swipe/), built from its own repository.
from . import swipe_page as _swipe_page  # noqa: E402

app.include_router(_swipe_page.build_router(require_session, _session_payload, ALICE_MIND, SESSION_COOKIE))
app.include_router(_swipe_page.build_router(require_session, _session_payload, ALICE_MIND, SESSION_COOKIE, "move"))
app.on_event("startup")(_voice.start_warmup)
from . import kept_audio as _kept_audio  # noqa: E402

if _voice.VOICE_BACKEND == "local":
    app.on_event("startup")(_kept_audio.start)

# Signal voice calls (backend/calls/): the same voice pipeline, with a phone at
# the other end. Does nothing until Alice's daemon says who may call.
# The folder comes from the systemd unit and has no default: a console started by hand
# or by a test would else attend to the real calls, and take the real one's socket away.
CALLS_DIR = Path(d).expanduser() if (d := os.environ.get("ALICE_CONSOLE_CALLS_DIR")) else None
# What was said in private on them, word for word, for the one whose call it was (calls/kept.py).
# The folder: as with CALLS_DIR. Without one the chat shows the marker.
from .calls.kept import Kept as _Kept  # noqa: E402
from .calls.private import SAID as _SAID  # noqa: E402

PRIVATE_DIR = Path(d).expanduser() if (d := os.environ.get("ALICE_CONSOLE_PRIVATE_DIR")) else None
_KEPT = _Kept(PRIVATE_DIR, never_in=(ALICE_MIND, REPO_ROOT), clean=_without_secrets)
_CALLS_TASK: asyncio.Task | None = None
_CALLS: Any = None                             # the calls.bridge.Bridge: Alice's daemon at the other end
# Answers that are being written for the browser's conversation mode.
_LIVE: dict[tuple[str | None, str], Any] = {}
_LIVE_HUBS: dict[str | None, _ChatHub] = {}


def _chat_log_of(thread: str | None) -> Path:
    return CHAT_STATUS_DIR / (f".chat-{thread}.jsonl" if thread else ".chat.jsonl")


def _last_rows(path: Path, size: int = 1 << 18) -> list[dict[str, Any]]:
    """The end of a chat log."""
    try:
        with path.open("rb") as fh:
            fh.seek(max(0, fh.seek(0, 2) - size))
            lines = fh.read().split(b"\n")
    except OSError:
        return []
    rows = []
    for line in lines:
        with contextlib.suppress(ValueError):
            rows.append(json.loads(line))
    return [r for r in rows if isinstance(r, dict)]


_SAID_BYTES = _SAID.encode()


@app.get("/api/calls/private")
async def private_calls(_s: dict[str, Any] = Depends(require_session)) -> dict[str, Any]:
    """The private calls of the signed-in person whose words are kept: when, and how many messages."""
    return {"calls": _KEPT.calls(_session_principal(_s).id)}


@app.post("/api/calls/private/delete")
async def private_calls_delete(request: Request, _s: dict[str, Any] = Depends(require_session)) -> dict[str, Any]:
    """Delete the words of one of them, ``{"id": …}``, or of all, ``{"all": true}``, and with them the sound
    of these calls, if it was kept for good (kept_audio.py). The marker stays. ``later``: some of the
    sound is on a NAS that doesn't answer, and goes as soon as it does."""
    try:
        body = await request.json()
    except ValueError:
        body = None
    call = body.get("id") if isinstance(body, dict) else None
    if not isinstance(call, str) and not (isinstance(body, dict) and body.get("all") is True):
        raise HTTPException(status_code=400, detail="which one?")
    me, one = _session_principal(_s).id, call if isinstance(call, str) else None
    try:                                       # the sound first: without its words a call isn't in the list any more
        later = await asyncio.to_thread(
            _kept_audio.delete_calls, me, [one] if one is not None else [c["id"] for c in _KEPT.calls(me)], private=one is None)
    except OSError as e:
        log.warning("calls: the sound of a private call can't be deleted: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="It couldn't be deleted. Please try again.")
    if not _KEPT.delete(me, one):
        raise HTTPException(status_code=500, detail="It couldn't be deleted. Please try again.")
    _chat_changed(_chat_thread(_s) or None)
    return {"ok": True, "later": later}


def _whose_words(thread: str | None) -> str:
    """Under whose name the words of a private call are kept: as they sign in here."""
    return thread or _principals.primary(_principals_map()).id


def _shows_private(request: Request | None) -> bool:
    """Does this client know that the words of a private call aren't to be read aloud by itself? A page
    from before that, still open somewhere, would read them out like any new answer: it gets the
    marker. The phone app reads only answers to what was said in it."""
    return (request is None or request.query_params.get("private") == "1"
            or not (request.headers.get("user-agent") or "").startswith("Mozilla/"))


def _with_words(s: dict[str, Any], msgs: list[Any]) -> list[Any]:
    """The words of this person's own private calls, put back into their own chat. Whatever goes
    wrong, the chat is there, with the marker."""
    try:
        _KEPT.fill(_session_principal(s).id, msgs)
    except Exception as e:  # noqa: BLE001
        log.warning("chat: the words of private calls can't be read (%s)", type(e).__name__)
    return msgs


def _frame_with_words(s: dict[str, Any], frame: bytes) -> bytes:
    """…and into a frame of their stream."""
    if _SAID_BYTES not in frame or not frame.startswith(b"data:"):
        return frame
    try:
        ev = json.loads(frame[5:].strip())
    except ValueError:
        return frame
    if not isinstance(ev, dict) or not isinstance(ev.get("row"), dict):
        return frame
    _with_words(s, [ev["row"]])
    return b"data: " + json.dumps(ev, ensure_ascii=False).encode() + b"\n\n"


def _chat_changed(thread: str | None) -> None:
    _live_hub(thread).publish({"type": "section.update", "name": "chat"})


def _live_hub(thread: str | None) -> _ChatHub:
    return _LIVE_HUBS.setdefault(thread, _ChatHub())


def _live_answer(thread: str | None, at: str, row_id: str) -> Any:
    from .calls.live import Draft

    draft = _LIVE[thread, at] = Draft(row_id, _live_hub(thread).publish)

    def over(_f: Any) -> None:
        _LIVE.pop((thread, at), None)
        _live_hub(thread).drafts.clear()       # its row in the chat takes over

    draft.result.add_done_callback(over)
    return draft


async def _with_drafts(upstream: Any, thread: str | None) -> Any:
    """Status-site's stream (whole frames) plus what Alice is saying right now."""
    q = _live_hub(thread).subscribe()
    done = object()

    async def pump() -> None:
        try:
            async for frame in upstream:
                await q.put(frame)
        except Exception:  # noqa: BLE001 — upstream dropped; client reconnects
            pass
        await q.put(done)

    task = asyncio.create_task(pump())
    try:
        for (whose, _at), draft in list(_LIVE.items()):      # it may have begun while this client was away
            if whose == thread and draft.looking:
                yield _sse_frame(draft.looks())
        while (item := await q.get()) is not done:
            yield _sse_frame(item) if isinstance(item, dict) else item
    finally:
        task.cancel()
        _live_hub(thread).unsubscribe(q)
        with contextlib.suppress(Exception):
            await upstream.aclose()


async def _calls_known() -> bool:
    """A status page from before calls ignores ``voice_mode: call`` and would
    have the turn run like a private one."""
    r = await (await _chat_client()).get("/api/chat/voice-modes", headers=_reading(), timeout=5)
    return r.status_code == 200 and "call" in r.json()["voice_modes"]


async def _quick_known() -> bool:
    r = await (await _chat_client()).get("/api/chat/voice-modes", headers=_reading(), timeout=5)
    return r.status_code == 200 and r.json().get("quick") is True


def _soul_page(name: str) -> str:
    try:
        return (ALICE_MIND / "soul" / name).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def _core_soul_page() -> str:
    return _soul_page("core.md")


def _public_soul_page() -> str:
    return _soul_page("public.md")


def _own_soul_page(person: str) -> str:
    """How she is alone with them; the public page if they have none."""
    if re.fullmatch(r"[^\W_][\w.-]*", person):
        try:
            return (ALICE_MIND / f"soul/people/{person}.md").read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            pass
    return _public_soul_page()


async def _lately(who: Any, before: float) -> tuple[str, str]:
    """For the quick one on a private call: the last messages between her and them, and her jobs."""
    from .calls.tail import tail

    said = await asyncio.to_thread(tail, _chat_log_of(who.thread), ALICE_MIND / "inner/state/speaking-turns.jsonl",
                                   who.signal, who.name, before=before)
    jobs = ""
    if who.thread is None:                     # they are the owner's
        with contextlib.suppress(Exception):   # the status page may be restarting
            view = _nav.activity_view(await asyncio.wait_for(_NAV_ROUTER.snapshot(), 3))
            jobs = "\n".join(f"- {' '.join(w['title'].split())[:100]}" + (f" (for {w['age_seconds'] // 60} min)" if w["age_seconds"] else "")
                             for w in view["workers"][:12])
    return said, jobs


def _signed_in(thread: str | None) -> dict[str, Any] | None:
    """What a session of theirs would be, if they may open pages here; else ``None``. Looked up now: somebody
    who has been removed or demoted since the call began gets nothing any more."""
    ps = _principals_map()
    p = _principals.primary(ps) if thread is None else ps.get(thread)
    if p is None or thread is not None and p.primary:
        return None
    try:
        s = {"p": p.id, "role": p.role, "u": _load_auth_for(p)["username"]}
    except (OSError, ValueError, KeyError):
        return None
    return s if _principals.route_allowed(s, "GET", "/api/read") else None


def _pages_of(who: Any) -> Any:
    """The pages that can be read to somebody on a call or in a conversation (backend/playing/pages.py)."""
    from .playing.pages import Shelf

    return Shelf(_READ_ROUTER.reader, lambda: _signed_in(who.thread), _whose_words(who.thread))


async def _post_call_message(text: str, thread: str | None, client_id: str, about: dict) -> None:
    who, about = about.get("who") or {}, {k: v for k, v in about.items() if k != "who"}
    if not await _calls_known():           # it can be restarted during a call, too
        raise RuntimeError("the status page doesn't know calls")
    c = await _chat_client()
    r = await c.post("/api/chat", json={
        "key": _status_key(), "text": text, "source": "alice-console", "client_id": client_id,
        "input": "voice", "voice_mode": "call", "spoken_over": about, **({"thread": thread} if thread else {}), **who,
    })
    r.raise_for_status()


@app.on_event("startup")
async def _start_calls() -> None:
    global _CALLS_TASK, _CALLS
    if CHAT_MODE != "statussite" or _voice.VOICE_BACKEND == "off":
        return
    if CALLS_DIR is None:
        log.info("calls: off, because ALICE_CONSOLE_CALLS_DIR isn't set (the systemd unit sets it)")
        return
    try:
        from .calls.bridge import Bridge
        from .calls.session import Deps
    except ImportError as e:                    # a console without the voice stack
        log.info("calls: not available (%s)", e)
        return
    _CALLS = bridge = Bridge(CALLS_DIR, Deps(
        post=_post_call_message, chat_log=_chat_log_of, server_ready=_calls_known, live=_live_answer,
        quick_ready=_quick_known, about_her=_public_soul_page, about_us=_own_soul_page, lately=_lately,
        kept=_KEPT, whose=_whose_words, changed=_chat_changed, pages=_pages_of,
    ))
    _PUSH.heard = bridge.heard
    _CALLS_TASK = asyncio.create_task(bridge.run())


@app.on_event("shutdown")
async def _stop_calls() -> None:
    if _CALLS_TASK is not None:
        _CALLS_TASK.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await _CALLS_TASK


# Conversation mode by the same engine (backend/conversation/). Does nothing for somebody it
# isn't switched on for in voice.json.
try:
    from .conversation import door as _conversation
except ImportError as e:                        # a console without the voice stack
    log.info("conversation: not available (%s)", e)
else:
    app.include_router(_conversation.build_router(
        require_session, lambda s: _chat_thread(s) or None, lambda: _CALLS))


# A text conversation for local apps (backend/text_talk/). Does nothing until Alice's
# settings name a socket and somebody who may. The folder: as with CALLS_DIR.
TEXT_DIR = Path(d).expanduser() if (d := os.environ.get("ALICE_CONSOLE_TEXT_DIR")) else None
_TEXT_TASK: asyncio.Task | None = None


@app.on_event("startup")
async def _start_text_talk() -> None:
    global _TEXT_TASK
    if TEXT_DIR is not None:
        from .text_talk.door import Door
        from .text_talk.talk import Deps

        _TEXT_TASK = asyncio.create_task(Door(TEXT_DIR, Deps(about_us=_own_soul_page, core=_core_soul_page)).run())


@app.on_event("shutdown")
async def _stop_text_talk() -> None:
    if _TEXT_TASK is not None:
        _TEXT_TASK.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await _TEXT_TASK
