"""Small listening sounds in conversation mode: for whom they are switched on, and the files.

An experiment, off by default. When a sound is made, and why not, is decided in the
browser (web_components/alice_chat/src/listening-sounds.js); this only says whether to load
that at all. ``voice.json``, next to auth.json, read when a conversation begins:

    "listening_sounds": {"for": ["jason"], "without": ["mm-2"]}

``for``: principals who get them, each in their own console and only for their own voice.
``without``: sounds not to use. ``scripts/listening-sounds.sh`` writes it. Only the console's
conversation mode gets them (``MODES``), in the browser or by the engine of the calls
(backend/conversation), and their own Signal calls (by the voice they enrolled): not text conversations, not table or fireside mode, nor any mode that isn't named here.

    GET /api/voice/listening?mode=<mode>  {} (off), or the module's address, people, sounds
    GET /api/voice/listening/<id>.wav     one sound

The files are made by scripts/make_listening_sounds.py in one voice, so there are none while
another is picked in Config → Voice. The rules read English words, so none in another language.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, JSONResponse

from . import voice as _voice

FOLDER = Path(__file__).resolve().parents[1] / "assets" / "listening"
MODULE = "/shared/alice-chat/listening-sounds.js"
MODES = ("conversation",)                     # what isn't named here has none
# The ones that are played, while he talks; they have to be beyond doubt, so few. The other files
# are only kept: rougher ones, and kinds (hm, oh, breath) for right before an answer, where a sound
# of its own is heard as glued on.
USED = ("mm-hm-1", "mm-hm-10", "mm-2", "mm-4", "mm-7")


def _names(x: Any) -> set[str]:
    return {str(i) for i in x} if isinstance(x, list) else set()


def sounds_for(person: str) -> list[dict[str, Any]]:
    """The sounds switched on for ``person``; none if anything is unclear."""
    try:
        want = json.loads(_voice.SETTINGS_FILE.read_text()).get("listening_sounds")
        made = json.loads((FOLDER / "sounds.json").read_text())
    except (OSError, ValueError, AttributeError):
        return []
    if (not isinstance(want, dict) or not person or person not in _names(want.get("for"))
            or made["voice"] != _voice.current_voice() or _voice.stt_lang() != "en"):
        return []
    without = _names(want.get("without"))
    return [s for s in made["sounds"] if s["id"] in USED and s["id"] not in without]


def build_router(session: Callable[..., dict[str, Any]], asset: Callable[[str], "Path | None"],
                 version: Callable[[Path], str]) -> APIRouter:
    router = APIRouter(prefix="/api/voice/listening")

    @router.get("")
    async def settings(mode: str = "", who: dict[str, Any] = Depends(session)) -> JSONResponse:
        person = str(who.get("p") or "")
        sounds, module = sounds_for(person) if mode in MODES else [], asset(MODULE)
        if not sounds or module is None:
            return JSONResponse({})
        return JSONResponse({"module": f"{MODULE}?v={version(module)}", "people": [person], "sounds": [
            {**s, "url": f"{router.prefix}/{s['id']}.wav?v={version(FOLDER / (s['id'] + '.wav'))}"} for s in sounds]})

    @router.get("/{name}.wav")
    async def sound(name: str, _who: dict[str, Any] = Depends(session)) -> FileResponse:
        path = FOLDER / f"{name}.wav"
        if path.parent != FOLDER or not path.is_file():
            raise HTTPException(404)
        return FileResponse(path, media_type="audio/wav",
                            headers={"Cache-Control": "private, max-age=31536000, immutable"})

    return router
