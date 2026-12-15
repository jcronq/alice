"""Sub-agent relay endpoint — ``POST /api/sub-agent/relay``.

The viewer FastAPI hosts a thin HTTP surface that lets sandboxed
sub-Alice instances (experimental Alice on Bazzite, grand-alice on
the Pi at the grandparents' house, future deployments) escalate a
``message`` / ``observation`` / ``request`` up to the production
Speaking daemon. On receipt we drop a surface markdown file into
``inner/surface/`` with ``action: sub-agent-relay``; the daemon's
surface watcher fires a normal Speaking turn so Jason's Alice sees
it naturally.

Auth is a shared-secret bearer token, one per instance, loaded from
``mind/config/sub_agents.yaml``. Default empty — 401 on every post
until an operator provisions an instance. Rate limit: 20 posts /
instance / hour, in-memory sliding window. Audited to
``memory/events.jsonl``.

Deliberately tiny: this is a one-way write-up channel, not a full
A2A peering. For symmetric turn-streaming see
``alice_speaking.transports.a2a``.
"""

from __future__ import annotations

import collections
import json
import logging
import os
import pathlib
import time
from dataclasses import dataclass, field
from typing import Deque, Optional

from fastapi import Request
from fastapi.responses import JSONResponse

from core.sub_agents import SubAgentsConfig


log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Constants

MAX_TITLE_CHARS = 200
MAX_BODY_CHARS = 20_000
MAX_INSTANCE_CHARS = 64
ALLOWED_KINDS = frozenset({"message", "observation", "request"})

# Sliding window rate limit — one window per instance.
RATE_LIMIT_WINDOW_S = 3600.0
RATE_LIMIT_MAX = 20

# Where the surface file is written, relative to ``mind_dir``.
SURFACE_SUBDIR = "inner/surface"
# Where the audit log is appended, relative to ``mind_dir``.
EVENTS_JSONL = "memory/events.jsonl"


@dataclass
class _RateLimiter:
    """Per-instance sliding-window rate limiter.

    ``hits`` is a deque of monotonic timestamps, trimmed on each
    :meth:`check`. The transport is single-process so an in-memory
    deque is sufficient; if the viewer ever becomes multi-worker,
    swap in a shared store (redis / sqlite / whatever).
    """

    window_s: float = RATE_LIMIT_WINDOW_S
    max_hits: int = RATE_LIMIT_MAX
    hits: dict[str, Deque[float]] = field(default_factory=dict)

    def check(self, instance_id: str, *, now: Optional[float] = None) -> bool:
        """Return True if under limit (and record the hit); False if over."""
        current = now if now is not None else time.monotonic()
        bucket = self.hits.setdefault(instance_id, collections.deque())
        cutoff = current - self.window_s
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= self.max_hits:
            return False
        bucket.append(current)
        return True


@dataclass
class SubAgentRelayDeps:
    """Wiring passed to :func:`handle_relay`.

    Factored out of the viewer app factory so tests can inject a
    throwaway mind directory + a fresh rate limiter without spinning
    up the whole FastAPI app.
    """

    config: SubAgentsConfig
    mind_dir: pathlib.Path
    rate_limiter: _RateLimiter = field(default_factory=_RateLimiter)


def make_deps(
    mind_dir: pathlib.Path,
    *,
    env: Optional[dict[str, str]] = None,
) -> SubAgentRelayDeps:
    """Load ``sub_agents.yaml`` from ``mind_dir`` and build deps.

    Missing file → empty config, which makes every relay post 401 —
    exactly the behaviour we want until an operator provisions an
    instance. The loader is reused as-is from
    :mod:`core.sub_agents` (same env-var pattern as a2a-peers).
    """
    from core.sub_agents import load as load_sub_agents

    yaml_path = mind_dir / "config" / "sub_agents.yaml"
    try:
        config = load_sub_agents(yaml_path, env=env)
    except ValueError as exc:
        log.error(
            "sub_agents config at %s is malformed; relay endpoint will reject "
            "every post with 401 until it's fixed: %s",
            yaml_path,
            exc,
        )
        config = SubAgentsConfig()
    return SubAgentRelayDeps(config=config, mind_dir=mind_dir)


def _extract_bearer(request: Request) -> Optional[str]:
    """Pull the bearer token from the ``Authorization`` header.

    Accepts ``Authorization: Bearer <token>``. Case-insensitive on the
    scheme; token itself preserves case. Returns ``None`` when the
    header is absent or malformed so the handler can emit a uniform
    401 regardless of why auth failed (don't tell attackers which
    header you saw).
    """
    header = request.headers.get("Authorization") or request.headers.get(
        "authorization"
    )
    if not header:
        return None
    parts = header.split(None, 1)
    if len(parts) != 2:
        return None
    scheme, token = parts
    if scheme.lower() != "bearer":
        return None
    token = token.strip()
    return token or None


def _slug(value: str, max_len: int = 48) -> str:
    """ASCII-safe slug for use in filenames.

    Keeps alphanumerics and ``-``; everything else becomes ``-``.
    Collapses runs of ``-`` and trims to ``max_len``.
    """
    out_chars: list[str] = []
    prev_dash = False
    for ch in value.strip().lower():
        if ch.isalnum():
            out_chars.append(ch)
            prev_dash = False
        else:
            if not prev_dash:
                out_chars.append("-")
            prev_dash = True
    slug = "".join(out_chars).strip("-")
    return (slug[:max_len] or "untitled").strip("-") or "untitled"


def _write_surface(
    *,
    mind_dir: pathlib.Path,
    instance_id: str,
    kind: str,
    title: str,
    body: str,
    now: Optional[float] = None,
) -> pathlib.Path:
    """Atomically write the surface markdown file.

    Returns the final filename on success. The caller handles I/O
    errors; we don't want to swallow them silently here because the
    202 we return promises the surface landed.
    """
    stamp_epoch = now if now is not None else time.time()
    local = time.localtime(stamp_epoch)
    ts_pretty = time.strftime("%Y-%m-%dT%H-%M-%S", local)
    created_date = time.strftime("%Y-%m-%d", local)

    surface_dir = mind_dir / SURFACE_SUBDIR
    surface_dir.mkdir(parents=True, exist_ok=True)

    fname_base = (
        f"{ts_pretty}-sub-agent-{_slug(instance_id, 32)}-{_slug(kind, 16)}"
    )
    fname = f"{fname_base}.md"

    frontmatter = (
        "---\n"
        f"type: sub-agent-relay\n"
        f"action: sub-agent-relay\n"
        f"from: {instance_id}\n"
        f"kind: {kind}\n"
        f"title: {json.dumps(title)}\n"
        f"created: {created_date}\n"
        f"source: sub-agent-relay\n"
        "reply_expected: false\n"
        "---\n\n"
    )
    doc = f"{frontmatter}# {title}\n\n{body.strip()}\n"

    tmp = surface_dir / f".tmp-sub-agent-{os.getpid()}-{time.time_ns()}"
    tmp.write_text(doc)
    dest = surface_dir / fname
    n = 1
    while dest.exists():
        n += 1
        dest = surface_dir / fname.replace(".md", f"-{n}.md")
    os.rename(tmp, dest)
    return dest


def _append_event(
    *,
    mind_dir: pathlib.Path,
    instance_id: str,
    kind: str,
    title: str,
    surface_path: pathlib.Path,
    now: Optional[float] = None,
) -> None:
    """Append the audit event to ``memory/events.jsonl``.

    Best-effort — a write failure is logged but doesn't fail the
    relay post. The surface file is already on disk and that's what
    fires the Speaking turn; the event log is observability.
    """
    stamp_epoch = now if now is not None else time.time()
    local = time.localtime(stamp_epoch)
    # ISO-8601 with local offset (matches existing events.jsonl rows).
    ts_iso = time.strftime("%Y-%m-%dT%H:%M:%S", local) + _tz_offset(local)

    record = {
        "ts": ts_iso,
        "type": "sub_agent_relay",
        "subject": instance_id,
        "data": {
            "kind": kind,
            "title": title[:MAX_TITLE_CHARS],
            "surface": str(surface_path.name),
        },
        "source": "sub-agent-relay",
    }
    events_path = mind_dir / EVENTS_JSONL
    try:
        events_path.parent.mkdir(parents=True, exist_ok=True)
        with events_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    except OSError as exc:
        log.warning(
            "sub_agent_relay: failed to append audit event to %s: %s",
            events_path,
            exc,
        )


def _tz_offset(local: time.struct_time) -> str:
    """Format ``time.struct_time``'s tz offset as ``+HH:MM``/``-HH:MM``."""
    offset_s = -(time.altzone if local.tm_isdst else time.timezone)
    sign = "+" if offset_s >= 0 else "-"
    hours, rem = divmod(abs(offset_s), 3600)
    minutes = rem // 60
    return f"{sign}{hours:02d}:{minutes:02d}"


async def handle_relay(
    request: Request,
    deps: SubAgentRelayDeps,
) -> JSONResponse:
    """FastAPI handler for ``POST /api/sub-agent/relay``.

    Contract:

    - Body is a JSON object ``{instance_id, kind, title, body}``.
    - ``Authorization: Bearer <token>`` where the token matches
      the entry in ``sub_agents.yaml`` whose instance id the body
      claims. Mismatched instance_id / token → 401.
    - Returns 202 Accepted on success with ``{"ok": true, "surface": "<name>"}``.
    - 400 on malformed body / disallowed kind / oversized fields.
    - 401 on missing / bad token.
    - 429 when the per-instance sliding window is saturated.
    - 500 on surface-write I/O failure (we don't lie about landing).
    """
    try:
        body = await request.json()
    except (json.JSONDecodeError, ValueError):
        return JSONResponse({"error": "expected JSON body"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "expected JSON object"}, status_code=400)

    claimed_instance = body.get("instance_id")
    kind = body.get("kind")
    title = body.get("title")
    body_text = body.get("body")

    # ---- Auth: bearer token must resolve to an instance ----
    token = _extract_bearer(request)
    token_map = deps.config.token_map()
    resolved_instance = token_map.get(token) if token else None
    if resolved_instance is None:
        # Uniform 401 — don't leak whether the token is unknown or the
        # file is empty.
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    # Body's claimed instance_id must match the token's — otherwise
    # one instance's token could be used to spoof another.
    if (
        not isinstance(claimed_instance, str)
        or claimed_instance.strip() != resolved_instance
    ):
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    instance_id = resolved_instance

    # ---- Payload validation ----
    if not isinstance(kind, str) or kind not in ALLOWED_KINDS:
        return JSONResponse(
            {
                "error": (
                    "kind must be one of: "
                    f"{sorted(ALLOWED_KINDS)}"
                )
            },
            status_code=400,
        )
    if not isinstance(title, str) or not title.strip():
        return JSONResponse(
            {"error": "title must be a non-empty string"}, status_code=400
        )
    if len(title) > MAX_TITLE_CHARS:
        return JSONResponse(
            {"error": f"title exceeds {MAX_TITLE_CHARS} chars"},
            status_code=400,
        )
    if not isinstance(body_text, str):
        return JSONResponse(
            {"error": "body must be a string"}, status_code=400
        )
    if len(body_text) > MAX_BODY_CHARS:
        return JSONResponse(
            {"error": f"body exceeds {MAX_BODY_CHARS} chars"},
            status_code=400,
        )
    if len(instance_id) > MAX_INSTANCE_CHARS:
        # Shouldn't trigger — the yaml keys the instance id — but
        # belt-and-braces so a pathological config doesn't let an
        # instance pick its own filename shape.
        return JSONResponse(
            {"error": "instance_id too long"}, status_code=400
        )

    # ---- Rate limit ----
    if not deps.rate_limiter.check(instance_id):
        return JSONResponse(
            {"error": "rate limit exceeded"}, status_code=429
        )

    # ---- Write surface + audit ----
    try:
        surface_path = _write_surface(
            mind_dir=deps.mind_dir,
            instance_id=instance_id,
            kind=kind,
            title=title.strip(),
            body=body_text,
        )
    except OSError as exc:
        log.error(
            "sub_agent_relay: failed to write surface for %s: %s",
            instance_id,
            exc,
        )
        return JSONResponse(
            {"error": "failed to write surface"}, status_code=500
        )

    _append_event(
        mind_dir=deps.mind_dir,
        instance_id=instance_id,
        kind=kind,
        title=title.strip(),
        surface_path=surface_path,
    )

    log.info(
        "sub_agent_relay: accepted %s/%s from %s -> %s",
        kind,
        title.strip()[:60],
        instance_id,
        surface_path.name,
    )
    return JSONResponse(
        {"ok": True, "surface": surface_path.name},
        status_code=202,
    )


__all__ = [
    "SubAgentRelayDeps",
    "handle_relay",
    "make_deps",
    "ALLOWED_KINDS",
    "MAX_TITLE_CHARS",
    "MAX_BODY_CHARS",
    "RATE_LIMIT_MAX",
    "RATE_LIMIT_WINDOW_S",
]
