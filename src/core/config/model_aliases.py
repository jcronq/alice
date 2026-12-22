"""Claude model catalogue + ``<family>-latest`` alias resolution.

model.yml may pin an exact Claude model id (``claude-opus-5-5``) or a
latest-of-class alias (``opus-latest``, ``sonnet-latest``,
``haiku-latest``, ``fable-latest``). Aliases resolve at config-load
time to the newest model of that family:

1. In-process cache (one resolution per process; logged once).
2. On-disk cache of the Anthropic ``GET /v1/models`` list
   (``$XDG_CACHE_HOME/alice/anthropic-models.json``, 6 h TTL).
3. Live ``GET /v1/models`` — ``ANTHROPIC_API_KEY`` or the Max OAuth
   token in ``~/.claude/.credentials.json`` (read-only; an expired
   token is skipped, never refreshed here). 3 s timeout; a failure
   is negatively cached for 10 min so per-turn config loads never
   stall on the network.
4. :data:`STATIC_LATEST` — the fallback table below.

This module is also the single maintained list of Claude model ids
the alice-console model dropdown offers (it loads this file by path
from ``$ALICE_REPO``), so keep it stdlib-only.

Set ``ALICE_MODEL_ALIAS_OFFLINE=1`` to skip the network entirely
(the test suite does).
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
import re
import threading
import time
import urllib.request
from typing import Any, Callable, Iterable

log = logging.getLogger(__name__)

__all__ = [
    "ALIASES",
    "CLAUDE_BACKENDS",
    "STATIC_CLAUDE_MODELS",
    "STATIC_LATEST",
    "claude_catalogue",
    "is_alias",
    "resolve_alias",
    "resolve_model",
]

# alias → family
ALIASES: dict[str, str] = {
    "opus-latest": "opus",
    "sonnet-latest": "sonnet",
    "haiku-latest": "haiku",
    "fable-latest": "fable",
}

# Fallback "newest of family" when the models API is unreachable.
# Bump these when Anthropic ships a new generation.
STATIC_LATEST: dict[str, str] = {
    "opus": "claude-opus-5-6",
    "sonnet": "claude-sonnet-5-6",
    "haiku": "claude-haiku-5-5",
    "fable": "claude-fable-5-2",
}

# Maintained list for the console dropdown: current generation first,
# then older ids still referenced across configs.
STATIC_CLAUDE_MODELS: list[str] = [
    "claude-opus-5-6",
    "claude-sonnet-5-6",
    "claude-opus-5-5",
    "claude-sonnet-5-5",
    "claude-haiku-5-5",
    "claude-fable-5-2",
    "claude-sonnet-5",
    "claude-opus-4-8",
    "claude-opus-4-7",
    "claude-opus-4-6",
    "claude-sonnet-4-6",
    "claude-sonnet-4-5",
    "claude-haiku-4-5",
    "claude-opus-4-1",
]

# Backends that speak Anthropic model ids.
CLAUDE_BACKENDS: frozenset[str] = frozenset({"subscription", "api", "bedrock"})

API_URL = "https://api.anthropic.com/v1/models?limit=1000"
CACHE_TTL_S = 6 * 3600
NEGATIVE_TTL_S = 600
FETCH_TIMEOUT_S = 3.0

_FAMILY_RE = re.compile(r"\b(opus|sonnet|haiku|fable)\b")

_lock = threading.Lock()
_mem: dict[str, Any] = {"models": None, "ts": 0.0, "source": None, "failed_at": 0.0}
_logged: set[tuple[str, str]] = set()

# Test seam: replace with a callable returning the raw API ``data`` list.
Fetcher = Callable[[], list[dict[str, Any]]]
_fetcher_override: Fetcher | None = None


def is_alias(model: str) -> bool:
    return (model or "").strip().lower() in ALIASES


def family_of(model_id: str) -> str | None:
    m = _FAMILY_RE.search(model_id.replace("-", " "))
    return m.group(1) if m else None


def _cache_path() -> pathlib.Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(pathlib.Path.home() / ".cache")
    return pathlib.Path(base) / "alice" / "anthropic-models.json"


def _offline() -> bool:
    return os.environ.get("ALICE_MODEL_ALIAS_OFFLINE", "").strip().lower() in {
        "1", "true", "yes",
    }


def _auth_headers() -> dict[str, str] | None:
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if key:
        return {"x-api-key": key}
    cred = pathlib.Path.home() / ".claude" / ".credentials.json"
    try:
        oauth = json.loads(cred.read_text()).get("claudeAiOauth") or {}
    except (OSError, ValueError):
        return None
    tok = oauth.get("accessToken")
    exp = oauth.get("expiresAt")
    if not tok:
        return None
    if isinstance(exp, (int, float)) and exp / 1000.0 < time.time():
        return None  # expired; the CLI refreshes it on its own schedule
    return {"Authorization": f"Bearer {tok}", "anthropic-beta": "oauth-2025-04-20"}


def _fetch_api() -> list[dict[str, Any]]:
    headers = _auth_headers()
    if headers is None:
        raise RuntimeError("no usable Anthropic credential")
    req = urllib.request.Request(
        API_URL, headers={"anthropic-version": "2023-06-01", **headers}
    )
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT_S) as r:
        body = json.loads(r.read().decode("utf-8"))
    data = body.get("data")
    if not isinstance(data, list):
        raise RuntimeError("unexpected /v1/models payload")
    return [
        {"id": d["id"], "created_at": d.get("created_at") or "",
         "display_name": d.get("display_name") or ""}
        for d in data if isinstance(d, dict) and d.get("id")
    ]


def _load_disk() -> tuple[list[dict[str, Any]], float] | None:
    try:
        raw = json.loads(_cache_path().read_text())
        return list(raw["models"]), float(raw["ts"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _save_disk(models: list[dict[str, Any]], ts: float) -> None:
    p = _cache_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"ts": ts, "models": models}))
        tmp.replace(p)
    except OSError:
        pass


def api_models(*, refresh: bool = False) -> tuple[list[dict[str, Any]] | None, str]:
    """Return ``(models, source)``. ``models`` is None when neither the
    cache nor the API produced a list; ``source`` is one of
    ``memory`` / ``disk`` / ``api`` / ``offline`` / ``unavailable: …``."""
    now = time.time()
    with _lock:
        if not refresh and _mem["models"] is not None and now - _mem["ts"] < CACHE_TTL_S:
            return _mem["models"], "memory"
        disk = _load_disk()
        if not refresh and disk and now - disk[1] < CACHE_TTL_S:
            _mem.update(models=disk[0], ts=disk[1], source="disk")
            return disk[0], "disk"
        fetcher = _fetcher_override
        if fetcher is None and _offline():
            return (disk[0] if disk else None), "offline"
        if not refresh and now - _mem["failed_at"] < NEGATIVE_TTL_S:
            return (disk[0] if disk else None), "unavailable: recent failure"
        try:
            models = (fetcher or _fetch_api)()
        except Exception as exc:  # network, auth, parse — all fall back
            _mem["failed_at"] = now
            log.debug("anthropic /v1/models unavailable: %s", exc)
            return (disk[0] if disk else None), f"unavailable: {type(exc).__name__}: {exc}"
        _mem.update(models=models, ts=now, source="api", failed_at=0.0)
        if fetcher is None:
            _save_disk(models, now)
        return models, "api"


def _newest_by_family(models: Iterable[dict[str, Any]]) -> dict[str, str]:
    best: dict[str, tuple[str, int, str]] = {}
    for m in models:
        mid = m.get("id") or ""
        fam = family_of(mid)
        if not fam:
            continue
        # Newest created_at wins; on a tie prefer the shorter (undated) id.
        key = (m.get("created_at") or "", -len(mid), mid)
        if fam not in best or key > best[fam]:
            best[fam] = key
    return {fam: k[2] for fam, k in best.items()}


def resolve_alias(alias: str) -> tuple[str, str]:
    """Resolve ``<family>-latest`` → ``(model_id, source)``.

    Raises KeyError for a non-alias."""
    fam = ALIASES[alias.strip().lower()]
    models, source = api_models()
    if models:
        newest = _newest_by_family(models).get(fam)
        if newest:
            return newest, ("api" if source in {"api", "memory", "disk"} else f"cache ({source})")
    return STATIC_LATEST[fam], "static"


def resolve_model(model: str, backend: str = "subscription", *, where: str = "") -> str:
    """Return the concrete model id for a model.yml value.

    Exact pins and non-Claude backends pass through untouched."""
    if backend not in CLAUDE_BACKENDS or not is_alias(model):
        return model
    resolved, source = resolve_alias(model)
    tag = (model.strip().lower(), resolved)
    if tag not in _logged:
        _logged.add(tag)
        log.info("model alias %s%s -> %s (source=%s)",
                 model, f" [{where}]" if where else "", resolved, source)
    return resolved


def claude_catalogue() -> dict[str, Any]:
    """Options payload for the console dropdown."""
    models, source = api_models()
    ids: list[str] = []
    if models:
        ids = [m["id"] for m in models]
    for mid in STATIC_CLAUDE_MODELS:
        if mid not in ids:
            ids.append(mid)
    aliases = []
    for alias, fam in ALIASES.items():
        resolved, rsrc = resolve_alias(alias)
        aliases.append({"alias": alias, "family": fam,
                        "resolves_to": resolved, "source": rsrc})
    return {"aliases": aliases, "models": ids, "source": source}


def _reset_for_tests() -> None:
    global _fetcher_override
    with _lock:
        _mem.update(models=None, ts=0.0, source=None, failed_at=0.0)
    _logged.clear()
    _fetcher_override = None
