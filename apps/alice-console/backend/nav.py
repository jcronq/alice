"""Nav-redesign prototype endpoints (Tasks / Activity / Pages / About you).

Read-only. Mounted by ``main.py`` via ``build_router``; kept in its own
module so the prototype doesn't churn ``main.py``.

Tasks vs Activity — disjoint BY CONSTRUCTION over the SM v2 task store
(``$ALICE_MIND/inner/tasks/task-*/task.yaml``):

* **Tasks** = things for the *user*: open ``kind: woy`` tasks
  ("Waiting on you" decisions) + open ``actor: jason`` tasks (to-dos).
* **Activity** = everything else that's open = what *Alice* is doing:
  in flight (building / validating / reviewing / selected / ready),
  blocked, and a count of the draft backlog.

``mine(task)`` is the single predicate; Activity is its complement.
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import httpx
import yaml
from fastapi import APIRouter, Depends, HTTPException

CLOSED = {"done", "rejected"}
IN_FLIGHT = ["building", "validating", "reviewing", "review", "ready", "selected"]
STALE_AFTER = timedelta(hours=48)  # in-flight but untouched this long → "Stalled"
# Subscription usage. Fetched SERVER-SIDE only; the OAuth token never
# leaves this process. URL is overridable so the local prototype can
# point it at a fake (same pattern as ALICE_CONSOLE_STATUS_SITE_URL).
USAGE_URL = os.environ.get("ALICE_CONSOLE_USAGE_URL", "https://api.anthropic.com/api/oauth/usage")
USAGE_TTL_S = 300
_usage_cache: dict[str, Any] = {"at": 0.0, "data": None}
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,80}$")


def _load_tasks(tasks_dir: Path) -> list[dict[str, Any]]:
    out = []
    for f in sorted(tasks_dir.glob("task-*/task.yaml")):
        try:
            d = yaml.safe_load(f.read_text()) or {}
        except Exception:  # a few legacy task.yaml files are malformed
            continue
        if not isinstance(d, dict) or d.get("status") in CLOSED:
            continue
        out.append(d)
    return out


def mine(t: dict[str, Any], user: str) -> bool:
    return t.get("kind") == "woy" or t.get("actor") == user


def _row(t: dict[str, Any]) -> dict[str, Any]:
    title = t.get("title") or ""
    if t.get("kind") == "woy" and t.get("verb"):
        title = f"{t['verb']} {t.get('target') or ''}".strip()
    return {
        "id": t.get("id"), "title": title, "status": t.get("status"),
        "actor": t.get("actor"), "context": t.get("context") or "",
        "updated": str(t.get("updated") or t.get("created") or ""),
        "tags": [x for x in (t.get("tags") or []) if isinstance(x, str)][:4],
    }


def _by_updated(rows: list[dict]) -> list[dict]:
    return sorted(rows, key=lambda r: r["updated"], reverse=True)


def _stale(row: dict, now: datetime) -> bool:
    try:
        return now - datetime.fromisoformat(row["updated"].replace("Z", "+00:00")) > STALE_AFTER
    except ValueError:
        return False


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


def build_router(require_session: Callable, alice_mind: Path, status_site_url: str) -> APIRouter:
    r = APIRouter(prefix="/api/nav")
    tasks_dir = alice_mind / "inner/tasks"

    @r.get("/tasks")
    async def tasks(s: dict = Depends(require_session)) -> dict:
        user = s.get("u", "jason")
        ts = [t for t in _load_tasks(tasks_dir) if mine(t, user)]
        return {
            "waiting": _by_updated([_row(t) for t in ts if t.get("kind") == "woy"]),
            "todos": _by_updated([_row(t) for t in ts if t.get("kind") != "woy"]),
        }

    @r.get("/activity")
    async def activity(s: dict = Depends(require_session)) -> dict:
        user = s.get("u", "jason")
        ts = [t for t in _load_tasks(tasks_dir) if not mine(t, user)]
        order = {st: i for i, st in enumerate(IN_FLIGHT)}
        now = datetime.now(timezone.utc)
        inflight = [_row(t) for t in ts if t.get("status") in order]
        inflight = sorted(_by_updated(inflight), key=lambda x: order[x["status"]])
        return {
            "running": [x for x in inflight if not _stale(x, now)],
            "stalled": [x for x in inflight if _stale(x, now)],
            "blocked": _by_updated([_row(t) for t in ts if t.get("status") == "blocked"]),
            "backlog": sum(1 for t in ts if t.get("status") == "draft"),
        }

    @r.get("/pages")
    async def pages(_s: dict = Depends(require_session)) -> dict:
        try:
            async with httpx.AsyncClient(base_url=status_site_url, timeout=5) as c:
                raw = (await c.get("/pages.json")).json()
        except Exception:
            return {"pages": [], "error": "status site unreachable"}
        vis = [{"slug": p["slug"], "title": p.get("title") or p["slug"]}
               for p in raw if isinstance(p, dict) and p.get("slug")
               and not p.get("hidden") and p["slug"] != "index"]
        return {"pages": vis, "hidden": sum(1 for p in raw if isinstance(p, dict) and p.get("hidden"))}

    @r.get("/page/{slug}")
    async def page(slug: str, _s: dict = Depends(require_session)) -> dict:
        if not SLUG_RE.match(slug):
            raise HTTPException(400, "bad slug")
        async with httpx.AsyncClient(base_url=status_site_url, timeout=5) as c:
            resp = await c.get(f"/{slug}.md")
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
            return {"exists": False, "path": str(path)}
        fm, body = _split_frontmatter(path.read_text())
        mtime = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
        return {
            "exists": True, "path": f"cortex-memory/people/{user}.md",
            "title": fm.get("title") or user, "updated": str(fm.get("updated") or mtime),
            "markdown": body, "editable": False,  # writes need vault_lock EXCLUSIVE — not built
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
