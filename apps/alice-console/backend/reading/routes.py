"""``/api/read``: any page of the console as one sound (frontend/read_aloud.js).

* ``GET  /api/read?page=<name>``              can it be read out, the sound's address, how long, how far you have come
* ``GET  /api/read/sound/<key>?page=&n=``     the sound; the first one who asks has it made (its first two sentences when the page is opened). Byte ranges, also while it grows
* ``POST /api/read/place`` ``{page, key, at}``   how far you have come; answers how much of it there is

Every one of them asks the page's own route first (pages.py), at every request.
"""
from __future__ import annotations

import asyncio
import math
import re
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from .. import voice as _voice
from . import sounds as _s
from . import text as _text
from .pages import Pages
from .reader import Reader, Script
from .voice import BYTES_S, FRAME

LONGEST = 5 * 3600 * BYTES_S     # what ?n= may ask for
FOUND_AGAIN_S = 2.0              # a page that changed: so long is looked for the sentence they were at


def _range(header: str | None, n: int) -> tuple[int, int] | None:
    """First and last byte, or None for the whole."""
    m = re.fullmatch(r"\s*bytes=(\d*)-(\d*)\s*", header or "")
    if not m or not (m[1] or m[2]):
        return None
    start, end = (int(m[1]), min(int(m[2]), n - 1) if m[2] else n - 1) if m[1] else (max(0, n - int(m[2])), n - 1)
    if start >= n or start > end:
        raise HTTPException(416, "range not satisfiable", headers={"Content-Range": f"bytes */{n}"})
    return start, end


def build_router(require_session: Callable, pages: Pages, person: Callable[[dict[str, Any]], str],
                 folder: Callable[[], Path] = lambda: _voice.SETTINGS_FILE.with_name("audio") / "pages",
                 voice: Any = None) -> APIRouter:
    r = APIRouter(prefix="/api/read")
    reader = Reader(pages, folder, voice)

    async def place(script: Script, s: dict[str, Any]) -> float:
        """Where they were, in seconds. The page may have changed since: then the same sentence, or the same section."""
        p, i, into = await asyncio.to_thread(reader.place, script, person(s))
        at = float(p.get("at") or 0)
        if not at or p.get("key") == script.key:
            return at
        store = reader.sounds
        if not i and not into or p.get("key") and not store.meta(p["key"]):
            return 0.0
        store.want(script.key, script.name, script.said, script.voice)      # all but the new sentences is there already
        until = asyncio.get_running_loop().time() + FOUND_AGAIN_S
        while len(marks := store.marks(script.key)) <= i:
            if asyncio.get_running_loop().time() > until:
                return 0.0
            await asyncio.sleep(0.05)
        return round(marks[i][1] / BYTES_S + into, 2)

    @r.get("")
    async def state(page: str, s: dict = Depends(require_session)) -> dict[str, Any]:
        x = await reader.script(page, s)
        p, words, tts, store = x.page, x.said, x.voice, reader.sounds
        if p.sound:
            return {"ok": True, "key": p.sound, "url": p.sound, "title": p.title, "seconds": None, "exact": True,
                    "place": await place(x, s)}
        if not x.readable:
            return {"ok": False}
        key, at = x.key, await place(x, s)
        size, whole = store.size(key)
        if not whole:
            store.want(key, page, words, tts, all_=False)      # so that it begins at the tap
        n = "" if whole else f"&n={_s.guess_bytes(_text.length_s(words))}"
        return {"ok": True, "key": key, "url": f"/api/read/sound/{key}?page={quote(page, safe='')}{n}", "title": p.title,
                "seconds": _s.seconds(size) if whole else round(_text.length_s(words)), "exact": whole, "place": at}

    @r.get("/sound/{key}")
    async def sound(key: str, page: str, request: Request, n: int = 0, s: dict = Depends(require_session)) -> Response:
        if not _s.KEY_RE.fullmatch(key):
            raise HTTPException(404, "not found")
        p, store = await pages.get(page, s), reader.sounds
        if store.belongs(key, page):
            store.want(key, page, [], "")
        else:
            x = await reader.script(page, s, p)
            if not x.said or key != x.key:
                raise HTTPException(404, "the page has changed")
            store.want(key, page, x.said, x.voice)
        size, whole = store.size(key)
        if not 0 < n <= LONGEST or n % FRAME:
            if not whole:
                raise HTTPException(400, "it isn't finished: n is needed")
            n = size
        _voice.mark_activity()
        part = _range(request.headers.get("range"), n)
        a, b = part or (0, n - 1)
        headers = {"Content-Length": str(b - a + 1), "Accept-Ranges": "bytes", "Cache-Control": "private, max-age=3600",
                   "ETag": f'"{key}-{n}"', "X-Content-Type-Options": "nosniff", "X-Accel-Buffering": "no",
                   **({"Content-Range": f"bytes {a}-{b}/{n}"} if part else {})}
        return StreamingResponse(store.read(key, a, b, n), 206 if part else 200, headers, "audio/mpeg")

    @r.post("/place")
    async def keep(body: dict = Body(...), s: dict = Depends(require_session)) -> dict[str, Any]:
        page, key, at = str(body.get("page") or ""), str(body.get("key") or ""), body.get("at")
        if not isinstance(at, (int, float)) or not math.isfinite(at) or not 0 <= at < 86400:
            raise HTTPException(400, "at: seconds")
        p, store = await pages.get(page, s), reader.sounds
        if key != p.sound and not (_s.KEY_RE.fullmatch(key) and store.belongs(key, page)):
            raise HTTPException(404, "not found")
        _voice.mark_activity()
        now: dict[str, Any] = {"key": key, "at": round(at, 2)}
        answer: dict[str, Any] = {"seconds": None, "exact": True, "made": None}
        if not p.sound:
            size, whole = store.size(key)
            answer = {"seconds": _s.seconds(size) if whole else None, "exact": whole, "made": _s.seconds(size)}
            if m := [m for m in store.marks(key) if m[1] <= at * BYTES_S]:
                now |= {"mark": m[-1][0], "i": len(m) - 1, "into": round(max(0.0, min(at, m[-1][2] / BYTES_S) - m[-1][1] / BYTES_S), 2)}
                x = await reader.script(page, s, p)
                if x.key == key:                   # else this is the page as it was before
                    now |= reader.marks_of(x, len(m) - 1)
        await asyncio.to_thread(reader.save, person(s), page, now)
        return answer

    r.close, r.reader = reader.close, reader  # type: ignore[attr-defined]
    return r
