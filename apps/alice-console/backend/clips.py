"""Voice clip log: the clips that reach /api/voice/transcribe, kept, except those of Fireside and
table mode (voice.KEPT_MODES).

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

For whom ``keep_audio`` is on (kept_audio.py) what they say to Alice goes there
instead, for good, with the same kind of id, and also into a folder of their own. The
routes here find it there. What was here before that was switched on (no ``of`` in the
record) isn't thrown out any more then.

Dir 700, files 600, outside the deployed tree (default
``~/.local/share/alice-console/voice-clips``). Each folder is capped at CAP_BYTES:
the oldest clips go first.

    GET    /api/voice/clips            → {count, bytes, cap_bytes, oldest, newest, kept} (+ path for the primary owner)
    GET    /api/voice/clips/list       → {clips: [{id, at, text, private?, by?}], older, more, on, away}: the newest first,
                                         what is kept for good among them, calls too; ``older``
                                         counts those without ``of``, from before folders were per
                                         person: some were said by somebody else, so only counted;
                                         ``more`` those left out; ``away``: the NAS doesn't answer
    GET    /api/voice/clips/<id>/audio → the sound, of the clips in that list
    DELETE /api/voice/clips/<id>       → delete one of them; ``later``: on the NAS as soon as it answers
    POST   /api/voice/clips/<id>/outcome  {outcome, reason, heard_ms?}
    DELETE /api/voice/clips            → delete everything in the caller's folder
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask

from . import kept_audio as _kept

log = logging.getLogger("alice-console.clips")

CLIPS_DIR = Path(os.environ.get(
    "ALICE_CONSOLE_VOICE_CLIPS_DIR",
    str(Path.home() / ".local/share/alice-console/voice-clips"))).expanduser()
CAP_BYTES = 2 * 1024 ** 3
ID_RE = re.compile(r"^\d{8}T\d{6}-[0-9a-f]{8}$")
OUTCOMES = {"sent", "held", "dropped", "tap-sent", "discarded", "intro", "transcribed",
            "played", "cut"}           # of what she said: to the end, or not (``heard_ms``)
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


def new_id() -> str:
    return time.strftime("%Y%m%dT%H%M%S") + "-" + secrets.token_hex(4)


def save(wav: bytes, meta: dict[str, Any], of: str = "", *, for_good: bool = False) -> str | None:
    """Store a clip + its metadata; returns the clip id (None on failure,
    which never costs the transcript). ``for_good``: see kept_audio.py."""
    clip_id = new_id()
    if for_good:
        return clip_id if _kept.save(wav, str(meta.get("suffix") or ".wav"), meta, clip_id) else None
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


def set_outcome(clip_id: str, outcome: str, reason: str, of: str = "", heard_ms: Any = None) -> bool:
    if not ID_RE.match(clip_id or "") or outcome not in OUTCOMES:
        return False
    path = _path_of(clip_id, of).with_suffix(".json")
    lock = _lock
    if not path.exists():                      # kept for good, and not moved to the NAS yet
        path, lock = _kept.path_of(clip_id, _kept.signed_in(of)).with_suffix(".json"), _kept._lock
    with lock:
        try:
            d = json.loads(path.read_text())
        except (OSError, ValueError):
            return False
        d.setdefault("outcomes", []).append({"ts": time.time(), "outcome": outcome,
                                             "reason": str(reason or "")[:80]})
        d["outcome"] = outcome
        if type(heard_ms) in (int, float) and 0 <= heard_ms < 10 ** 7:
            d["outcomes"][-1]["heard_ms"] = d["heard_ms"] = round(heard_ms)
        _write_600(path, json.dumps(d).encode())
    return True


def record(clip_id: str, of: str = "") -> dict[str, Any] | None:
    """What was noted about a clip of theirs, wherever it is. ``None``: there is none, or it is from a call
    or a conversation, or it is Alice who speaks: only their list has those. Raises kept_audio.Away if it is on a NAS that doesn't answer."""
    rec = _record(clip_id, of)
    return None if rec is None or rec.get("mode") in _kept.SPOKEN or rec.get("by") == "alice" else rec


def _record(clip_id: str, of: str) -> dict[str, Any] | None:
    who = _kept.signed_in(of)
    for base in (_path_of(clip_id, of), _kept.path_of(clip_id, who)):
        try:
            return json.loads(base.with_suffix(".json").read_text())
        except (OSError, ValueError):
            pass
    got = _kept.fetch(clip_id, ".json", who)
    try:
        return json.loads(got) if got else None
    except ValueError:
        return None


def sound(clip_id: str, of: str = "") -> tuple[Path, bool] | None:
    """Its audio as a file. ``True``: a copy, for the caller to delete. Raises Away like ``record``."""
    if (wav := _path_of(clip_id, of).with_suffix(".wav")).is_file():
        return wav, False
    suffix, who = str((_record(clip_id, of) or {}).get("suffix") or ""), _kept.signed_in(of)
    if not re.fullmatch(r"\.[a-z0-9]{1,8}", suffix):
        return None
    if (p := _kept.path_of(clip_id, who).with_suffix(suffix)).is_file():
        return p, False
    got = _kept.fetch(clip_id, suffix, who)
    if got is None:
        return None
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:     # mode 600
        tmp.write(got)
    return Path(tmp.name), True


def _all_wavs(of: str = "") -> list[Path]:
    if not folder(of).exists():
        return []
    return sorted(folder(of).glob("*/*.wav"), key=lambda p: p.name)


def _enforce_cap(cap: int | None = None, of: str = "") -> None:
    cap = CAP_BYTES if cap is None else cap
    with _lock:
        wavs = _all_wavs(of)
        sizes = {p: p.stat().st_size + _json_size(p) for p in wavs}
        if sum(sizes.values()) > cap and (s := _kept.settings()) is not None and s.people:
            wavs = [p for p in wavs if _own(p, of) is not None]     # older ones stay
        total = sum(sizes[p] for p in wavs)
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
    who, own, older, away = _kept.signed_in(of), [], 0, False
    for wav in _all_wavs(of):
        d = _own(wav, of)
        if d is None:
            older += 1
        else:
            own.append({**d, "id": wav.stem})
    k = _kept.stats(who)
    total = len(own) + k["count"] + (0 if k["deleting"] else k["there"])
    try:
        own += _kept.newest(who, LIST_MAX)
    except _kept.Away:
        away = True
        own += _kept.here(who)
    own = sorted(own, key=lambda d: d["id"], reverse=True)[:LIST_MAX]
    return {"clips": [{"id": d["id"], "at": d.get("ts"), "text": str(d.get("lines") or d.get("text") or ""),
                       **({"private": True} if d.get("private") is True else {}),
                       **({"by": "alice"} if d.get("by") == "alice" else {})} for d in own],
            "older": older, "more": max(0, total - len(own)), "on": k["on"], "away": away}


def _no_such() -> HTTPException:
    return HTTPException(status_code=404, detail="no such recording")


def one(clip_id: str, of: str) -> tuple[Path, bool]:
    """The sound of one of their own, as from ``sound``, or 404: the same for somebody else's and for none."""
    if not ID_RE.fullmatch(clip_id):
        raise _no_such()
    wav = _path_of(clip_id, of).with_suffix(".wav")
    if wav.is_file() and _own(wav, of) is None:
        raise _no_such()
    try:
        found = sound(clip_id, of)
    except _kept.Away:
        raise HTTPException(status_code=503, detail="that recording's storage doesn't answer right now")
    if found is None:
        raise _no_such()
    return found


def as_file(found: tuple[Path, bool]) -> FileResponse:
    path, copy = found
    kind = {".flac": "audio/flac", ".wav": "audio/wav"}.get(path.suffix) or mimetypes.guess_type(path.name)[0] or ""
    return FileResponse(path, media_type=kind if kind.startswith(("audio/", "video/")) else "application/octet-stream",
                        background=BackgroundTask(path.unlink, missing_ok=True) if copy else None,
                        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


def delete_all(of: str = "") -> int:
    with _lock:
        n = len(_all_wavs(of))
        if folder(of).exists():
            shutil.rmtree(folder(of))
    return n


router = APIRouter(prefix="/api/voice/clips")


@router.get("")
async def clip_stats(request: Request) -> JSONResponse:
    of = whose(request)
    return JSONResponse({**stats(of), "kept": _kept.stats(_kept.signed_in(of), others=not of)})


@router.get("/list")
def clip_list(request: Request) -> JSONResponse:
    return JSONResponse(listing(whose(request)))


@router.get("/{clip_id}/audio")
def clip_audio(clip_id: str, request: Request) -> FileResponse:
    return as_file(one(clip_id, whose(request)))


@router.delete("/{clip_id}")
def clip_delete(clip_id: str, request: Request) -> JSONResponse:
    of, later = whose(request), False
    if not ID_RE.fullmatch(clip_id):
        raise _no_such()
    if (wav := _path_of(clip_id, of).with_suffix(".wav")).is_file():
        one(clip_id, of)
        with _lock:
            wav.unlink(missing_ok=True)
            wav.with_suffix(".json").unlink(missing_ok=True)
    else:
        who = _kept.signed_in(of)
        with contextlib.suppress(_kept.Away):  # then it can't be told whether there is one
            if _record(clip_id, of) is None:
                raise _no_such()
        later = _kept.delete_clip(who, clip_id)
    return JSONResponse({"ok": True, "later": later})


@router.post("/{clip_id}/outcome")
async def clip_outcome(clip_id: str, request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="json body required")
    if not set_outcome(clip_id, str((body or {}).get("outcome") or ""), str((body or {}).get("reason") or ""),
                       whose(request), (body or {}).get("heard_ms")):
        raise HTTPException(status_code=404, detail="unknown clip or outcome")
    return JSONResponse({"ok": True})


@router.delete("")
async def clip_delete_all(request: Request) -> JSONResponse:
    of = whose(request)
    n = await asyncio.to_thread(delete_all, of)
    kept = await asyncio.to_thread(_kept.delete_all, _kept.signed_in(of))
    n += kept["deleted"]
    if not of:                 # the clusters' samples are the primary owner's clips
        from . import clusters

        clusters.clear()
    log.info("clips: deleted all of %s (%d)", of or "the primary owner", n)
    return JSONResponse({"ok": True, "deleted": n, "later": kept["later"]})
