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

Dir 700, files 600, outside the deployed tree (default
``~/.local/share/alice-console/voice-clips``). Behind the session like every
/api/voice route; no route serves the audio (the stats route only counts),
but for the samples of clusters.py. Capped at CAP_BYTES: the oldest clips go
first. Config → Voice has "Delete all clips" (DELETE /api/voice/clips).

For whom ``keep_audio`` is on (kept_audio.py) what they say to Alice goes there
instead, for good, and has the same kind of id. What was here before it was
switched on (no ``person`` in the record) isn't thrown out any more then.

    GET    /api/voice/clips            → {count, bytes, cap_bytes, oldest, newest, path, kept}
    POST   /api/voice/clips/<id>/outcome  {outcome, reason}
    DELETE /api/voice/clips            → delete everything
"""
from __future__ import annotations

import asyncio
import json
import logging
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
from fastapi.responses import JSONResponse

from . import kept_audio as _kept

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
_lock = threading.Lock()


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


def _path_of(clip_id: str) -> Path:
    day = f"{clip_id[:4]}-{clip_id[4:6]}-{clip_id[6:8]}"
    return CLIPS_DIR / day / clip_id


def new_id() -> str:
    return time.strftime("%Y%m%dT%H%M%S") + "-" + secrets.token_hex(4)


def save(wav: bytes, meta: dict[str, Any], *, for_good: bool = False) -> str | None:
    """Store a clip + its metadata; returns the clip id (None on failure,
    which never costs the transcript). ``for_good``: see kept_audio.py."""
    clip_id = new_id()
    if for_good:
        return clip_id if _kept.save(wav, str(meta.get("suffix") or ".wav"), meta, clip_id) else None
    try:
        with _lock:
            base = _path_of(clip_id)
            _mkdir(CLIPS_DIR)
            _mkdir(base.parent)
            _write_600(base.with_suffix(".wav"), wav)
            _write_600(base.with_suffix(".json"),
                       json.dumps({"id": clip_id, "ts": time.time(), "bytes": len(wav), **meta}).encode())
        _enforce_cap()
        return clip_id
    except OSError as e:
        log.warning("clips: save failed: %s", e)
        return None


def set_outcome(clip_id: str, outcome: str, reason: str) -> bool:
    if not ID_RE.match(clip_id or "") or outcome not in OUTCOMES:
        return False
    path = _path_of(clip_id).with_suffix(".json")
    lock = _lock
    if not path.exists():                      # kept for good, and not moved to the NAS yet
        path, lock = _kept.path_of(clip_id).with_suffix(".json"), _kept._lock
    with lock:
        try:
            d = json.loads(path.read_text())
        except (OSError, ValueError):
            return False
        d.setdefault("outcomes", []).append({"ts": time.time(), "outcome": outcome,
                                             "reason": str(reason or "")[:80]})
        d["outcome"] = outcome
        _write_600(path, json.dumps(d).encode())
    return True


def record(clip_id: str) -> dict[str, Any] | None:
    """What was noted about a clip, wherever it is. ``None``: there is none, or it is from a call or a
    conversation: those may be private, and no address of the console leads to them.
    Raises kept_audio.Away if it is on a NAS that doesn't answer."""
    rec = _record(clip_id)
    return None if rec is None or rec.get("mode") in _kept.SPOKEN else rec


def _record(clip_id: str) -> dict[str, Any] | None:
    for base in (_path_of(clip_id), _kept.path_of(clip_id)):
        try:
            return json.loads(base.with_suffix(".json").read_text())
        except (OSError, ValueError):
            pass
    got = _kept.fetch(clip_id, (".json",))
    try:
        return json.loads(got[0]) if got else None
    except ValueError:
        return None


def sound(clip_id: str) -> tuple[Path, bool] | None:
    """Its audio as a file. ``True``: a copy, for the caller to delete. Raises Away like ``record``."""
    wav, base = _path_of(clip_id).with_suffix(".wav"), _kept.path_of(clip_id)
    for p in (wav, base.with_suffix(".flac"), base.with_suffix(".wav")):
        if p.is_file():
            return p, False
    got = _kept.fetch(clip_id, (".flac", ".wav"))
    if got is None:
        return None
    with tempfile.NamedTemporaryFile(suffix=got[1], delete=False) as tmp:     # mode 600
        tmp.write(got[0])
    return Path(tmp.name), True


def _all_wavs() -> list[Path]:
    if not CLIPS_DIR.exists():
        return []
    return sorted(CLIPS_DIR.glob("*/*.wav"), key=lambda p: p.name)


def _enforce_cap(cap: int | None = None) -> None:
    cap = CAP_BYTES if cap is None else cap
    with _lock:
        wavs = _all_wavs()
        sizes = {p: p.stat().st_size + _json_size(p) for p in wavs}
        if sum(sizes.values()) > cap and (s := _kept.settings()) is not None and s.people:
            wavs = [p for p in wavs if _has_person(p)]     # older ones stay
        total = sum(sizes[p] for p in wavs)
        for p in wavs:  # oldest first (ids sort by time)
            if total <= cap:
                break
            total -= sizes[p]
            p.unlink(missing_ok=True)
            p.with_suffix(".json").unlink(missing_ok=True)
        for d in CLIPS_DIR.glob("*"):
            if d.is_dir() and not any(d.iterdir()):
                d.rmdir()


def _has_person(wav: Path) -> bool:
    try:
        return "person" in json.loads(wav.with_suffix(".json").read_text())
    except (OSError, ValueError):
        return False


def _json_size(wav: Path) -> int:
    try:
        return wav.with_suffix(".json").stat().st_size
    except OSError:
        return 0


def stats() -> dict[str, Any]:
    wavs = _all_wavs()
    return {"count": len(wavs),
            "bytes": sum(p.stat().st_size + _json_size(p) for p in wavs),
            "cap_bytes": CAP_BYTES,
            "oldest": wavs[0].stem if wavs else None,
            "newest": wavs[-1].stem if wavs else None,
            "path": str(CLIPS_DIR)}


def delete_all() -> int:
    with _lock:
        n = len(_all_wavs())
        if CLIPS_DIR.exists():
            shutil.rmtree(CLIPS_DIR)
    return n


router = APIRouter(prefix="/api/voice/clips")


@router.get("")
async def clip_stats(request: Request) -> JSONResponse:
    return JSONResponse({**stats(), "kept": _kept.stats(getattr(request.state, "person", ""))})


@router.post("/{clip_id}/outcome")
async def clip_outcome(clip_id: str, request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="json body required")
    if not set_outcome(clip_id, str((body or {}).get("outcome") or ""), str((body or {}).get("reason") or "")):
        raise HTTPException(status_code=404, detail="unknown clip or outcome")
    return JSONResponse({"ok": True})


@router.delete("")
async def clip_delete_all() -> JSONResponse:
    n = await asyncio.to_thread(delete_all)
    kept = await asyncio.to_thread(_kept.delete_all)
    n += kept["deleted"]
    from . import clusters  # samples are gone, and the clusters were learned from them

    clusters.clear()
    log.info("clips: deleted all (%d)", n)
    return JSONResponse({"ok": True, "deleted": n, "later": kept["later"]})
