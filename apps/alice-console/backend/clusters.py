"""Unrecognized voices, grouped: clusters of clip embeddings → "Who is this?".

Every kept clip with enough speech that isn't an enrolled person's is assigned
to the nearest cluster (cosine ≥ speaker.THRESHOLD against its centroid) or
starts a new one. A cluster becomes a person three ways:

  * **Config → Voice → Who is this?** — play a sample, type a name. That is
    Jason (or Katie) saying who it is, so it's *confirmed*: the centroid
    becomes that person's voiceprint (or refines an existing one).
  * **Asked out loud** in conversation mode: Alice says "Hi, I don't think
    we've met. Who's this?" once per cluster (cooldown ASK_COOLDOWN_S), and
    the spoken answer ("I'm Junie") labels the cluster *unconfirmed*. A
    self-claimed name never matches an enrolled person (someone saying "I'm
    Jason" doesn't become Jason) and grants no trust; messages from it reach
    Speaking tagged "Junie (unconfirmed voice)".
  * Confirming an unconfirmed label in Config → Voice.

Storage: ``voice-clusters.json`` next to ``speakers.json`` (mode 600; never
served; listings carry counts, dates and labels only). Samples come from the
clip log (backend/clips.py) and are served only through the gated sample
route, for labelling. "Delete all clips" clears clusters too.

    GET  /api/voice/clusters                 → unrecognized clusters (no embeddings)
    GET  /api/voice/clusters/<cid>/sample    → that cluster's clearest clip (audio/wav)
    POST /api/voice/clusters/<cid>/confirm   {display}  → enrolled (or merged)
    POST /api/voice/clusters/<cid>/ignore    → "not a person" (TV, radio…)
    POST /api/voice/clusters/<cid>/claim     {text, voice_token} → unconfirmed label
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask

from . import clips as _clips
from . import kept_audio as _kept
from . import speaker as _speaker

log = logging.getLogger("alice-console.clusters")

MIN_SPEECH_S = 1.5        # shorter clips don't join or start clusters
ASK_COOLDOWN_S = 30 * 60  # ask a given voice "who's this?" at most this often
MAX_CLIPS = 50            # clip ids remembered per cluster
CENTROID_N_CAP = 200      # running-mean weight cap
CID_RE = re.compile(r"^c[0-9a-f]{8}$")
ASK_TEXT = "Hi, I don't think we've met. Who's this?"
_lock = threading.Lock()

_NOT_NAMES = set((
    "yes no yeah yep nope hi hey hello ok okay sure me myself nobody someone somebody it its "
    "the a an and but so um uh just here there what who why alice mom mommy dad daddy baby "
    "your you i im is not sorry thanks thank please well oh".split()))
_INTRO = re.compile(
    r"\b(?:i'?m|i am|it'?s|it is|this is|my name is|my name's|call me|they call me|name'?s)\s+"
    r"([a-z][a-z'-]{1,20})", re.I)


def path() -> Path:
    return _speaker.SPEAKERS_FILE.with_name("voice-clusters.json")


def _load() -> dict[str, Any]:
    try:
        d = json.loads(path().read_text())
        if isinstance(d, dict) and isinstance(d.get("clusters"), dict) and d.get("model") == _speaker._model_id():
            return d
    except (OSError, ValueError):
        pass
    return {"version": 1, "model": _speaker._model_id(), "clusters": {}}


def _save(d: dict[str, Any]) -> None:
    _speaker._write_600(path(), json.dumps(d))


def parse_name(text: str) -> str | None:
    """A first name from a spoken introduction ("I'm Junie", "It's Grandma
    Carol" → Grandma? no: first word after the phrase), or a one/two-word
    answer ("Junie.", "Junie here"). None when there isn't one."""
    t = " ".join((text or "").replace("’", "'").split())
    m = _INTRO.search(t)
    cand = m.group(1) if m else None
    if cand is None:
        words = re.findall(r"[A-Za-z][A-Za-z'-]*", t)
        if 1 <= len(words) <= 2 and (len(words) == 1 or words[1].lower() in ("here", "speaking")):
            cand = words[0]
    if not cand:
        return None
    cand = re.sub(r"'s$", "", cand.strip("'-"), flags=re.I).strip("'-")   # "Jason's (daughter)"
    if len(cand) < 2 or cand.lower() in _NOT_NAMES or cand.lower() in _speaker.RESERVED_NAMES:
        return None
    return cand[0].upper() + cand[1:].lower()


def observe(emb, clip_id: str | None, speech_s: float) -> dict[str, Any] | None:
    """Put an unrecognized clip's embedding in a cluster → {cid, label, n}."""
    import numpy as np

    if emb is None or speech_s < MIN_SPEECH_S:
        return None
    e = _speaker._unit(emb)
    now = time.time()
    with _lock:
        d = _load()
        best, best_s = None, -1.0
        for cid, c in d["clusters"].items():
            s = float(np.dot(e, np.asarray(c["centroid"], dtype="float32")))
            if s > best_s:
                best, best_s = cid, s
        if best is not None and best_s >= _speaker.THRESHOLD:
            c = d["clusters"][best]
            n = min(c["n"], CENTROID_N_CAP)
            c["centroid"] = [round(float(v), 6) for v in _speaker._unit(
                (np.asarray(c["centroid"], dtype="float32") * n + e) / (n + 1))]
            c["n"] += 1
            c["last"] = now
        else:
            best = "c" + secrets.token_hex(4)
            c = d["clusters"][best] = {"centroid": [round(float(v), 6) for v in e], "n": 1,
                                       "first": now, "last": now, "clips": [], "label": None,
                                       "ignored": False, "asked_at": 0, "best_speech": 0.0}
            best_s = 1.0
        if clip_id:
            c["clips"] = (c["clips"] + [clip_id])[-MAX_CLIPS:]
            if speech_s > c.get("best_speech", 0) and speech_s <= 8:
                c["best_clip"], c["best_speech"] = clip_id, speech_s
        _save(d)
        return {"cid": best, "label": c["label"], "ignored": c["ignored"], "n": c["n"],
                "score": round(best_s, 4)}


def should_ask(cid: str) -> bool:
    """Ask this voice who it is? Once per ASK_COOLDOWN_S, never once labelled
    or marked not-a-person. Claims the slot when True."""
    with _lock:
        d = _load()
        c = d["clusters"].get(cid)
        if not c or c["label"] or c["ignored"] or time.time() - c.get("asked_at", 0) < ASK_COOLDOWN_S:
            return False
        c["asked_at"] = time.time()
        _save(d)
        return True


def _enrolled_names() -> set[str]:
    """Names a voice may not claim: everyone enrolled, plus the household
    defaults (Jason, Katie) even before they enroll, so "I'm Katie" from a
    stranger can't pre-empt her."""
    names = set(_speaker.DEFAULT_NAMES)
    for k, v in _speaker.load_store()["speakers"].items():
        names.add(k.lower())
        names.add(str(v.get("display") or "").lower())
    return names


def claim(cid: str, text: str) -> dict[str, Any]:
    """A spoken introduction → unconfirmed label. Never an enrolled name."""
    name = parse_name(text)
    if not name:
        return {"ok": False, "reason": "no-name", "reply": "Sorry, I didn't catch your name."}
    if name.lower() in _enrolled_names() or _slug(name) in _enrolled_names():
        log.info("clusters: refused claim of enrolled name %r for %s", name, cid)
        return {"ok": False, "reason": "enrolled-name", "name": name,
                "reply": (f"Hi! I can't set you up as {name} just from your voice. "
                          "Ask Jason or Katie to add you in the console.")}
    with _lock:
        d = _load()
        c = d["clusters"].get(cid)
        if not c:
            return {"ok": False, "reason": "unknown-cluster", "reply": "Sorry, I lost track of that."}
        c["label"] = {"display": name, "name": _slug(name), "status": "unconfirmed", "claimed_at": time.time()}
        _save(d)
    log.info("clusters: %s says they're %s (unconfirmed)", cid, name)
    return {"ok": True, "name": name, "reply": f"Nice to meet you, {name}."}


def _slug(display: str) -> str:
    return re.sub(r"[^a-z0-9_-]+", "-", display.strip().lower()).strip("-")


def confirm(cid: str, display: str) -> dict[str, Any]:
    """Jason/Katie say who a cluster is: enroll it (or refine that person)."""
    import numpy as np

    display = " ".join((display or "").split())
    if not _speaker.DISPLAY_RE.match(display):
        raise HTTPException(status_code=400, detail="name: letters, spaces, ' . -")
    slug = _slug(display)
    if not _speaker.person_slug_ok(slug):
        raise HTTPException(status_code=400, detail="name must start with a letter (and not be reserved)")
    with _lock:
        d = _load()
        c = d["clusters"].get(cid)
        if not c:
            raise HTTPException(status_code=404, detail="unknown cluster")
        cen = np.asarray(c["centroid"], dtype="float32")
        people = _speaker.enrolled()
        merged = slug in people
        if merged:  # more clips of someone already enrolled: refine their voiceprint
            p = people[slug]
            n = int(p.get("clips") or 1)
            emb = _speaker._unit((np.asarray(p["embedding"], dtype="float32") * n + cen * c["n"]) / (n + c["n"]))
            _speaker.save_speaker(slug, emb, n + c["n"], float(p.get("consistency") or 1.0),
                                  p.get("display") or display)
        else:
            _speaker.save_speaker(slug, cen, c["n"], 1.0, display)
        del d["clusters"][cid]
        _save(d)
    log.info("clusters: %s confirmed as %s (%s)", cid, slug, "merged" if merged else "new")
    return {"ok": True, "name": slug, "display": display, "merged": merged}


def ignore(cid: str) -> None:
    with _lock:
        d = _load()
        if cid not in d["clusters"]:
            raise HTTPException(status_code=404, detail="unknown cluster")
        d["clusters"][cid]["ignored"] = True
        _save(d)


def listing(min_clips: int = 1) -> list[dict[str, Any]]:
    out = []
    for cid, c in _load()["clusters"].items():
        if c["ignored"] or c["n"] < min_clips:
            continue
        out.append({"cid": cid, "n": c["n"], "first": c["first"], "last": c["last"],
                    "label": c["label"], "has_sample": bool(c.get("best_clip"))})
    return sorted(out, key=lambda r: -r["last"])


def clear() -> None:
    with _lock:
        path().unlink(missing_ok=True)
        relabels_path().unlink(missing_ok=True)


# ─── "Who was this?" — relabel one past voice message ───────────────────
# Jason (or Katie) taps a message's voice chip and picks a person. That is a
# confirmation from the logged-in console session (a spoken "yes it's me"
# never is): the clip goes into that person's voiceprint, and the message
# shows the confirmed name from then on. voice-relabels.json next to
# speakers.json: {clip_id: {speaker, display, ts}} (mode 600).

_relabel_cache: dict[str, Any] = {"mtime": None, "data": {}}


def relabels_path() -> Path:
    return _speaker.SPEAKERS_FILE.with_name("voice-relabels.json")


def relabels() -> dict[str, dict[str, Any]]:
    p = relabels_path()
    try:
        m = p.stat().st_mtime_ns
    except OSError:
        return {}
    if _relabel_cache["mtime"] != m:
        try:
            _relabel_cache["data"] = json.loads(p.read_text())
        except (OSError, ValueError):
            _relabel_cache["data"] = {}
        _relabel_cache["mtime"] = m
    return _relabel_cache["data"]


def apply_relabels(msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """History rows whose voice clip was relabelled show the confirmed name."""
    rl = relabels()
    if not rl:
        return msgs
    for m in msgs:
        r = rl.get(str(m.get("voice_clip") or ""))
        if r:
            m["speaker"] = r["speaker"]
            m["speaker_confirmed"] = True
    return msgs


def _clip_embedding(clip_id: str):
    """The clip's stored embedding, or computed now from its audio (clips
    kept before embeddings were stored)."""
    try:
        rec = _clips.record(clip_id)
        found = _clips.sound(clip_id) if rec and not rec.get("emb") else None
    except _kept.Away:
        raise HTTPException(status_code=503, detail="that clip's storage doesn't answer right now")
    if rec is None or not rec.get("emb") and found is None:
        raise HTTPException(status_code=404, detail="clip not found")
    if rec.get("emb"):
        return rec["emb"], rec
    from . import vad as _vad

    path, copy = found
    try:
        x = _speaker.decode(path)
    finally:
        if copy:
            path.unlink(missing_ok=True)
    info = _vad.analyze(x)
    if not info["noise"]:
        x = _vad.trim(x, info["segments"])
    if _speaker.speech_seconds(x) < _speaker.MIN_SPEECH_S:
        raise HTTPException(status_code=422, detail="too little speech in that clip to learn from")
    emb_ = _speaker.embedder()
    if emb_ is None:
        raise HTTPException(status_code=503, detail="voice disabled on this host")
    return emb_.embed(x), rec


def label_clip(clip_id: str, display: str) -> dict[str, Any]:
    if not _clips.ID_RE.match(clip_id or ""):
        raise HTTPException(status_code=404, detail="clip not found")
    display = " ".join((display or "").split())
    if not _speaker.DISPLAY_RE.match(display):
        raise HTTPException(status_code=400, detail="name: letters, spaces, ' . -")
    slug = _slug(display)
    if not _speaker.person_slug_ok(slug):
        raise HTTPException(status_code=400, detail="name must start with a letter (and not be reserved)")
    emb, rec = _clip_embedding(clip_id)
    existing = _speaker.load_store()["speakers"].get(slug)
    shown = (existing or {}).get("display") or display
    if rec.get("lines"):
        # Split into several voices (backend/diarize.py): the clip's embedding
        # is a mix, so it relabels the message but teaches no voiceprint.
        merged = False
    else:
        merged = _speaker.merge_clip(slug, shown, emb)
    with _lock:
        rl = dict(relabels())
        rl[clip_id] = {"speaker": slug, "display": shown, "ts": time.time()}
        _speaker._write_600(relabels_path(), json.dumps(rl))
    log.info("clusters: clip %s confirmed as %s (%s)", clip_id, slug, "merged" if merged else "new")
    return {"ok": True, "speaker": slug, "display": shown, "merged": merged}


relabel_router = APIRouter(prefix="/api/voice/clips")


@relabel_router.post("/{clip_id}/speaker")
async def clip_speaker(clip_id: str, request: Request) -> JSONResponse:
    body = await request.json()
    return JSONResponse(await asyncio.to_thread(label_clip, clip_id, str((body or {}).get("display") or "")))


router = APIRouter(prefix="/api/voice/clusters")


def _cid(cid: str) -> str:
    if not CID_RE.match(cid or ""):
        raise HTTPException(status_code=404, detail="unknown cluster")
    return cid


@router.get("")
async def clusters_list() -> JSONResponse:
    return JSONResponse({"clusters": listing(), "ask_text": ASK_TEXT})


@router.get("/{cid}/sample")
async def cluster_sample(cid: str):
    c = _load()["clusters"].get(_cid(cid))
    clip = c and c.get("best_clip")
    if not clip or not _clips.ID_RE.match(clip):
        raise HTTPException(status_code=404, detail="no sample")
    try:
        found = await asyncio.to_thread(_clips.sound, clip)
    except _kept.Away:
        raise HTTPException(status_code=503, detail="that clip's storage doesn't answer right now")
    if found is None:
        raise HTTPException(status_code=404, detail="sample deleted")
    path, copy = found
    return FileResponse(path, media_type="audio/flac" if path.suffix == ".flac" else "audio/wav",
                        background=BackgroundTask(path.unlink, missing_ok=True) if copy else None,
                        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


@router.post("/{cid}/confirm")
async def cluster_confirm(cid: str, request: Request) -> JSONResponse:
    body = await request.json()
    return JSONResponse(confirm(_cid(cid), str((body or {}).get("display") or "")))


@router.post("/{cid}/ignore")
async def cluster_ignore(cid: str) -> JSONResponse:
    ignore(_cid(cid))
    return JSONResponse({"ok": True})


@router.post("/{cid}/claim")
async def cluster_claim(cid: str, request: Request) -> JSONResponse:
    """The spoken answer to "Who's this?". The token proves the answer came
    from a clip of this very cluster."""
    body = await request.json()
    res = _speaker.consume_token(str((body or {}).get("voice_token") or ""))
    if not res or res.get("cluster") != _cid(cid):
        raise HTTPException(status_code=403, detail="answer isn't from that voice")
    return JSONResponse(claim(cid, str((body or {}).get("text") or "")))
