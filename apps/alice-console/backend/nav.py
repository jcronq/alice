"""Primary-nav endpoints: Tasks / Activity / Pages / About you / usage.

Mounted by ``main.py`` via ``build_router``.

Tasks and Activity are NOT a second model of Alice's work. They read the
status site's own Overview tiers — the same ``your_todo`` / ``in_flight`` /
``blocked`` / ``done_today`` sections :8095 renders — from the snapshot
frame its existing ``GET /api/events`` SSE stream sends first (keyed with
the shared status key the Chat tab already uses). One fetch, cached
``SNAPSHOT_TTL_S``, then the connection is dropped.

* **Tasks** (yours) = ``your_todo``: kind=woy tasks, PRs / designs waiting
  for your review, asks, and the hand-written / review-TODO bullets.
* **Activity** (Alice's) = ``in_flight`` (running agents, in-flight
  pipeline issues, open surfaces) + ``blocked`` + ``done_today``.

The status site splits those tiers by who owns the next action, so the
two views are disjoint by construction.

Done / Snooze on a waiting-on-you task go through the status site's
existing ``POST /api/woy/action`` (``task-close`` / ``task-snooze``), so
the task store + item thread update exactly as they do from :8095.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx
import yaml
from fastapi import APIRouter, Body, Depends, HTTPException

SNAPSHOT_TTL_S = 10.0
# Subscription usage. Fetched SERVER-SIDE only; the OAuth token never
# leaves this process. URL is overridable so local verify scripts can
# point it at a fake (same pattern as ALICE_CONSOLE_STATUS_SITE_URL).
USAGE_URL = os.environ.get("ALICE_CONSOLE_USAGE_URL", "https://api.anthropic.com/api/oauth/usage")
USAGE_TTL_S = 300
_usage_cache: dict[str, Any] = {"at": 0.0, "data": None}
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,80}$")
TASK_ID_RE = re.compile(r"^task-\d{4,}$")
TASK_ACTIONS = {"done": "task-close", "snooze": "task-snooze"}
# Top-level "- [ ] **Title**: detail" bullets in the status site's
# hand-zone markdown (waiting-on-you.md / external-todos.md / review-TODOs).
_BULLET_RE = re.compile(r"^- (?:\[[ xX]\] )?\*\*(?P<title>.+?)\*\*:?\s*(?P<detail>.*)$")


class SnapshotUnavailable(Exception):
    pass


def bullets(md: str) -> list[dict[str, str]]:
    """Top-level bold-title bullets → ``[{title, detail}]``.

    Continuation lines (indented) are folded into the detail. Anything
    that isn't a bold-title bullet (headings, footers) is ignored.
    """
    out: list[dict[str, str]] = []
    for line in (md or "").splitlines():
        m = _BULLET_RE.match(line)
        if m:
            out.append({"title": m["title"].strip(), "detail": m["detail"].strip()})
        elif out and line.startswith(("  ", "\t")) and line.strip():
            out[-1]["detail"] = (out[-1]["detail"] + " " + line.strip()).strip()
    return out


def _review_row(r: dict) -> dict:
    return {
        "title": r.get("title") or "", "link": r.get("link") or "",
        "repo": r.get("repo") or "", "number": r.get("number"),
        "age_seconds": r.get("age_seconds"), "ci": r.get("ci") or "",
    }


def tasks_view(snap: dict) -> dict:
    """``your_todo`` section → the Tasks view payload."""
    yt = (snap.get("sections") or {}).get("your_todo") or {}
    cards = [c for c in yt.get("your_todo_cards") or [] if isinstance(c, dict)]
    waiting = [{
        "id": c.get("id") or "", "slug": c.get("slug") or "", "title": c.get("title") or "",
        "detail": c.get("detailsExcerpt") or "", "when": c.get("when") or "",
        "kind": c.get("kind") or "",
        "actionable": c.get("kind") == "woy" and bool(TASK_ID_RE.match(str(c.get("id") or ""))),
    } for c in cards]
    seen = {w["title"].strip().lower() for w in waiting}
    notes = [b for b in bullets(yt.get("your_todo_md") or "") if b["title"].strip().lower() not in seen]
    notes += bullets(yt.get("external_todos_md") or "")
    reviews = [_review_row(r) for r in (yt.get("prs") or []) + (yt.get("design_review") or [])
               if isinstance(r, dict)]
    return {
        "available": True, "ts": snap.get("ts"),
        "waiting": waiting, "notes": notes, "reviews": reviews,
        "count": len(waiting) + len(notes) + len(reviews),
    }


def _pipeline_row(r: dict) -> dict:
    return {
        "title": r.get("title") or "", "link": r.get("link") or "", "repo": r.get("repo") or "",
        "number": r.get("number"), "state": r.get("state") or "",
        "age_seconds": r.get("age_seconds"), "reason": r.get("blocked_reason") or "",
    }


def activity_view(snap: dict) -> dict:
    """``in_flight`` + ``blocked`` + ``done_today`` → the Activity payload."""
    sec = snap.get("sections") or {}
    inf = sec.get("in_flight") or {}
    running = [{
        "id": r.get("task_id") or "", "title": r.get("title") or "", "state": r.get("state") or "",
        "agents": r.get("agent_count") or 0, "elapsed": r.get("elapsed") or "",
        "repo": r.get("repo") or "", "issue": r.get("issue") or "",
    } for r in inf.get("running") or [] if isinstance(r, dict)]
    surfaces = [{
        "label": s.get("label") or s.get("slug") or "", "type": s.get("type") or "",
        "preview": s.get("preview") or "", "age_seconds": s.get("age_seconds"),
    } for s in inf.get("surfaces") or [] if isinstance(s, dict)]
    pipeline = [_pipeline_row(r) for r in inf.get("pipeline") or [] if isinstance(r, dict)]
    blocked = [_pipeline_row(r) for r in (sec.get("blocked") or {}).get("rows") or [] if isinstance(r, dict)]
    dt = sec.get("done_today") or {}
    done = [{"title": p.get("title") or "", "link": p.get("link") or p.get("url") or "",
             "repo": p.get("repo") or "", "number": p.get("number")}
            for p in dt.get("prs") or [] if isinstance(p, dict)]
    done += [{"title": a.get("text") or "", "link": "", "repo": "", "number": None}
             for a in dt.get("asks_resolved") or [] if isinstance(a, dict)]
    return {
        "available": True, "ts": snap.get("ts"),
        "running": running, "pipeline": pipeline, "surfaces": surfaces,
        "blocked": blocked, "done_today": done,
        "live": len(running) + len(pipeline) + len(surfaces),
    }


def _oauth_token(home: Path) -> str | None:
    try:
        return json.loads((home / ".claude/.credentials.json").read_text())["claudeAiOauth"]["accessToken"]
    except Exception:
        return None


def _window(d: Any) -> dict | None:
    if not isinstance(d, dict) or d.get("utilization") is None:
        return None
    return {"used_pct": float(d["utilization"]), "resets_at": d.get("resets_at")}


def _split_frontmatter(text: str) -> tuple[dict, str]:
    if text.startswith("---\n"):
        end = text.find("\n---", 4)
        if end != -1:
            try:
                fm = yaml.safe_load(text[4:end]) or {}
            except Exception:
                fm = {}
            body = text[end + 4:].lstrip("\n")
            # Some vault notes carry a second, stray metadata block before
            # the first heading (memory-worker merge artefact) — hide it too.
            m = re.match(r"(?s)((?:(?!^#\s).)*?)^---[ \t]*$\n?", body, re.M)
            if m and "\n# " not in "\n" + m.group(1):
                body = body[m.end():].lstrip("\n")
            body = re.sub(r"\A(?:[A-Za-z_]+:[^\n]*\n|\s*\n)+(?=#)", "", body)
            return (fm if isinstance(fm, dict) else {}), body
    return {}, text


def build_router(require_session: Callable, alice_mind: Path, status_site_url: str,
                 status_key: Callable[[], str]) -> APIRouter:
    r = APIRouter(prefix="/api/nav")
    cache: dict[str, Any] = {"at": 0.0, "snap": None}
    lock = asyncio.Lock()

    async def snapshot() -> dict:
        async with lock:
            if cache["snap"] is not None and time.monotonic() - cache["at"] < SNAPSHOT_TTL_S:
                return cache["snap"]
            key = status_key()
            if not key:
                raise SnapshotUnavailable("no status-site key on this host")
            snap: Any = None
            try:
                async with httpx.AsyncClient(base_url=status_site_url,
                                             timeout=httpx.Timeout(10.0, read=15.0)) as c:
                    async with c.stream("GET", "/api/events", params={"k": key}) as resp:
                        if resp.status_code != 200:
                            raise SnapshotUnavailable(f"status site answered {resp.status_code}")
                        async for line in resp.aiter_lines():
                            if line.startswith("data:"):
                                snap = json.loads(line[5:])
                                break
            except SnapshotUnavailable:
                raise
            except (httpx.HTTPError, ValueError) as e:
                raise SnapshotUnavailable(f"status site unreachable ({type(e).__name__})") from e
            if not isinstance(snap, dict) or snap.get("type") != "snapshot":
                raise SnapshotUnavailable("no snapshot from the status site")
            cache.update(at=time.monotonic(), snap=snap)
            return snap

    @r.get("/tasks")
    async def tasks(_s: dict = Depends(require_session)) -> dict:
        try:
            return tasks_view(await snapshot())
        except SnapshotUnavailable as e:
            return {"available": False, "reason": str(e), "waiting": [], "notes": [], "reviews": [], "count": 0}

    @r.get("/activity")
    async def activity(_s: dict = Depends(require_session)) -> dict:
        try:
            return activity_view(await snapshot())
        except SnapshotUnavailable as e:
            return {"available": False, "reason": str(e), "running": [], "pipeline": [],
                    "surfaces": [], "blocked": [], "done_today": [], "live": 0}

    @r.post("/task-action")
    async def task_action(body: dict = Body(...), _s: dict = Depends(require_session)) -> dict:
        task_id = str(body.get("task_id") or "")
        action = TASK_ACTIONS.get(str(body.get("action") or ""))
        if not TASK_ID_RE.match(task_id) or not action:
            raise HTTPException(400, "bad task_id or action")
        key = status_key()
        if not key:
            raise HTTPException(503, "no status-site key on this host")
        try:
            async with httpx.AsyncClient(base_url=status_site_url, timeout=15) as c:
                resp = await c.post("/api/woy/action", json={"key": key, "action": action, "task_id": task_id})
        except httpx.HTTPError as e:
            raise HTTPException(502, f"status site unreachable ({type(e).__name__})") from e
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if resp.status_code != 200:
            msg = data.get("error") if isinstance(data, dict) else None
            raise HTTPException(resp.status_code if resp.status_code < 500 else 502,
                                str(msg or f"status site answered {resp.status_code}"))
        cache["snap"] = None  # next Tasks read reflects the change
        return {"ok": True, "task_id": task_id, "action": action}

    @r.get("/pages")
    async def pages(_s: dict = Depends(require_session)) -> dict:
        try:
            async with httpx.AsyncClient(base_url=status_site_url, timeout=5) as c:
                raw = (await c.get("/pages.json")).json()
        except Exception:
            return {"pages": [], "error": "status site unreachable"}
        if not isinstance(raw, list):
            return {"pages": [], "error": "bad pages.json"}
        vis = [{"slug": p["slug"], "title": p.get("title") or p["slug"]}
               for p in raw if isinstance(p, dict) and isinstance(p.get("slug"), str)
               and SLUG_RE.match(p["slug"]) and not p.get("hidden") and p["slug"] != "index"]
        return {"pages": vis, "hidden": sum(1 for p in raw if isinstance(p, dict) and p.get("hidden"))}

    @r.get("/page/{slug}")
    async def page(slug: str, _s: dict = Depends(require_session)) -> dict:
        if not SLUG_RE.match(slug):
            raise HTTPException(400, "bad slug")
        try:
            async with httpx.AsyncClient(base_url=status_site_url, timeout=5) as c:
                resp = await c.get(f"/{slug}.md")
        except httpx.HTTPError as e:
            raise HTTPException(502, "status site unreachable") from e
        if resp.status_code != 200:
            raise HTTPException(404, "no such page")
        return {"slug": slug, "markdown": resp.text}

    @r.get("/about-me")
    async def about_me(s: dict = Depends(require_session)) -> dict:
        user = s.get("u", "jason")
        if not SLUG_RE.match(user):
            raise HTTPException(400, "bad user")
        path = alice_mind / "cortex-memory/people" / f"{user}.md"
        if not path.is_file():
            return {"exists": False, "path": f"cortex-memory/people/{user}.md"}
        fm, body = _split_frontmatter(path.read_text())
        mtime = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
        return {
            "exists": True, "path": f"cortex-memory/people/{user}.md",
            "title": fm.get("title") or user, "updated": str(fm.get("updated") or mtime),
            "markdown": body,
        }

    @r.get("/usage")
    async def usage(_s: dict = Depends(require_session)) -> dict:
        """Anthropic subscription usage — 7-day and 5-hour windows.

        Response: ``{available, seven_day: {used_pct, resets_at}|null,
        five_hour: {...}|null, fetched_at}``. Cached USAGE_TTL_S.
        """
        if _usage_cache["data"] and time.time() - _usage_cache["at"] < USAGE_TTL_S:
            return _usage_cache["data"]
        token = _oauth_token(Path.home())
        if not token:
            return {"available": False, "reason": "no Claude credentials on this host"}
        try:
            async with httpx.AsyncClient(timeout=8) as c:
                resp = await c.get(USAGE_URL, headers={
                    "Authorization": f"Bearer {token}", "anthropic-beta": "oauth-2025-04-20"})
            resp.raise_for_status()
            raw = resp.json()
        except Exception as e:
            return {"available": False, "reason": f"usage fetch failed: {type(e).__name__}"}
        data = {"available": True, "seven_day": _window(raw.get("seven_day")),
                "five_hour": _window(raw.get("five_hour")),
                "fetched_at": datetime.now(timezone.utc).isoformat()}
        _usage_cache.update(at=time.time(), data=data)
        return data

    return r
