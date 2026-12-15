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
import difflib
import glob
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import subprocess
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import yaml
from fastapi import (
    Cookie,
    Depends,
    FastAPI,
    Form,
    HTTPException,
    Request,
    Response,
    status,
)
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles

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

# Docker container — Alice production.
ALICE_CONTAINER = os.environ.get("ALICE_CONSOLE_CONTAINER", "alice")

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

SESSION_COOKIE = "alice_console_session"
SESSION_TTL_SECONDS = 30 * 24 * 3600  # 30 days

# ─── inference monitor ───
# llama.cpp servers on this host. Rendered in this order on the
# Inference tab.
LLAMA_SERVERS = [
    {
        "name": "swift-qwen4-35b-a3b",
        "port": 8033,
        "service": "llama-server.service",
    },
    {
        "name": "qwen4-35b-a3b-abliterated-q4",
        "port": 8034,
        "service": "llama-server-q4base.service",
    },
]
INFERENCE_POLL_INTERVAL_S = 2.0
INFERENCE_SLOT_TIMEOUT_S = 1.5
# Hard per-sample ceiling — 60 min × 30 samples/min × (4 slots + GPU) ≈ 9000.
INFERENCE_HISTORY_MAX_ROWS = 15000
INFERENCE_PROPS_CACHE_TTL_S = 30.0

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


def _scrypt_verify(password: str, salt: bytes, expected: bytes) -> bool:
    actual = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_KEY_LEN,
    )
    return hmac.compare_digest(actual, expected)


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
    request: Request,
    session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
) -> dict[str, Any]:
    if session is None:
        raise HTTPException(status_code=401, detail="no session")
    auth = _load_auth()
    key = _b64d(auth["session_key"])
    payload = _verify_session(key, session)
    if payload is None:
        raise HTTPException(status_code=401, detail="bad session")
    return payload


# ─────────────────────────────────────────────────────────────────────
# 3. Chat proxy (status-site :8095)
# ─────────────────────────────────────────────────────────────────────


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


def _read_config_file(name: str) -> dict[str, Any]:
    entry = CONFIG_FILES.get(name)
    if not entry:
        raise HTTPException(status_code=404, detail=f"unknown config: {name}")
    path = entry["path"]
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"missing: {path}")
    text = path.read_text()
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
        "size_bytes": len(text.encode("utf-8")),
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
    cmd = ["sudo", "-n", "docker", "exec", ALICE_CONTAINER, *args]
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


def _service_action(name: str, action: str) -> dict[str, Any]:
    flag = {"start": "-u", "stop": "-Dd", "restart": "-t"}.get(action)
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
        bak.write_bytes(ENV_FILE.read_bytes())
    ENV_FILE.write_text(new_text)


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


def _sysfs_read_int(path: str) -> int | None:
    try:
        with open(path) as f:
            return int(f.read().strip())
    except Exception:
        return None


def _gpu_snapshot() -> dict[str, Any]:
    """Read AMD GPU VRAM / GTT / busy from /sys/class/drm/card*/device/."""
    cards = sorted(glob.glob("/sys/class/drm/card[0-9]*/device"))
    for base in cards:
        vram_total = _sysfs_read_int(f"{base}/mem_info_vram_total")
        if vram_total is None:
            continue
        vram_used = _sysfs_read_int(f"{base}/mem_info_vram_used") or 0
        gtt_total = _sysfs_read_int(f"{base}/mem_info_gtt_total") or 0
        gtt_used = _sysfs_read_int(f"{base}/mem_info_gtt_used") or 0
        busy = _sysfs_read_int(f"{base}/gpu_busy_percent")
        return {
            "busy_pct": busy,
            "vram_total_bytes": vram_total,
            "vram_used_bytes": vram_used,
            "vram_used_pct": round(100.0 * vram_used / vram_total, 2) if vram_total else 0.0,
            "gtt_total_bytes": gtt_total,
            "gtt_used_bytes": gtt_used,
            "gtt_used_pct": round(100.0 * gtt_used / gtt_total, 2) if gtt_total else 0.0,
        }
    return {
        "busy_pct": None,
        "vram_total_bytes": 0,
        "vram_used_bytes": 0,
        "vram_used_pct": 0.0,
        "gtt_total_bytes": 0,
        "gtt_used_bytes": 0,
        "gtt_used_pct": 0.0,
    }


def _host_snapshot() -> dict[str, Any]:
    """RAM / swap / load avg from /proc. No psutil dep."""
    out: dict[str, Any] = {
        "ram_total_mb": 0,
        "ram_used_mb": 0,
        "ram_available_mb": 0,
        "swap_used_mb": 0,
        "load_1m": None,
    }
    try:
        info: dict[str, int] = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, _, rest = line.partition(":")
                parts = rest.strip().split()
                if parts:
                    try:
                        info[k.strip()] = int(parts[0])
                    except ValueError:
                        pass
        total = info.get("MemTotal", 0)
        avail = info.get("MemAvailable", 0)
        swap_total = info.get("SwapTotal", 0)
        swap_free = info.get("SwapFree", 0)
        out["ram_total_mb"] = total // 1024
        out["ram_available_mb"] = avail // 1024
        out["ram_used_mb"] = (total - avail) // 1024
        out["swap_used_mb"] = max(0, (swap_total - swap_free) // 1024)
    except Exception:
        pass
    try:
        with open("/proc/loadavg") as f:
            parts = f.read().split()
        if parts:
            out["load_1m"] = float(parts[0])
    except Exception:
        pass
    return out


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


async def _fetch_llama_slots(port: int) -> list[dict[str, Any]]:
    client = await _get_http_client()
    r = await client.get(f"http://127.0.0.1:{port}/slots")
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
        r = await client.get(f"http://127.0.0.1:{server['port']}/props")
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


def _server_snapshot(server: dict[str, Any], props: dict[str, Any]) -> dict[str, Any]:
    """Build the per-server block in /api/inference/state."""
    svc = _systemctl_status(server["service"])
    snap = _INFERENCE_SLOTS_SNAPSHOT.get(server["name"]) or {}
    unreachable = snap.get("unreachable")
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
                    "n_prompt_tokens_total": 0,
                    "prompt_progress_pct": 0.0,
                    "n_decoded": 0,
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
            progress = 0.0
            if state == "generating":
                # Prompt phase is over — the bar should read full.
                progress = 100.0
            elif n_prompt_total > 0:
                n_cache = s.get("n_prompt_tokens_cache", 0) or 0
                done = max(n_prompt_proc, n_cache)
                progress = round(100.0 * min(done, n_prompt_total) / n_prompt_total, 1)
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
                    "n_prompt_tokens_total": n_prompt_total,
                    "prompt_progress_pct": progress,
                    "n_decoded": int(n_decoded or 0),
                    "tokens_per_sec_last_3s": round(recent, 2) if recent is not None else None,
                    "tokens_per_sec_cumulative": round(cum, 2) if cum is not None else None,
                }
            )

    n_ctx = 0
    if scrubbed_slots:
        n_ctx = scrubbed_slots[0].get("n_ctx", 0) or 0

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
    }


async def _inference_poll_once() -> None:
    """One sweep: hit /slots on each server, update snapshots + history."""
    now = time.time()
    gpu = _gpu_snapshot()

    for server in LLAMA_SERVERS:
        try:
            raw_slots = await _fetch_llama_slots(server["port"])
            scrubbed = [_scrub_slot(s) for s in raw_slots]
            _INFERENCE_SLOTS_SNAPSHOT[server["name"]] = {
                "ts": now,
                "slots": scrubbed,
                "unreachable": None,
            }
            await _fetch_llama_props(server)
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

    _INFERENCE_HISTORY.append(
        {
            "ts": now,
            "kind": "gpu",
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
# 9. App bootstrap + routes
# ─────────────────────────────────────────────────────────────────────


app = FastAPI(title=APP_NAME, version=APP_VERSION, docs_url=None, redoc_url=None)

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"


# ---------- static ----------


@app.get("/", include_in_schema=False)
async def index(
    session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
) -> Response:
    # If no session cookie, redirect to /login so Jason lands on the
    # form; the SPA otherwise 401s every /api call and shows nothing.
    if session is None:
        return RedirectResponse(url="/login", status_code=302)
    try:
        auth = _load_auth()
        key = _b64d(auth["session_key"])
        if _verify_session(key, session) is None:
            return RedirectResponse(url="/login", status_code=302)
    except Exception:
        return RedirectResponse(url="/login", status_code=302)
    return FileResponse(FRONTEND_DIR / "index.html")


@app.get("/login", include_in_schema=False)
async def login_form() -> Response:
    return FileResponse(FRONTEND_DIR / "login.html")


app_mount_static = StaticFiles(directory=FRONTEND_DIR)


@app.get("/app.js", include_in_schema=False)
async def app_js() -> Response:
    return FileResponse(FRONTEND_DIR / "app.js", media_type="application/javascript")


@app.get("/style.css", include_in_schema=False)
async def style_css() -> Response:
    return FileResponse(FRONTEND_DIR / "style.css", media_type="text/css")


@app.get("/favicon.ico", include_in_schema=False)
async def favicon() -> Response:
    p = FRONTEND_DIR / "favicon.ico"
    if p.exists():
        return FileResponse(p)
    return Response(status_code=204)


# ---------- auth ----------


@app.post("/login")
async def login_post(
    response: Response,
    username: str = Form(...),
    password: str = Form(...),
) -> Response:
    auth = _load_auth()
    if username != auth["username"]:
        raise HTTPException(status_code=401, detail="bad credentials")
    salt = _b64d(auth["salt"])
    expected = _b64d(auth["hash"])
    if not _scrypt_verify(password, salt, expected):
        raise HTTPException(status_code=401, detail="bad credentials")
    key = _b64d(auth["session_key"])
    payload = {
        "u": username,
        "iat": int(time.time()),
        "exp": int(time.time()) + SESSION_TTL_SECONDS,
        "nonce": secrets.token_urlsafe(8),
    }
    cookie = _sign_session(key, payload)
    resp = JSONResponse({"ok": True, "redirect": "/"})
    resp.set_cookie(
        SESSION_COOKIE,
        cookie,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="strict",
        path="/",
    )
    return resp


@app.post("/logout")
async def logout() -> Response:
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


@app.get("/api/me")
async def me(session: dict[str, Any] = Depends(require_session)) -> dict[str, Any]:
    return {
        "username": session["u"],
        "exp": session["exp"],
        "app": APP_NAME,
        "version": APP_VERSION,
        "instance": "production",
    }


# ---------- chat (proxy to status-site) ----------


@app.get("/api/chat")
async def chat_get(_s: dict[str, Any] = Depends(require_session)) -> dict[str, Any]:
    c = await _chat_client()
    try:
        r = await c.get("/api/chat", params={"limit": 200})
        r.raise_for_status()
        return r.json()
    except httpx.HTTPError as e:
        return {"messages": [], "error": f"status-site unreachable: {e}"}


@app.post("/api/chat")
async def chat_post(
    request: Request, _s: dict[str, Any] = Depends(require_session)
) -> Response:
    key = _status_key()
    if not key:
        raise HTTPException(status_code=503, detail="status-site key missing")
    body = await request.json()
    text = (body.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="empty text")
    c = await _chat_client()
    # status-site's handle_chat expects the shared key in the BODY
    # (not the ?k= query param — that's for SSE/reads only), plus
    # ``text`` and an optional ``files`` array. We piggyback a
    # ``source`` tag so downstream can tell where the row came from.
    try:
        r = await c.post(
            "/api/chat",
            json={"key": key, "text": text, "source": "alice-console"},
        )
        return Response(
            content=r.content, status_code=r.status_code, media_type="application/json"
        )
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"status-site: {e}")


@app.get("/api/chat/stream")
async def chat_stream(
    _s: dict[str, Any] = Depends(require_session),
) -> StreamingResponse:
    """Proxy SSE from status-site. Each tick rides page:chat updates."""
    key = _status_key()
    if not key:
        raise HTTPException(status_code=503, detail="status-site key missing")

    async def gen():
        async with httpx.AsyncClient(
            base_url=STATUS_SITE_URL, timeout=None
        ) as c:
            async with c.stream("GET", "/api/events", params={"k": key}) as r:
                async for chunk in r.aiter_bytes():
                    yield chunk

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
        },
    )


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
    current = _read_config_file(name)
    err = _validate_proposed(name, proposed)
    d = _diff(current["text"], proposed, name)
    return {
        "name": name,
        "diff": d,
        "parse_error": err,
        "changed": d != "",
    }


@app.post("/api/config/{name}/apply")
async def config_apply(
    name: str,
    request: Request,
    _s: dict[str, Any] = Depends(require_session),
) -> dict[str, Any]:
    body = await request.json()
    proposed = body.get("text") or ""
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


# ---------- services ----------


@app.get("/api/services")
async def services_list(
    _s: dict[str, Any] = Depends(require_session),
) -> dict[str, Any]:
    out = []
    for name in SERVICE_NAMES:
        try:
            out.append(_service_status(name))
        except subprocess.TimeoutExpired:
            out.append({"name": name, "state": "timeout"})
    return {"container": ALICE_CONTAINER, "services": out}


@app.post("/api/services/{name}/{action}")
async def services_action(
    name: str,
    action: str,
    _s: dict[str, Any] = Depends(require_session),
) -> dict[str, Any]:
    if action not in {"start", "stop", "restart"}:
        raise HTTPException(status_code=400, detail="bad action")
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
    if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", key):
        raise HTTPException(status_code=400, detail="bad key")
    _write_env_file({key: value})
    return {"ok": True, "key": key, "env_file": str(ENV_FILE)}


@app.post("/api/alice/restart")
async def alice_restart(
    _s: dict[str, Any] = Depends(require_session),
) -> dict[str, Any]:
    """Restart the whole alice container — needed to pick up new env vars."""
    r = subprocess.run(
        ["sudo", "-n", "docker", "restart", ALICE_CONTAINER],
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
    """Live snapshot of both llama-servers + GPU + host.

    Reads from the in-memory snapshot the background poller maintains.
    If a server is unreachable, its block carries unreachable_reason
    and the whole response still 200s.
    """
    servers_out: list[dict[str, Any]] = []
    for srv in LLAMA_SERVERS:
        props = await _fetch_llama_props(srv)
        servers_out.append(_server_snapshot(srv, props))
    return {
        "servers": servers_out,
        "gpu": _gpu_snapshot(),
        "host": _host_snapshot(),
        "generated_at_unix": int(time.time()),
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


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    return {"ok": True, "app": APP_NAME, "version": APP_VERSION}
