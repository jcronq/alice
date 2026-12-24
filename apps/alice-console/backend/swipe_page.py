"""The swipe-keyboard page (jcronq/swipe-keyboard) at ``/swipe/``.

Serves one built folder, ``ALICE_CONSOLE_SWIPE_DIR`` (default
``<mind>/inner/status/apps/swipe``, which git ignores: it holds counts of the
owner's own words). Nothing here is writable, and only the listed files exist.

``/swipe/`` itself sends a signed-out visitor to the login page and back; every
other file needs a session. Owner only: household accounts are refused by
``principals.HOUSEHOLD_ROUTES``.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Callable

from fastapi import APIRouter, Cookie, Depends, HTTPException
from fastapi.responses import FileResponse, RedirectResponse, Response

TYPES = {
    ".js": "text/javascript", ".css": "text/css", ".png": "image/png", ".bin": "application/octet-stream",
    ".json": "application/json", ".webmanifest": "application/manifest+json",
}
FILE_RE = re.compile(r"(?:decoder/)?[a-z0-9][a-z0-9-]{0,40}\.(?:js|css|png|bin|json|webmanifest)")
# ETag revalidation: a rebuilt page shows up on the next load, unchanged files cost a 304.
HEADERS = {"Cache-Control": "private, no-cache"}


def build_router(require_session: Callable, session_ok: Callable, mind: Path, cookie: str) -> APIRouter:
    r = APIRouter(prefix="/swipe", include_in_schema=False)

    def folder() -> Path:
        return Path(os.environ.get("ALICE_CONSOLE_SWIPE_DIR") or mind / "inner/status/apps/swipe")

    @r.get("/")
    async def page(session: str | None = Cookie(default=None, alias=cookie)) -> Response:
        if not session_ok(session):
            return RedirectResponse("/login?next=/swipe/", status_code=302, headers={"Cache-Control": "no-store"})
        p = folder() / "index.html"
        if not p.is_file():
            raise HTTPException(404, "not found")
        return FileResponse(p, media_type="text/html", headers=HEADERS)

    @r.get("/{path:path}")
    async def file(path: str, _s: dict = Depends(require_session)) -> Response:
        p = folder() / path
        if not FILE_RE.fullmatch(path) or not p.is_file():
            raise HTTPException(404, "not found")
        return FileResponse(p, media_type=TYPES[p.suffix], headers=HEADERS)

    return r
