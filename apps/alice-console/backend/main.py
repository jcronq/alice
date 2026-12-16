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

import base64
import difflib
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import subprocess
import time
import uuid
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
    File,
    Form,
    HTTPException,
    Request,
    Response,
    UploadFile,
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

# Chat attachments — paste / file-picker uploads from the composer are
# staged on disk here, then handed to the backing chat path (status-site
# ``files`` array or alice-client prompt reference). Pruned by the OS'
# tmpfs reaper; a stray leftover is harmless.
CHAT_ATTACH_DIR = Path(
    os.environ.get(
        "ALICE_CONSOLE_CHAT_ATTACH_DIR", "/tmp/alice-console-attachments"
    )
)
CHAT_MAX_FILES = int(os.environ.get("ALICE_CONSOLE_CHAT_MAX_FILES", "5"))
CHAT_MAX_FILE_BYTES = int(
    os.environ.get("ALICE_CONSOLE_CHAT_MAX_FILE_BYTES", str(100 * 1024 * 1024))
)
# MIME allowlist — images, PDFs, plain text; kept narrow by default,
# override with ``ALICE_CONSOLE_CHAT_MIME_ALLOW`` (comma-separated).
_DEFAULT_CHAT_MIME_ALLOW = (
    "image/png,image/jpeg,image/gif,image/webp,image/bmp,image/svg+xml,"
    "application/pdf,text/plain,text/markdown,application/json"
)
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

# Max-OAuth-supported Claude slugs — the authoritative set for
# claude-code + subscription.  The combobox stays editable so a new
# slug can be typed if Anthropic releases one between redeploys.
CLAUDE_CODE_SUBSCRIPTION_MODELS = [
    "claude-opus-4-7",
    "claude-sonnet-5-5",
    "claude-haiku-5-5",
    "claude-fable-5-2",
]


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
        "claude_code_subscription_models": CLAUDE_CODE_SUBSCRIPTION_MODELS,
        "hemisphere_services": HEMISPHERE_SERVICES,
    }


def _hemi_payload(name: str, val: dict[str, Any]) -> dict[str, Any]:
    import io as _io

    harness = val.get("harness")
    custom_harness = bool(harness) and harness not in HARNESS_CHOICES
    # ``enabled`` is a bool gate honored by each daemon's startup
    # (speaking/thinking/viewer; see src/core/config/model.py). Missing
    # on disk == True so untouched model.yml files stay enabled.
    enabled = bool(val.get("enabled", True))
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
    bak.write_bytes(original_text.encode("utf-8"))
    MODEL_YML.write_text(new_text)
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
            models_list.append({
                "id": m.get("id", ""),
                "name": m.get("name", ""),
                "contextWindow": m.get("contextWindow"),
                "maxTokens": m.get("maxTokens"),
                "input_cost": cost.get("input", 0),
                "output_cost": cost.get("output", 0),
                "reasoning": m.get("reasoning", False),
                "_extras": {
                    k: v for k, v in m.items()
                    if k not in {"id", "name", "contextWindow",
                                 "maxTokens", "cost", "reasoning"}
                },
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
        api_key = p.get("apiKey") or ""
        if not api_key:
            # Preserve existing apiKey when the UI passed empty string.
            old_p = existing_providers.get(name) or {}
            if isinstance(old_p, dict):
                api_key = old_p.get("apiKey", "")
        model_list: list[dict[str, Any]] = []
        for m in p.get("models") or []:
            if not isinstance(m, dict):
                continue
            mid = (m.get("id") or "").strip()
            if not mid:
                continue
            model_entry: dict[str, Any] = {
                "id": mid,
                "name": m.get("name") or mid,
                "reasoning": bool(m.get("reasoning", False)),
                "input": ["text"],
                "contextWindow": int(m.get("contextWindow") or 0) or 32768,
                "maxTokens": int(m.get("maxTokens") or 0) or 4096,
                "cost": {
                    "input": float(m.get("input_cost") or 0),
                    "output": float(m.get("output_cost") or 0),
                    "cacheRead": 0,
                    "cacheWrite": 0,
                },
            }
            for k, v in (m.get("_extras") or {}).items():
                if k not in model_entry:
                    model_entry[k] = v
            model_list.append(model_entry)
        provider_entry: dict[str, Any] = {
            "baseUrl": p.get("baseUrl") or "",
            "api": p.get("api") or "openai-completions",
            "apiKey": api_key,
            "models": model_list,
        }
        for k, v in (p.get("_extras") or {}).items():
            if k not in provider_entry:
                provider_entry[k] = v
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
# 8. App bootstrap + routes
# ─────────────────────────────────────────────────────────────────────


app = FastAPI(title=APP_NAME, version=APP_VERSION, docs_url=None, redoc_url=None)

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


async def _stage_chat_attachments(
    uploads: list[UploadFile],
) -> list[dict[str, Any]]:
    """Stream uploads to ``CHAT_ATTACH_DIR`` with per-file validation.

    Returns ``[{name, path, bytes, content_type, data_b64}]`` for each
    staged file. Callers forward ``data_b64`` to status-site (which
    expects base64 in its ``files`` array) or pass ``path`` to
    alice-client in podman-exec mode. Raises HTTPException on client
    errors.
    """
    if not uploads:
        return []
    if len(uploads) > CHAT_MAX_FILES:
        raise HTTPException(
            status_code=413, detail=f"at most {CHAT_MAX_FILES} attachments"
        )
    CHAT_ATTACH_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    staged: list[dict[str, Any]] = []
    for up in uploads:
        name = _safe_filename(up.filename or "attachment")
        ctype = (up.content_type or "application/octet-stream").split(";")[0].strip()
        if CHAT_MIME_ALLOW and ctype not in CHAT_MIME_ALLOW:
            raise HTTPException(
                status_code=415, detail=f"{name}: content type not allowed ({ctype})"
            )
        data = await up.read()
        if len(data) > CHAT_MAX_FILE_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"{name} over {CHAT_MAX_FILE_BYTES // (1024 * 1024)} MB",
            )
        path = CHAT_ATTACH_DIR / f"{_ulid_ish()}-{name}"
        path.write_bytes(data)
        staged.append(
            {
                "name": name,
                "path": str(path),
                "bytes": len(data),
                "content_type": ctype,
                "data_b64": base64.b64encode(data).decode("ascii"),
            }
        )
    return staged


async def _parse_chat_post(
    request: Request,
) -> tuple[str, list[dict[str, Any]], str | None]:
    """Normalize JSON-and-multipart POST bodies into ``(text, files, reply_to)``.

    Multipart form shape: ``text`` field + repeated ``attachments`` file
    parts. JSON shape: unchanged ``{text}`` (no attachments).
    """
    ctype = (request.headers.get("content-type") or "").lower()
    if ctype.startswith("multipart/"):
        form = await request.form()
        text = str(form.get("text") or "").strip()
        reply_to = str(form.get("reply_to") or "").strip() or None
        # Duck-type: fastapi.UploadFile ≠ starlette.UploadFile at
        # runtime (FastAPI 0.100+ wraps the starlette type), so
        # ``isinstance`` on the fastapi alias skips real uploads.
        uploads = [
            v
            for v in form.getlist("attachments")
            if hasattr(v, "read") and getattr(v, "filename", None)
        ]
        files = await _stage_chat_attachments(uploads)
        return text, files, reply_to
    body = await request.json()
    text = (body.get("text") or "").strip()
    reply_to = (body.get("reply_to") or "").strip() or None
    return text, [], reply_to


def _chat_sort_key(row: dict[str, Any]) -> tuple[float, int]:
    """Parse ``at`` for sort order; fall back to end-of-list on garbage."""
    at = row.get("at")
    if isinstance(at, (int, float)):
        return (float(at), 0)
    if isinstance(at, str):
        try:
            return (datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp(), 0)
        except Exception:
            pass
    return (float("inf"), 0)


# status-site returns attachment ``url`` fields like ``/chat-upload/<date>/<file>``,
# a path the browser can only resolve when it's talking to the status-site
# directly. In alice-console the browser is on a different host/port, so
# those relative URLs 404. Rewrite each attachment ``url`` to our own
# session-gated proxy route so images survive a hard refresh.
_CHAT_UPLOAD_PREFIX = "/chat-upload/"
_CHAT_ATTACHMENT_PROXY_PREFIX = "/api/chat/attachments/"


def _rewrite_attachment_urls(msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for m in msgs:
        if not isinstance(m, dict):
            continue
        for att in m.get("attachments") or []:
            if not isinstance(att, dict):
                continue
            url = att.get("url")
            if isinstance(url, str) and url.startswith(_CHAT_UPLOAD_PREFIX):
                att["url"] = _CHAT_ATTACHMENT_PROXY_PREFIX + url[len(_CHAT_UPLOAD_PREFIX):]
    return msgs


@app.get("/api/chat")
async def chat_get(
    _s: dict[str, Any] = Depends(require_session),
    before: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    c = await _chat_client()
    params: dict[str, Any] = {"limit": limit if limit and limit > 0 else 200}
    if before:
        params["before"] = before
    try:
        r = await c.get("/api/chat", params=params)
        r.raise_for_status()
        data = r.json()
    except httpx.HTTPError as e:
        return {"messages": [], "error": f"status-site unreachable: {e}"}
    # Normalize to chronological (oldest-first). status-site already
    # emits in order, but any upstream pagination tweak that reversed
    # the slice would silently reorder the thread — cheap belt-and-
    # braces so the UI's append-only render stays correct.
    msgs = list(data.get("messages") or [])
    msgs.sort(key=_chat_sort_key)
    data["messages"] = _rewrite_attachment_urls(msgs)
    return data


# Match ``<date>/<filename>`` with the same shape status-site enforces on
# its ``/chat-upload/<date>/<file>`` handler — one date segment and one
# filename segment, no traversal, no leading dot on the filename.
_CHAT_ATTACHMENT_PATH_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})/(?P<fname>[^/\x00][^/]*)$"
)


@app.get("/api/chat/attachments/{path:path}")
async def chat_attachment_proxy(
    path: str, _s: dict[str, Any] = Depends(require_session)
) -> Response:
    """Session-gated proxy for status-site's ``/chat-upload/`` route.

    status-site stores chat attachments under ``UPLOAD_DIR/chat/<date>/<file>``
    and serves them at ``/chat-upload/<date>/<file>?k=<key>``. The browser
    can't hit that endpoint directly — it's talking to alice-console, not
    status-site — so this route forwards the request with the shared
    status-site key already appended, after confirming the caller has a
    valid alice-console session (same gate as every other chat route).
    """
    m = _CHAT_ATTACHMENT_PATH_RE.match(path)
    if not m:
        raise HTTPException(status_code=404, detail="not found")
    if m.group("fname").startswith(".") or ".." in path:
        raise HTTPException(status_code=404, detail="not found")
    key = _status_key()
    if not key:
        raise HTTPException(status_code=503, detail="status-site key missing")
    c = await _chat_client()
    try:
        r = await c.get(f"/chat-upload/{path}", params={"k": key})
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"status-site: {e}")
    if r.status_code != 200:
        raise HTTPException(status_code=r.status_code, detail="not found")
    media_type = r.headers.get("content-type") or "application/octet-stream"
    return Response(content=r.content, media_type=media_type)


@app.post("/api/chat")
async def chat_post(
    request: Request, _s: dict[str, Any] = Depends(require_session)
) -> Response:
    key = _status_key()
    if not key:
        raise HTTPException(status_code=503, detail="status-site key missing")
    text, files, reply_to = await _parse_chat_post(request)
    if not text and not files:
        raise HTTPException(status_code=400, detail="empty message")
    c = await _chat_client()
    # status-site's handle_chat expects the shared key in the BODY
    # (not the ?k= query param — that's for SSE/reads only), plus
    # ``text`` and an optional ``files`` array of ``{name, data (b64)}``.
    # We piggyback a ``source`` tag so downstream can tell where the row
    # came from.
    payload: dict[str, Any] = {
        "key": key,
        "text": text,
        "source": "alice-console",
    }
    if files:
        payload["files"] = [{"name": f["name"], "data": f["data_b64"]} for f in files]
    if reply_to:
        payload["reply_to"] = reply_to
    try:
        r = await c.post("/api/chat", json=payload)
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


# ---------- structured config (forms) ----------


@app.get("/api/config/model-yml/structured")
async def structured_model_yml_get(
    _s: dict[str, Any] = Depends(require_session),
) -> dict[str, Any]:
    return _structured_model_yml()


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


# ---------- health ----------


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    return {"ok": True, "app": APP_NAME, "version": APP_VERSION}
