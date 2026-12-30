"""``/api/read``: any page of the console as one sound (frontend/read_aloud.js).

* ``GET  /api/read?page=<name>``              can it be read out, the sound's address, how long, how far you have come
* ``GET  /api/read/sound/<key>?page=&n=``     the sound; the first one who asks has it made (its first two sentences when the page is opened). Byte ranges, also while it grows
* ``POST /api/read/place`` ``{page, key, at}``   how far you have come; answers how much of it there is

Every one of them asks the page's own route first (pages.py), at every request.
"""
from __future__ import annotations

import asyncio
import importlib.util
import math
import re
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from .. import voice as _voice
from ..playing.places import Places
from . import sounds as _s
from . import text as _text
from .pages import Page, Pages
from .voice import BYTES_S, FRAME, Voice

FEWEST = 8                       # words: less than that isn't worth a button
LONGEST = 5 * 3600 * BYTES_S     # what ?n= may ask for
FOUND_AGAIN_S = 2.0              # a page that changed: so long is looked for the sentence they were at


def possible() -> bool:
    need = ("av", "numpy", *(("kokoro_onnx",) if _voice.VOICE_BACKEND == "local" else ()))
    return _voice.VOICE_BACKEND != "off" and all(importlib.util.find_spec(m) for m in need)


def _sounding() -> str:
    """The voice, and the words it has been taught to say (scripts/say-as.sh): then other sounds."""
    try:
        taught = "#" + _s._h(_voice.SETTINGS_FILE.with_name("say-as.json").read_text())[:12]
    except (OSError, ValueError):
        taught = ""
    return _voice.current_voice() + taught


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
    says = voice or Voice()
    stores: dict[Path, _s.Sounds] = {}
    texts: dict[str, list[tuple[str, float]]] = {}
    writing = asyncio.Lock()

    def sounds() -> _s.Sounds:
        at = folder()
        if at not in stores:
            stores[at] = _s.Sounds(at, says)
        return stores[at]

    async def said(page: Page) -> list[tuple[str, float]]:
        name = _s._h(page.text)
        if name not in texts:
            while len(texts) >= 16:
                texts.pop(next(iter(texts)))
            texts[name] = await asyncio.to_thread(_text.pieces, page.text)
        return texts[name]

    def where(marks: list[list[Any]], name: str, near: int) -> int | None:
        """Where this sentence begins; if it is said several times, the one that was meant."""
        return min((a for m, a, _ in marks if m == name), key=lambda a: abs(a - near), default=None)

    async def place(name: str, key: str, words: list[tuple[str, float]], tts: str, s: dict[str, Any]) -> float:
        """Where they were. The page may have changed since: then the same sentence."""
        p = await asyncio.to_thread(Places(folder(), person(s)).get, name)
        at = float(p.get("at") or 0)
        if not at or p.get("key") == key:
            return at
        store = sounds()
        if not p.get("mark") or p["mark"] not in {_s.mark(t, tts) for t, _ in words} or not store.meta(p["key"]):
            return 0.0
        store.want(key, name, words, tts)          # all but the new sentences is there already
        until = asyncio.get_running_loop().time() + FOUND_AGAIN_S
        while (a := where(store.marks(key), p["mark"], int(at * BYTES_S))) is None:
            if asyncio.get_running_loop().time() > until:
                return 0.0
            await asyncio.sleep(0.05)
        return round(a / BYTES_S + float(p.get("into") or 0), 2)

    @r.get("")
    async def state(page: str, s: dict = Depends(require_session)) -> dict[str, Any]:
        p = await pages.get(page, s)
        if p.sound:
            return {"ok": True, "key": p.sound, "url": p.sound, "title": p.title, "seconds": None, "exact": True,
                    "place": await place(page, p.sound, [], "", s)}
        words = await said(p) if possible() else []
        if sum(len(t.split()) for t, _ in words) < FEWEST:
            return {"ok": False}
        tts = _sounding()
        key, store = _s.key_of(words, tts), sounds()
        at = await place(page, key, words, tts, s)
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
        p, store = await pages.get(page, s), sounds()
        if store.belongs(key, page):
            store.want(key, page, [], "")
        else:
            words, tts = await said(p), _sounding()
            if not possible() or p.sound or key != _s.key_of(words, tts):
                raise HTTPException(404, "the page has changed")
            store.want(key, page, words, tts)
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
        p, store = await pages.get(page, s), sounds()
        if key != p.sound and not (_s.KEY_RE.fullmatch(key) and store.belongs(key, page)):
            raise HTTPException(404, "not found")
        _voice.mark_activity()
        now: dict[str, Any] = {"key": key, "at": round(at, 2)}
        answer: dict[str, Any] = {"seconds": None, "exact": True, "made": None}
        if not p.sound:
            size, whole = store.size(key)
            answer = {"seconds": _s.seconds(size) if whole else None, "exact": whole, "made": _s.seconds(size)}
            if m := [m for m in store.marks(key) if m[1] <= at * BYTES_S]:
                now |= {"mark": m[-1][0], "into": round(max(0.0, min(at, m[-1][2] / BYTES_S) - m[-1][1] / BYTES_S), 2)}
        async with writing:
            await asyncio.to_thread(Places(folder(), person(s)).save, page, now)
        return answer

    def close() -> None:
        for x in stores.values():
            x.close()
        if hasattr(says, "close"):
            says.close()

    r.close = close  # type: ignore[attr-defined]
    return r
