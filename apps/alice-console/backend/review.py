"""Review pages in the console: ``/review/<slug>`` (frontend/review.js).

The status site keeps the items, their files and the answers
(``src/status_site/review_items.py``); nothing is stored here. These routes
put its review API behind the console's sign-in, so a review page opens away
from home too, and the status key never reaches the browser:

* ``GET  /api/review/{slug}``             ← ``GET /api/review?slug=`` (with the key, as a header)
* ``GET  /api/review/{slug}/file/{id}``   ← ``GET /review-file/<slug>/<id>`` (byte ranges)
* ``POST /api/review/{slug}/answer``      → ``POST /api/review-action``

Owner only: household accounts are refused by ``principals.HOUSEHOLD_ROUTES``.
"""
from __future__ import annotations

import re
from typing import Any, Awaitable, Callable
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response

SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,119}")
# What ``review_items.save`` stores: <revision>-<nn>-<safe name>.
FILE_ID_RE = re.compile(r"\d{1,6}-\d{2,3}-[^/\\%?#\x00-\x1f]{1,200}")
ACTIONS = ("approve", "modify")
NOTES_MAX = 8000


def build_router(
    require_session: Callable,
    client: Callable[[], Awaitable[httpx.AsyncClient]],
    status_key: Callable[[], str],
    send_file: Callable[..., Awaitable[Response]],
    answered: Callable[[], None] = lambda: None,
) -> APIRouter:
    """``send_file(request, path, filename)`` streams a status-site file;
    ``answered()`` runs after an answer went through."""
    r = APIRouter(prefix="/api/review")

    def checked(slug: str) -> str:
        if not SLUG_RE.fullmatch(slug):
            raise HTTPException(404, "no such review")
        return slug

    @r.get("/{slug}")
    async def review(slug: str, _s: dict = Depends(require_session)) -> Any:
        try:
            resp = await (await client()).get("/api/review", params={"slug": checked(slug)},
                                               headers={"X-Status-Key": status_key()}, timeout=10)
            if resp.status_code == 404:
                raise HTTPException(404, "no such review")
            resp.raise_for_status()
            return resp.json()
        except (httpx.HTTPError, ValueError) as e:
            raise HTTPException(502, "review pages can't be reached right now") from e

    @r.get("/{slug}/file/{file_id}")
    async def file(slug: str, file_id: str, request: Request, _s: dict = Depends(require_session)) -> Response:
        if not FILE_ID_RE.fullmatch(file_id):
            raise HTTPException(404, "not found")
        name = file_id.split("-", 2)[2]
        return await send_file(request, f"/review-file/{checked(slug)}/{quote(file_id, safe='')}", name)

    @r.post("/{slug}/answer")
    async def answer(slug: str, body: dict = Body(...), _s: dict = Depends(require_session)) -> dict:
        checked(slug)
        action = body.get("action")
        notes = str(body.get("notes") or "").strip()[:NOTES_MAX]
        if action not in ACTIONS:
            raise HTTPException(400, "bad action")
        if action == "modify" and not notes:
            raise HTTPException(400, "say what to change")
        key = status_key()
        if not key:
            raise HTTPException(503, "no status-site key on this host")
        # Sent once, never retried: the status site refuses an item that is
        # already settled, but a lost reply doesn't say whether it went through.
        try:
            resp = await (await client()).post(
                "/api/review-action",
                json={"key": key, "slug": slug, "rev": body.get("rev"), "action": action, "notes": notes},
            )
        except httpx.HTTPError as e:
            raise HTTPException(502, "the connection dropped: reload to see if your answer went through") from e
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if resp.status_code != 200:
            msg = data.get("error") if isinstance(data, dict) else None
            raise HTTPException(resp.status_code if resp.status_code < 500 else 502,
                                str(msg or f"status site answered {resp.status_code}"))
        answered()
        return {"ok": True, "action": action, "slug": slug}

    r.item = review  # type: ignore[attr-defined]  # read out (reading/pages.py)
    return r
