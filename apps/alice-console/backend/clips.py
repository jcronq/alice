"""Voice clip log: every clip that reaches /api/voice/transcribe, kept.

Why: a phantom transcript ("…Do you want to say hear anything before you
get it?") or a lost utterance can only be diagnosed from the audio, and
later the clips teach speaker ID new voices (clustering, "Who is this?").

    <CLIPS_DIR>/<YYYY-MM-DD>/<id>.wav   the clip as received (16 kHz WAV)
    <CLIPS_DIR>/<YYYY-MM-DD>/<id>.json  transcript, STT ms, speaker verdict,
                                        the client's segment timings (mode,
                                        speech/preroll/trail ms, why it was
                                        cut) and what became of it (outcome:
                                        sent / held / dropped / tap-sent /
                                        discarded)

Whose: the folder goes by who is signed in, never by whose voice it sounds like.
The primary owner's is CLIPS_DIR; everybody else has their own, ``people_dir()/<id>``,
beside it (not inside: "delete all" removes CLIPS_DIR as a whole). Every route here is
about the caller's own folder, whoever they are, an owner too.

Dir 700, files 600, outside the deployed tree (default
``~/.local/share/alice-console/voice-clips``). Each folder is capped at CAP_BYTES:
the oldest clips go first.

    GET    /api/voice/clips            → {count, bytes, cap_bytes, oldest, newest} (+ path for the primary owner)
    GET    /api/voice/clips/list       → {clips: [{id, at, text}], older}: the newest first; ``older``
                                         counts those without ``of``, from before folders were per
                                         person: some were said by somebody else, so only counted
    GET    /api/voice/clips/<id>/audio → the sound (audio/wav), of the clips in that list
    DELETE /api/voice/clips/<id>       → delete one of them
    POST   /api/voice/clips/<id>/outcome  {outcome, reason}
    DELETE /api/voice/clips            → delete everything in the caller's folder
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

log = logging.getLogger("alice-console.clips")

CLIPS_DIR = Path(os.environ.get(
    "ALICE_CONSOLE_VOICE_CLIPS_DIR",
    str(Path.home() / ".local/share/alice-console/voice-clips"))).expanduser()
CAP_BYTES = 2 * 1024 ** 3
ID_RE = re.compile(r"^\d{8}T\d{6}-[0-9a-f]{8}$")
OUTCOMES = {"sent", "held", "dropped", "tap-sent", "discarded", "intro", "transcribed"}
META_KEYS = {"mode": str, "speech_ms": int, "preroll_ms": int, "trail_ms": int,
             "total_ms": int, "cut": str, "merge_at_ms": int,
             # streamed utterances (stream_stt.py): partials run, when the
             # last word ended (ms into the clip), median partial model time
             "partials": int, "last_word_ms": int, "partial_ms": int}
LIST_MAX = 200
_lock = threading.Lock()


def whose(conn: Any) -> str:
    """Whose recordings this request is about ("" = the primary owner's), as main found
    from the session. Never a default: a route wired without it mustn't reach the owner's."""
    of = getattr(conn.state, "recordings_of", None)
    if of is None:
        raise HTTPException(status_code=403, detail="whose recordings?")
    return of


def people_dir() -> Path:
    return CLIPS_DIR.with_name(CLIPS_DIR.name + "-people")


def folder(of: str) -> Path:
    from .principals import ID_RE as PERSON_RE

    if not of:
        return CLIPS_DIR
    if not PERSON_RE.fullmatch(of):
        raise ValueError(f"no person's id: {of!r}")
    return people_dir() / of


def _mkdir(p: Path) -> None:
    p.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(p, 0o700)


def _write_600(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    tmp.replace(path)


def client_meta(raw: str | None) -> dict[str, Any]:
    """The browser's segment timings: allowlisted keys, coerced, capped."""
    try:
        d = json.loads(raw or "{}")
    except ValueError:
        return {}
    out: dict[str, Any] = {}
    if isinstance(d, dict):
        for k, typ in META_KEYS.items():
            v = d.get(k)
            if v is None:
                continue
            try:
                out[k] = str(v)[:24] if typ is str else max(0, min(int(v), 10 ** 7))
            except (TypeError, ValueError):
                pass
    return out


def _path_of(clip_id: str, of: str = "") -> Path:
    day = f"{clip_id[:4]}-{clip_id[4:6]}-{clip_id[6:8]}"
    return folder(of) / day / clip_id


def save(wav: bytes, meta: dict[str, Any], of: str = "") -> str | None:
    """Store a clip + its metadata; returns the clip id (None on failure,
    which never costs the transcript)."""
    clip_id = time.strftime("%Y%m%dT%H%M%S") + "-" + secrets.token_hex(4)
    try:
        with _lock:
            base = _path_of(clip_id, of)
            if of:
                _mkdir(people_dir())
            _mkdir(folder(of))
            _mkdir(base.parent)
            _write_600(base.with_suffix(".wav"), wav)
            _write_600(base.with_suffix(".json"),
                       json.dumps({"id": clip_id, "ts": time.time(), "bytes": len(wav), **meta, "of": of}).encode())
        _enforce_cap(of=of)
        return clip_id
    except OSError as e:
        log.warning("clips: save failed: %s", e)
        return None


def set_outcome(clip_id: str, outcome: str, reason: str, of: str = "") -> bool:
    if not ID_RE.match(clip_id or "") or outcome not in OUTCOMES:
        return False
    path = _path_of(clip_id, of).with_suffix(".json")
    with _lock:
        try:
            d = json.loads(path.read_text())
        except (OSError, ValueError):
            return False
        d.setdefault("outcomes", []).append({"ts": time.time(), "outcome": outcome,
                                             "reason": str(reason or "")[:80]})
        d["outcome"] = outcome
        _write_600(path, json.dumps(d).encode())
    return True


def _all_wavs(of: str = "") -> list[Path]:
    if not folder(of).exists():
        return []
    return sorted(folder(of).glob("*/*.wav"), key=lambda p: p.name)


def _enforce_cap(cap: int | None = None, of: str = "") -> None:
    cap = CAP_BYTES if cap is None else cap
    with _lock:
        wavs = _all_wavs(of)
        sizes = {p: p.stat().st_size + _json_size(p) for p in wavs}
        total = sum(sizes.values())
        for p in wavs:  # oldest first (ids sort by time)
            if total <= cap:
                break
            total -= sizes[p]
            p.unlink(missing_ok=True)
            p.with_suffix(".json").unlink(missing_ok=True)
        for d in folder(of).glob("*"):
            if d.is_dir() and not any(d.iterdir()):
                d.rmdir()


def _json_size(wav: Path) -> int:
    try:
        return wav.with_suffix(".json").stat().st_size
    except OSError:
        return 0


def stats(of: str = "") -> dict[str, Any]:
    wavs = _all_wavs(of)
    return {"count": len(wavs),
            "bytes": sum(p.stat().st_size + _json_size(p) for p in wavs),
            "cap_bytes": CAP_BYTES,
            "oldest": wavs[0].stem if wavs else None,
            "newest": wavs[-1].stem if wavs else None,
            **({} if of else {"path": str(CLIPS_DIR)})}


def _own(wav: Path, of: str) -> dict[str, Any] | None:
    """What is written about a clip, if it is known to be this person's."""
    try:
        d = json.loads(wav.with_suffix(".json").read_text())
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) and d.get("of") == of else None


def listing(of: str) -> dict[str, Any]:
    out, older = [], 0
    for wav in reversed(_all_wavs(of)):
        d = _own(wav, of)
        if d is None:
            older += 1
        elif len(out) < LIST_MAX:
            out.append({"id": wav.stem, "at": d.get("ts"), "text": str(d.get("lines") or d.get("text") or "")})
    return {"clips": out, "older": older}


def one(clip_id: str, of: str) -> Path:
    """The sound of one of their own, or 404: the same for somebody else's and for none."""
    wav = _path_of(clip_id, of).with_suffix(".wav") if ID_RE.fullmatch(clip_id) else None
    if wav is None or not wav.is_file() or _own(wav, of) is None:
        raise HTTPException(status_code=404, detail="no such recording")
    return wav


def delete_all(of: str = "") -> int:
    with _lock:
        n = len(_all_wavs(of))
        if folder(of).exists():
            shutil.rmtree(folder(of))
    return n


router = APIRouter(prefix="/api/voice/clips")


@router.get("")
async def clip_stats(request: Request) -> JSONResponse:
    return JSONResponse(stats(whose(request)))


@router.get("/list")
def clip_list(request: Request) -> JSONResponse:
    return JSONResponse(listing(whose(request)))


@router.get("/{clip_id}/audio")
def clip_audio(clip_id: str, request: Request) -> FileResponse:
    return FileResponse(one(clip_id, whose(request)), media_type="audio/wav",
                        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


@router.delete("/{clip_id}")
def clip_delete(clip_id: str, request: Request) -> JSONResponse:
    wav = one(clip_id, whose(request))
    with _lock:
        wav.unlink(missing_ok=True)
        wav.with_suffix(".json").unlink(missing_ok=True)
    return JSONResponse({"ok": True})


@router.post("/{clip_id}/outcome")
async def clip_outcome(clip_id: str, request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="json body required")
    if not set_outcome(clip_id, str((body or {}).get("outcome") or ""), str((body or {}).get("reason") or ""),
                       whose(request)):
        raise HTTPException(status_code=404, detail="unknown clip or outcome")
    return JSONResponse({"ok": True})


@router.delete("")
async def clip_delete_all(request: Request) -> JSONResponse:
    of = whose(request)
    n = delete_all(of)
    if not of:                 # the clusters' samples are the primary owner's clips
        from . import clusters

        clusters.clear()
    log.info("clips: deleted all of %s (%d)", of or "the primary owner", n)
    return JSONResponse({"ok": True, "deleted": n})
