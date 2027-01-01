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
* **Activity** (Alice's) = what the owner asked for (``in_flight.asked``, the
  status site's ``sources/asked.py``) + the rest of ``in_flight`` (Speaking's
  background workers, running agents, in-flight pipeline issues, open
  surfaces) + ``blocked`` +
  ``done_today`` (finished workers with PR links, merged PRs, asks), plus
  a read-only "Waiting on you" echo of the Tasks cards. Pipeline / blocked
  rows nobody has touched for a week with no worker on them move to
  ``stale`` (collapsed in the UI, with the reason).

The status site splits those tiers by who owns the next action, so the
two views are disjoint by construction (Activity's "Waiting on you" is a
read-only pointer at the Tasks list, not a second copy you act on).

Done / Snooze on a waiting-on-you task go through the status site's
existing ``POST /api/woy/action`` (``task-close`` / ``task-snooze``), so
the task store + item thread update exactly as they do from :8095.
On a structured ask (``kind: "ask"``) they go to
``POST /api/todos/<id>/resolve`` / ``/snooze`` instead.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx
import yaml
from fastapi import APIRouter, Body, Depends, HTTPException, Response

from . import model_notes as _model_notes, parts

SNAPSHOT_TTL_S = 10.0
# Subscription usage. Fetched SERVER-SIDE only; the OAuth token never
# leaves this process. URL is overridable so local verify scripts can
# point it at a fake (same pattern as ALICE_CONSOLE_STATUS_SITE_URL).
USAGE_URL = os.environ.get("ALICE_CONSOLE_USAGE_URL", "https://api.anthropic.com/api/oauth/usage")
USAGE_TTL_S = 300            # hard floor: ≤1 upstream request per 5 min, success or failure
USAGE_BACKOFF_MIN_S = 300    # first failure → wait 5 min, doubling …
USAGE_BACKOFF_MAX_S = 3600   # … up to 1 h (a 429 Retry-After wins)
# Claude Code credential files, tried in order; the first whose access token
# hasn't expired is used. Colon-separated, ~ expanded. Default: the alice
# container's ~/.claude (bind-mounted at ~/.alice-claude on aimax1, refreshed
# by Alice's own Claude Code), then this host's ~/.claude. After those,
# CLAUDE_CODE_OAUTH_TOKEN (process env, then ALICE_CONSOLE_ENV_FILE).
# No refresh-token exchange here: rotating the shared refresh token would
# log Alice's own sessions out.
USAGE_CREDENTIALS_DEFAULT = "~/.alice-claude/.credentials.json:~/.claude/.credentials.json"
log = logging.getLogger("alice-console.usage")
_now = time.monotonic  # patched in tests
# good: last successful payload; attempt_at: when the last upstream request
# was sent (monotonic); failures: consecutive failed requests; next_at: no
# request before this; reason: why the last attempt failed; rejected:
# token fingerprint → when Anthropic answered 401/403 for it.
_USAGE_FRESH = {"good": None, "attempt_at": float("-inf"), "failures": 0, "next_at": 0.0,
                "reason": "", "rejected": {}}
_usage_state: dict[str, Any] = {**_USAGE_FRESH, "rejected": {}}
_usage_lock = asyncio.Lock()


def _usage_reset() -> None:
    """Forget cached usage + backoff (tests; a fresh lock per event loop)."""
    global _usage_lock
    _usage_state.update(_USAGE_FRESH, rejected={})
    _usage_lock = asyncio.Lock()


SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,80}$")
# Page images published under the status site's assets/ (same shape the
# status site serves; images only).
ASSET_RE = re.compile(r"^(?:[A-Za-z0-9][A-Za-z0-9_-]{0,79}/){0,3}[A-Za-z0-9][A-Za-z0-9_.-]{0,119}\.(png|jpe?g|gif|webp)$")
ASSET_TYPES = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}
TASK_ID_RE = re.compile(r"^task-\d{4,}$")
TASK_ACTIONS = {"done": "task-close", "snooze": "task-snooze"}
# Structured asks (``waiting-ask``) are addressed by their ask id and go
# through the status site's ``/api/todos/<id>/{resolve,snooze}`` routes.
ASK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
ASK_ACTIONS = {"done": ("resolve", {"resolution": "resolved"}), "snooze": ("snooze", {})}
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
        "slug": r.get("slug") or "", "title": r.get("title") or "",
        "summary": r.get("summary") or "", "asked_at": r.get("asked_at") or "",
        "link": r.get("link") or "",
    }


DONE_REVIEWS_MAX = 1000
NO_REVIEWS: dict[str, Any] = {"waiting": [], "done": [], "done_total": 0}


def review_pages(raw: Any, done: int) -> dict[str, Any]:
    """Status-site ``/api/review-items`` → the review part of Pages: all that
    wait for an answer, and the ``done`` newest of the settled ones."""
    rows = [{"slug": i["slug"], "title": str(i.get("title") or i["slug"]),
             "state": str(i.get("state") or ""), "at": _num(i.get("at"))}
            for i in (raw.get("items") if isinstance(raw, dict) else None) or []
            if isinstance(i, dict) and isinstance(i.get("slug"), str) and SLUG_RE.match(i["slug"])]
    settled = [i for i in rows if i["state"] != "waiting"]
    return {"waiting": [i for i in rows if i["state"] == "waiting"],
            "done": settled[:max(0, min(done, DONE_REVIEWS_MAX))], "done_total": len(settled)}


def _links(raw: Any) -> list[dict[str, str]]:
    """Card ``links`` (``[{label, url}]``) → http(s)-only, label defaulted."""
    out: list[dict[str, str]] = []
    for ln in raw if isinstance(raw, list) else []:
        if not isinstance(ln, dict):
            continue
        url = str(ln.get("url") or "").strip()
        if re.match(r"^https?://\S+$", url):
            out.append({"label": str(ln.get("label") or "").strip() or "Open →", "url": url})
    return out


def _actionable(c: dict) -> bool:
    cid = str(c.get("id") or "")
    if c.get("kind") == "woy":
        return bool(TASK_ID_RE.match(cid))
    return c.get("kind") == "ask" and bool(ASK_ID_RE.match(cid))


def viewer_of(s: dict | None) -> str:
    """'' = the owner (sees every item); else the household principal's id.

    Real sessions always carry ``role`` + ``p`` (main._session_payload);
    a test override of ``require_session`` with no role is the owner."""
    s = s or {}
    return "" if str(s.get("role") or "owner") == "owner" else str(s.get("p") or "?")


def can_see(card: dict, viewer: str) -> bool:
    """Owner: everything. Household: only items marked ``for: <their id>``."""
    return not viewer or str(card.get("for") or "").strip().lower() == viewer


def _cards(snap: dict, viewer: str = "") -> list[dict]:
    yt = (snap.get("sections") or {}).get("your_todo") or {}
    return [c for c in yt.get("your_todo_cards") or []
            if isinstance(c, dict) and can_see(c, viewer)]


ABOUT_EXCERPT_MAX = 300
ABOUT_TEXT_MAX = 4000


def resolve_about(snap: dict, kind: str, item_id: str, viewer: str = "") -> dict | None:
    """The todo a chat message is about, looked up in the caller's OWN Tasks
    list (so nobody can reference an item they can't see, and the title /
    body come from the status site, not the browser).

    ``kind``: the card's kind (``ask`` / ``woy``; ``task`` accepted for woy).
    → ``{kind: ask|task, id, title, excerpt, text}`` or None."""
    want = "ask" if kind == "ask" else "woy" if kind in ("woy", "task") else None
    if not want or not item_id:
        return None
    for c in _cards(snap, viewer):
        if str(c.get("id") or "") == item_id and (c.get("kind") or "") == want:
            title = " ".join(str(c.get("title") or "").split()) or item_id
            detail = str(c.get("detailsExcerpt") or "").strip()
            return {
                "kind": "ask" if want == "ask" else "task", "id": item_id, "title": title[:200],
                "excerpt": " ".join(detail.split())[:ABOUT_EXCERPT_MAX],
                "text": (f"{title}\n\n{detail}" if detail else title)[:ABOUT_TEXT_MAX],
            }
    return None


def tasks_view(snap: dict, viewer: str = "") -> dict:
    """``your_todo`` section → the Tasks view payload, scoped to ``viewer``
    (see :func:`viewer_of`): household members get only their own items."""
    yt = (snap.get("sections") or {}).get("your_todo") or {}
    cards = _cards(snap, viewer)
    waiting = [{
        "id": c.get("id") or "", "slug": c.get("slug") or "", "title": c.get("title") or "",
        "detail": c.get("detailsExcerpt") or "", "when": c.get("when") or "",
        "kind": c.get("kind") or "",
        "links": _links(c.get("links")),
        "actionable": _actionable(c),
    } for c in cards]
    if viewer:   # hand-zone bullets + reviews are the owner's
        return {"available": True, "ts": snap.get("ts"), "waiting": waiting, "notes": [],
                "reviews": [], "count": len(waiting)}
    seen = {w["title"].strip().lower() for w in waiting}
    notes = [b for b in bullets(yt.get("your_todo_md") or "") if b["title"].strip().lower() not in seen]
    notes += bullets(yt.get("external_todos_md") or "")
    # What Alice put in front of him; each opens its page (/review/<slug>).
    # A status site from before ``reviews`` sends pull requests instead: not his.
    reviews = [_review_row(r) for r in yt.get("reviews") or [] if isinstance(r, dict)]
    return {
        "available": True, "ts": snap.get("ts"),
        "waiting": waiting, "notes": notes, "reviews": reviews,
        "count": len(waiting) + len(notes) + len(reviews),
    }


# ─── the iPhone app's menu (jcronq/alice-ios) ───
# The app is only the frame around these views; what it lists is decided here.
# (view, title, SF Symbol). A view is listed as soon as index.html has a panel of
# that name, so one that comes later ("secrets") needs nothing in the app.
APP_MENU = (
    ("chat", "Chat", "bubble.left"), ("tasks", "Tasks", "checklist"),
    ("activity", "Activity", "waveform.path.ecg"), ("pages", "Pages", "doc.text"),
    ("secrets", "Secrets", "key"),
)
APP_SETTINGS = (
    ("account", "Profile & sign-in", "person.crop.circle"), ("about", "What Alice knows about you", "person.text.rectangle"),
    ("model-notes", "Model notes", "note.text"), ("config", "Config", "slider.horizontal.3"),
    ("services", "Services", "server.rack"), ("inference", "Inference", "cpu"),
    ("models", "Models", "square.stack.3d.up"), ("credentials", "Credentials", "lock"),
)
APP_HOUSEHOLD = {"chat", "tasks", "account"}
INDEX_HTML = Path(__file__).resolve().parents[1] / "frontend" / "index.html"
_PANEL_RE = re.compile(r'data-panel="([a-z0-9-]+)"')


def app_menu(panels: set[str], tasks: dict | None, viewer: str = "") -> dict:
    """What the app's sheet lists. ``count``: how many things wait for this
    person there; each one counts once, a review under Pages, where it opens.
    ``tasks``: a :func:`tasks_view`; None = not known just now, so no numbers."""
    waits: dict[str, int] = {}
    if tasks:
        waits = {"tasks": tasks["count"] - len(tasks["reviews"]), "pages": len(tasks["reviews"])}

    def rows(entries: tuple) -> list[dict]:
        return [{"id": v, "title": t, "icon": i, "path": f"/#{v}", "count": waits.get(v, 0)}
                for v, t, i in entries if v in panels and (not viewer or v in APP_HOUSEHOLD)]

    return {"menu": rows(APP_MENU), "settings": rows(APP_SETTINGS), "known": tasks is not None}


def _pipeline_row(r: dict) -> dict:
    return {
        "title": r.get("title") or "", "link": r.get("link") or "", "repo": r.get("repo") or "",
        "number": r.get("number"), "state": r.get("state") or "",
        "age_seconds": r.get("age_seconds"), "reason": r.get("blocked_reason") or "",
    }


def _num(v: Any) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _worker_prs(raw: Any) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for p in raw if isinstance(raw, list) else []:
        if not isinstance(p, dict):
            continue
        url = str(p.get("url") or "").strip()
        if re.match(r"^https://github\.com/\S+$", url):
            out.append({"url": url, "label": str(p.get("label") or "").strip() or "PR",
                        "repo": str(p.get("repo") or "")})
    return out


# A pipeline row is "stale" once nothing has touched it for a week AND
# nothing is working it: the status site's liveness check found no worker
# ("worker vanished — …"), or it still claims an in-flight state. Stale
# rows leave the live lists for a collapsed "Stale" group.
STALE_AFTER_S = 7 * 86400
_GONE_RE = re.compile(r"worker vanished|no live signal|worker gone", re.I)
_BOLD_HEAD_RE = re.compile(r"^\s*(?:[-*]\s+)?(?:\[[ xX]\]\s+)?\*\*(.+?)\*\*")
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")


def _days(sec: float) -> str:
    return f"{int(sec // 86400)}d"


def stale_reason(row: dict, inflight: bool = False) -> str:
    """Why an Activity pipeline/blocked row is stale (``""`` = still live)."""
    age = _num(row.get("age_seconds"))
    if age is None or age < STALE_AFTER_S:
        return ""
    reason = str(row.get("reason") or "")
    if _GONE_RE.search(reason):
        return f"{reason} · untouched {_days(age)}"
    if inflight:
        return f"no worker activity for {_days(age)}"
    return ""


def ask_title(text: str) -> str:
    """Ask markdown → its plain verb title: the bold headline
    (``**Turn off X**: …`` → ``Turn off X``), else the headline up to its
    first colon; links collapse to their label, emphasis marks dropped."""
    head = next((ln.strip() for ln in str(text or "").splitlines() if ln.strip()), "")
    m = _BOLD_HEAD_RE.match(head)
    title = m.group(1) if m else head.split(": ", 1)[0]
    title = _MD_LINK_RE.sub(r"\1", title)
    return re.sub(r"[*_`]+", "", title).strip().rstrip(":").strip()


def _ask_key(title: str) -> str:
    return " ".join(re.sub(r"[^0-9a-z]+", " ", title.lower()).split())


def done_asks(raw: Any) -> list[dict]:
    """``done_today.asks_resolved`` → compact done items: plain ``title``
    plus the full markdown (``md``) for tap-to-expand. Re-posted versions
    of one ask (same normalized title) show once — the first, newest."""
    out: list[dict] = []
    seen: set[str] = set()
    for a in raw if isinstance(raw, list) else []:
        if not isinstance(a, dict):
            continue
        text = str(a.get("text") or "").strip()
        full = str(a.get("md") or text).strip()
        title = str(a.get("title") or "").strip() or ask_title(text) or "(unnamed ask)"
        key = _ask_key(title)
        if key in seen:
            continue
        seen.add(key)
        out.append({"kind": "ask", "id": str(a.get("id") or ""), "title": title,
                    "md": full if full != title else "", "link": "", "repo": "", "number": None})
    return out


def _said(raw: Any) -> list[dict]:
    """``[{at, text}]`` as sent, without what isn't one."""
    return [{"at": _num(p.get("at")), "text": str(p["text"])}
            for p in (raw if isinstance(raw, list) else [])
            if isinstance(p, dict) and p.get("text") and _num(p.get("at")) is not None]


ASKED_STATES = ("working", "paused", "written", "not_started", "live")


def asked_rows(raw: Any, jobs: dict[str, dict]) -> list[dict]:
    """``in_flight.asked`` → what the owner asked for, each with the running
    job that does it (``jobs``: by handle)."""
    out = []
    for a in raw if isinstance(raw, list) else []:
        if not isinstance(a, dict) or a.get("state") not in ASKED_STATES:
            continue
        job = next((jobs[str(h)] for h in reversed(a.get("jobs") or []) if str(h) in jobs), None) \
            if a["state"] == "working" else None
        out.append({
            "id": str(a.get("id") or ""), "title": str(a.get("title") or "A request"), "state": a["state"],
            **{k: _num(a.get(k)) for k in ("asked_at", "started_at", "changed_at")},
            **{k: str(a.get(k) or "") for k in ("words", "will_have", "left", "waits_for")},
            "steps": _said(a.get("steps")),
            "links": _worker_prs([{"url": u, "label": "Pull request"} for u in a.get("links") or []
                                  if "/pull/" in str(u)])
            + [{"url": u, "label": "Open it", "repo": ""} for u in a.get("links") or []
               if str(u).startswith("https://") and "/pull/" not in str(u)],
            "job": {k: job[k] for k in ("title", "started_at", "last_active_at", "progress")} if job else None,
        })
    return out


def activity_view(snap: dict, now: float | None = None) -> dict:
    """``in_flight`` + ``blocked`` + ``done_today`` (+ waiting-on-you asks)
    → the Activity payload.

    ``workers`` = Speaking's in-process background workers (``bg-<hex>``,
    status-site ``in_flight.workers``) — most of Alice's actual work.
    ``done_workers`` = the ones that finished today, with their PR links
    (any repo). ``waiting`` = the Waiting-on-you cards, so "what's in
    flight?" and "what's stuck on me?" are answered in one place.
    """
    now = time.time() if now is None else now
    sec = snap.get("sections") or {}
    inf = sec.get("in_flight") or {}
    raw_asked = inf.get("asked")
    # Job → the requests it does, by their titles.
    asked_for: dict[str, list[str]] = {}
    for a in raw_asked if isinstance(raw_asked, list) else []:
        if not isinstance(a, dict) or a.get("state") == "not_started":
            continue   # a job may be meant for it already
        for h in a.get("jobs") or []:
            asked_for.setdefault(str(h), []).append(str(a.get("title") or ""))
    workers = []
    for w in inf.get("workers") or []:
        if not isinstance(w, dict):
            continue
        started = _num(w.get("started_at"))
        workers.append({
            "handle": str(w.get("handle") or ""), "title": str(w.get("title") or "Background task"),
            "started_at": started, "steers": int(w.get("steers") or 0),
            "age_seconds": max(0, int(now - started)) if started else None,
            "last_active_at": _num(w.get("last_active_at")), "progress": _said(w.get("progress")),
            "asked": asked_for.get(str(w.get("handle") or ""), []),
        })
    running = [{
        "id": r.get("task_id") or "", "title": r.get("title") or "", "state": r.get("state") or "",
        "agents": r.get("agent_count") or 0, "elapsed": r.get("elapsed") or "",
        "repo": r.get("repo") or "", "issue": r.get("issue") or "",
    } for r in inf.get("running") or [] if isinstance(r, dict)]
    surfaces = [{
        "label": s.get("label") or s.get("slug") or "", "type": s.get("type") or "",
        "preview": s.get("preview") or "", "age_seconds": s.get("age_seconds"),
    } for s in inf.get("surfaces") or [] if isinstance(s, dict)]
    pipeline, blocked, stale = [], [], []
    for src, dest, inflight in ((inf.get("pipeline"), pipeline, True),
                                ((sec.get("blocked") or {}).get("rows"), blocked, False)):
        for r in src or []:
            if not isinstance(r, dict):
                continue
            row = _pipeline_row(r)
            why = stale_reason(row, inflight)
            if why:
                stale.append({**row, "stale_reason": why})
            else:
                dest.append(row)
    dt = sec.get("done_today") or {}
    done_workers = [{
        "handle": str(w.get("handle") or ""), "title": str(w.get("title") or "Background task"),
        "outcome": str(w.get("outcome") or "done"), "finished_at": _num(w.get("finished_at")),
        "duration_seconds": w.get("duration_seconds"), "prs": _worker_prs(w.get("prs")),
        "started_at": _num(w.get("started_at")), "progress": _said(w.get("progress")),
        "asked": asked_for.get(str(w.get("handle") or ""), []),
    } for w in dt.get("workers") or [] if isinstance(w, dict)]
    # A worker's PR that also merged today shows once — on the worker.
    worker_urls = {p["url"].rstrip("/") for w in done_workers for p in w["prs"]}
    done = [{"title": p.get("title") or "", "link": p.get("link") or p.get("url") or "",
             "repo": p.get("repo") or "", "number": p.get("number")}
            for p in dt.get("prs") or [] if isinstance(p, dict)
            and str(p.get("link") or p.get("url") or "").rstrip("/") not in worker_urls]
    done += done_asks(dt.get("asks_resolved"))
    yt = sec.get("your_todo") or {}
    waiting = [{"id": c.get("id") or "", "title": c.get("title") or "", "kind": c.get("kind") or "",
                "when": c.get("when") or ""}
               for c in yt.get("your_todo_cards") or [] if isinstance(c, dict) and c.get("title")]
    return {
        "available": True, "ts": snap.get("ts"),
        # None: a status site from before requests were shown.
        "asked": asked_rows(raw_asked, {w["handle"]: w for w in workers}) if raw_asked is not None else None,
        "workers": workers, "running": running, "pipeline": pipeline, "surfaces": surfaces,
        "blocked": blocked, "stale": stale, "waiting": waiting, "done_workers": done_workers,
        "done_today": done, "live": len(workers) + len(running) + len(pipeline) + len(surfaces),
    }


def _env_file_value(path: Path, key: str) -> str | None:
    try:
        for line in path.read_text().splitlines():
            k, sep, v = line.strip().removeprefix("export ").partition("=")
            if sep and k.strip() == key:
                return v.strip().strip("'\"") or None
    except OSError:
        pass
    return None


def usage_tokens(home: Path, env: dict[str, str] | None = None,
                 now_ms: float | None = None) -> tuple[list[tuple[str, str]], list[str]]:
    """Candidate OAuth tokens → ``([(source, token)] usable, [source] expired)``.

    ``source`` is a label safe to log (a path or env-var name — never the
    token). Credential files whose ``expiresAt`` (epoch ms) has passed are
    skipped; a file without ``expiresAt`` and the env token are assumed live.
    """
    env = os.environ if env is None else env
    now_ms = time.time() * 1000 if now_ms is None else now_ms
    usable: list[tuple[str, str]] = []
    expired: list[str] = []
    paths = env.get("ALICE_CONSOLE_CLAUDE_CREDENTIALS") or USAGE_CREDENTIALS_DEFAULT
    for raw in filter(None, (p.strip() for p in paths.split(":"))):
        path = Path(raw.replace("~", str(home), 1) if raw.startswith("~") else raw)
        try:
            oauth = json.loads(path.read_text())["claudeAiOauth"]
            token = oauth["accessToken"]
        except Exception:
            continue
        if not isinstance(token, str) or not token:
            continue
        exp = oauth.get("expiresAt")
        if isinstance(exp, (int, float)) and exp <= now_ms:
            expired.append(str(path))
        else:
            usable.append((str(path), token))
    env_file = Path(env.get("ALICE_CONSOLE_ENV_FILE") or home / ".config/alice/alice.env")
    tok = env.get("CLAUDE_CODE_OAUTH_TOKEN") or _env_file_value(env_file, "CLAUDE_CODE_OAUTH_TOKEN")
    if tok:
        usable.append(("CLAUDE_CODE_OAUTH_TOKEN", tok))
    return usable, expired


def _retry_after_s(resp: httpx.Response) -> float | None:
    """Seconds from a Retry-After header (delta-seconds or HTTP-date)."""
    val = (resp.headers.get("retry-after") or "").strip()
    if not val:
        return None
    try:
        return max(0.0, float(val))
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime
        return max(0.0, (parsedate_to_datetime(val) - datetime.now(timezone.utc)).total_seconds())
    except Exception:
        return None


class _UsageFailure(Exception):
    def __init__(self, reason: str, retry_after: float | None = None, upstream: bool = True):
        super().__init__(reason)
        self.reason, self.retry_after, self.upstream = reason, retry_after, upstream


def _fp(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()[:16]


async def _fetch_usage(home: Path, st: dict) -> dict:
    """At most ONE upstream request: the first usable token not already
    rejected. A 401/403 marks that token rejected (by fingerprint, so a
    refreshed token in the same file is tried again) and the NEXT attempt
    — after the backoff — uses the next candidate."""
    now = _now()
    rejected = {k: v for k, v in st["rejected"].items() if now - v < USAGE_BACKOFF_MAX_S}
    st["rejected"] = rejected
    tokens, expired = usage_tokens(home)
    live = [(src, tok) for src, tok in tokens if _fp(tok) not in rejected]
    if not live:
        raise _UsageFailure("Claude login on this host expired" if expired or tokens
                            else "no Claude credentials on this host", upstream=False)
    source, token = live[0]
    st["attempt_at"] = _now()  # stamped BEFORE the request goes out
    try:
        async with httpx.AsyncClient(timeout=8) as c:
            resp = await c.get(USAGE_URL, headers={
                "Authorization": f"Bearer {token}", "anthropic-beta": "oauth-2025-04-20"})
    except httpx.HTTPError as e:
        log.warning("usage fetch via %s failed: %s", source, type(e).__name__)
        raise _UsageFailure(f"usage fetch failed: {type(e).__name__}") from e
    log.info("usage fetch via %s → HTTP %s", source, resp.status_code)
    if resp.status_code in (401, 403):
        rejected[_fp(token)] = _now()
        more = len(live) > 1
        raise _UsageFailure("Claude login on this host expired" + (
            " (trying the next saved login shortly)" if more else ""))
    if resp.status_code == 429:
        raise _UsageFailure("Anthropic is rate-limiting the usage check", _retry_after_s(resp))
    if resp.status_code != 200:
        raise _UsageFailure(f"usage fetch failed: HTTP {resp.status_code}")
    try:
        raw = resp.json()
    except ValueError as e:
        raise _UsageFailure("usage fetch failed: bad JSON") from e
    if not isinstance(raw, dict):
        raise _UsageFailure("usage fetch failed: bad JSON")
    return {"available": True, "stale": False, "seven_day": _window(raw.get("seven_day")),
            "five_hour": _window(raw.get("five_hour")),
            "fetched_at": datetime.now(timezone.utc).isoformat()}


def _usage_fallback(st: dict) -> dict:
    """Payload while failing / backing off: last good value marked stale."""
    if st["good"]:
        if not st["reason"]:
            return st["good"]  # last attempt succeeded; still inside its 5 min
        return {**st["good"], "stale": True, "reason": st["reason"]}
    return {"available": False, "reason": st["reason"] or "usage not fetched yet"}


async def get_usage(home: Path) -> dict:
    """Rate-limited, single-flight usage read.

    Hard floor: at most one upstream request per USAGE_TTL_S per process,
    success or failure (``attempt_at`` is stamped before sending). Failures
    push ``next_at`` further out: Retry-After, else 5 min doubling to 1 h,
    never under USAGE_TTL_S.
    """
    st = _usage_state
    async with _usage_lock:  # concurrent requests share one upstream call
        now = _now()
        if now < max(st["attempt_at"] + USAGE_TTL_S, st["next_at"]):
            return _usage_fallback(st)
        try:
            data = await _fetch_usage(home, st)
        except _UsageFailure as e:
            st["reason"] = e.reason
            if not e.upstream:  # nothing was sent; re-check the files next time
                return _usage_fallback(st)
            st["failures"] += 1
            delay = min(USAGE_BACKOFF_MIN_S * 2 ** (st["failures"] - 1), USAGE_BACKOFF_MAX_S)
            if e.retry_after is not None:
                delay = e.retry_after
            delay = max(delay, USAGE_TTL_S)
            st["next_at"] = st["attempt_at"] + delay
            log.info("usage unavailable (%s); next try in %ds", e.reason, int(delay))
            return _usage_fallback(st)
        st.update(good=data, failures=0, next_at=0.0, reason="")
        return data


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
                 status_key: Callable[[], str], docs: Any = None) -> APIRouter:
    r = APIRouter(prefix="/api/nav")
    cache: dict[str, Any] = {"at": 0.0, "snap": None}
    lock = asyncio.Lock()

    def reading() -> dict[str, str]:
        """Pages and pictures too: the status site gives them only to who has its key."""
        return {"X-Status-Key": status_key()}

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
            return tasks_view(await snapshot(), viewer_of(_s))
        except SnapshotUnavailable as e:
            return {"available": False, "reason": str(e), "waiting": [], "notes": [], "reviews": [], "count": 0}

    @r.get("/app")
    async def app_entries(_s: dict = Depends(require_session)) -> dict:
        viewer = viewer_of(_s)
        try:
            tasks = tasks_view(await snapshot(), viewer)
        except SnapshotUnavailable:
            tasks = None
        return app_menu(set(_PANEL_RE.findall(INDEX_HTML.read_text(encoding="utf-8"))), tasks, viewer)

    @r.get("/activity")
    async def activity(_s: dict = Depends(require_session)) -> dict:
        try:
            return activity_view(await snapshot())
        except SnapshotUnavailable as e:
            return {"available": False, "reason": str(e), "asked": None, "workers": [], "running": [], "pipeline": [],
                    "surfaces": [], "blocked": [], "stale": [], "waiting": [], "done_workers": [],
                    "done_today": [], "live": 0}

    @r.post("/task-action")
    async def task_action(body: dict = Body(...), _s: dict = Depends(require_session)) -> dict:
        task_id = str(body.get("task_id") or "")
        verb = str(body.get("action") or "")
        is_ask = body.get("kind") == "ask"
        if is_ask:
            ask = ASK_ACTIONS.get(verb)
            if not ASK_ID_RE.match(task_id) or not ask:
                raise HTTPException(400, "bad ask id or action")
            action = ask[0]
        else:
            action = TASK_ACTIONS.get(verb)
            if not TASK_ID_RE.match(task_id) or not action:
                raise HTTPException(400, "bad task_id or action")
        viewer = viewer_of(_s)
        if viewer:   # household: only items on their own list
            try:
                snap = await snapshot()
            except SnapshotUnavailable as e:
                raise HTTPException(503, str(e)) from e
            if not resolve_about(snap, "ask" if is_ask else "woy", task_id, viewer):
                raise HTTPException(404, "no such item on your list")
        key = status_key()
        if not key:
            raise HTTPException(503, "no status-site key on this host")
        try:
            async with httpx.AsyncClient(base_url=status_site_url, timeout=15) as c:
                if is_ask:
                    resp = await c.post(f"/api/todos/{task_id}/{ask[0]}", json={"key": key, **ask[1]})
                else:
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

    async def about_item(s: dict, kind: str, item_id: str) -> dict | None:
        """main.py's chat POST: resolve an ``about`` reference for session ``s``."""
        try:
            return resolve_about(await snapshot(), kind, item_id, viewer_of(s))
        except SnapshotUnavailable:
            return None
    r.about_item = about_item  # type: ignore[attr-defined]
    r.snapshot = snapshot         # type: ignore[attr-defined]  # what she is working on, for calls
    r.snapshot_cache = cache   # type: ignore[attr-defined]  # tests preload a snapshot

    async def reviews(c: httpx.AsyncClient, done: int) -> dict | None:
        """None: couldn't be read just now (the browser keeps what it has)."""
        key = status_key()
        if not key:
            return NO_REVIEWS
        try:
            resp = await c.get("/api/review-items", params={"k": key})
            if resp.status_code in (403, 404):   # 404: a status site from before this list
                return NO_REVIEWS
            resp.raise_for_status()
            return review_pages(resp.json(), done)
        except (httpx.HTTPError, ValueError):
            return None

    @r.get("/pages")
    async def pages(done: int = 5, _s: dict = Depends(require_session)) -> dict:
        """Everything under Pages: the documents written in the app (``doc``; backend/pages.py), the pages a program
        keeps up, and for the owner his review pages (``done``: how many of the settled ones). The documents come
        from the mind, the rest from the status site."""
        written = await asyncio.to_thread(docs.listed) if docs is not None and not viewer_of(_s) else []
        async def no_reviews() -> dict:
            return NO_REVIEWS

        try:
            async with httpx.AsyncClient(base_url=status_site_url, timeout=5) as c:
                # Household accounts don't get here (principals.HOUSEHOLD_ROUTES);
                # should that ever change, the reviews still stay his.
                listed, mine = await asyncio.gather(
                    c.get("/pages.json", headers=reading()), no_reviews() if viewer_of(_s) else reviews(c, done))
                raw = listed.json()
        except Exception:
            return {"pages": [d for d in written if not d.pop("hidden")], "reviews": NO_REVIEWS, "error": "status site unreachable"}
        if not isinstance(raw, list):
            return {"pages": [d for d in written if not d.pop("hidden")], "reviews": mine, "error": "bad pages.json"}
        mine_too = {d["slug"] for d in written}
        vis = [{"slug": p["slug"], "title": p.get("title") or p["slug"]}
               for p in raw if isinstance(p, dict) and isinstance(p.get("slug"), str)
               and SLUG_RE.match(p["slug"]) and not p.get("hidden") and p["slug"] != "index" and p["slug"] not in mine_too
               # What programs keep up there is about the author's own things.
               and not parts.home()]
        vis = [d for d in written if not d.pop("hidden")] + vis
        return {"pages": vis, "reviews": mine, "hidden": sum(1 for p in raw if isinstance(p, dict) and p.get("hidden"))}

    @r.get("/page/{slug}")
    async def page(slug: str, _s: dict = Depends(require_session)) -> dict:
        if not SLUG_RE.match(slug):
            raise HTTPException(400, "bad slug")
        if docs is not None and not viewer_of(_s) and (text := await asyncio.to_thread(docs.markdown, slug)) is not None:
            return {"slug": slug, "markdown": text, "doc": True}
        try:
            async with httpx.AsyncClient(base_url=status_site_url, timeout=5) as c:
                resp = await c.get(f"/{slug}.md", headers=reading())
        except httpx.HTTPError as e:
            raise HTTPException(502, "status site unreachable") from e
        if resp.status_code != 200:
            raise HTTPException(404, "no such page")
        return {"slug": slug, "markdown": resp.text}

    @r.get("/asset/{path:path}")
    async def asset(path: str, _s: dict = Depends(require_session)) -> Response:
        m = ASSET_RE.match(path)
        if not m or ".." in path:
            raise HTTPException(400, "bad asset path")
        try:
            async with httpx.AsyncClient(base_url=status_site_url, timeout=10) as c:
                resp = await c.get(f"/assets/{path}", headers=reading())
        except httpx.HTTPError as e:
            raise HTTPException(502, "status site unreachable") from e
        if resp.status_code != 200:
            raise HTTPException(404, "no such asset")
        return Response(resp.content, media_type=ASSET_TYPES[m.group(1).lower()],
                        headers={"Cache-Control": "private, max-age=300"})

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

    @r.get("/model-notes")
    def model_notes(_s: dict = Depends(require_session)) -> dict:
        """Our notes on AI models (owner only: household sessions get 403)."""
        return _model_notes.page_view(alice_mind / "inner/models")

    @r.get("/usage")
    async def usage(_s: dict = Depends(require_session)) -> dict:
        """Anthropic subscription usage — 7-day and 5-hour windows.

        Response: ``{available, stale, seven_day: {used_pct, resets_at}|null,
        five_hour: {...}|null, fetched_at, reason?}``. Good readings are
        cached USAGE_TTL_S; failures back off (Retry-After, else 5 min
        doubling to 1 h) and serve the last good reading with
        ``stale: true``, or ``{available: false, reason}`` if none.
        """
        return await get_usage(Path.home())

    r.page, r.about_me, r.model_notes, r.pages = page, about_me, model_notes, pages  # type: ignore[attr-defined]  # read out (reading/pages.py)
    return r
