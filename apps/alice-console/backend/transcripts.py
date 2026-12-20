"""Transcript mode: an open mic becomes a running document.

The browser (<alice-chat>, transcript view) transcribes each VAD segment
with the usual ``/api/voice/transcribe`` (Silero gate, Parakeet, speaker ID,
per-word diarization) and appends the lines here. Every so often (≈30 s of
new speech, or a pause) it asks for a cleanup pass: the local model
(backend/local_llm.py) rewrites the not-yet-cleaned raw lines into clean
prose with speaker labels, adds margin notes (action items, decisions,
questions, key terms) and updates the rolling summary. On stop, a final
pass writes the session summary + title.

**Raw is never dropped or rewritten.** ``raw`` is append-only; cleanup
output lives in ``chunks`` (each covering raw[from:to]) and ``summary``,
derived and replaceable. Model unavailable / bad output → the chunk is the
raw lines themselves, formatted (``fallback: true``).

Storage: ``~/.local/share/alice-console/transcripts/<id>.json`` (dir 700,
files 600, atomic replace). Routes (session-gated by the middleware):

    POST /api/voice/transcripts                  {title?} → new live session
    GET  /api/voice/transcripts                  sessions, newest first
    GET  /api/voice/transcripts/<id>             one session (raw + chunks + summary)
    POST /api/voice/transcripts/<id>/lines       {lines: [{cid, at, speaker, text}]} append raw
    POST /api/voice/transcripts/<id>/cleanup     {final?} cleanup pass (final: + summary, done)
    GET  /api/voice/transcripts/<id>/markdown    the session as markdown (?download=1)
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from . import local_llm as _llm

log = logging.getLogger("alice-console.transcripts")

DIR = Path.home() / ".local/share/alice-console/transcripts"
ID_RE = re.compile(r"^tx-\d{8}-\d{6}-[0-9a-f]{6}$")
MAX_LINES = 20000           # raw lines per session
MAX_LINE_CHARS = 2000
MAX_BATCH = 80              # raw lines per cleanup call
NOTE_KINDS = ("action", "decision", "question", "term")
NOTE_LABELS = {"action": "Action items", "decision": "Decisions",
               "question": "Open questions", "term": "Key terms"}
CLEANUP_TIMEOUT_S = 90.0
FINAL_INPUT_CHARS = 24000

_FILE_LOCK = threading.Lock()
_CLEAN_LOCKS: dict[str, asyncio.Lock] = {}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _path(sid: str) -> Path:
    if not ID_RE.match(sid or ""):
        raise HTTPException(status_code=404, detail="no such transcript")
    return DIR / f"{sid}.json"


def _load(sid: str) -> dict[str, Any]:
    p = _path(sid)
    try:
        return json.loads(p.read_text())
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="no such transcript")
    except ValueError:
        raise HTTPException(status_code=500, detail="transcript file unreadable")


def _save(doc: dict[str, Any]) -> None:
    DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(DIR, 0o700)
    fd, tmp = tempfile.mkstemp(dir=DIR, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(doc, f, ensure_ascii=False)
        os.chmod(tmp, 0o600)
        os.replace(tmp, DIR / f"{doc['id']}.json")
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def cleaned_upto(doc: dict[str, Any]) -> int:
    ch = doc.get("chunks") or []
    return int(ch[-1]["to"]) if ch else 0


def new_session(title: str = "") -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    doc = {
        "id": f"tx-{now:%Y%m%d-%H%M%S}-{secrets.token_hex(3)}",
        "title": " ".join(title.split())[:120],
        "started": now.isoformat(timespec="seconds"),
        "ended": None,
        "status": "live",
        "raw": [],
        "chunks": [],
        "summary": "",
        "final": False,
    }
    with _FILE_LOCK:
        _save(doc)
    return doc


def append_lines(sid: str, lines: Any) -> dict[str, Any]:
    if not isinstance(lines, list):
        raise HTTPException(status_code=400, detail="lines must be a list")
    with _FILE_LOCK:
        doc = _load(sid)
        raw = doc["raw"]
        seen = {r.get("cid") for r in raw[-2000:] if r.get("cid")}
        added = 0
        for x in lines[:500]:
            if not isinstance(x, dict):
                continue
            text = " ".join(str(x.get("text") or "").split())[:MAX_LINE_CHARS]
            cid = str(x.get("cid") or "")[:40]
            if not text or (cid and cid in seen):
                continue
            if len(raw) >= MAX_LINES:
                raise HTTPException(status_code=413, detail="transcript is full")
            raw.append({"n": len(raw), "at": str(x.get("at") or _now())[:40],
                        "speaker": " ".join(str(x.get("speaker") or "").split())[:60],
                        "text": text, **({"cid": cid} if cid else {})})
            if cid:
                seen.add(cid)
            added += 1
        if added:
            if doc["status"] == "done":     # resumed after a stop
                doc["status"], doc["ended"], doc["final"] = "live", None, False
            _save(doc)
    return {"ok": True, "added": added, "n": len(doc["raw"]), "cleaned": cleaned_upto(doc)}


# ─── cleanup ────────────────────────────────────────────────────────────

def _raw_block(lines: list[dict[str, Any]]) -> str:
    return "\n".join(f"{r.get('speaker') or 'Speaker'}: {r['text']}" for r in lines)


def fallback_text(lines: list[dict[str, Any]]) -> str:
    """The raw lines as paragraphs, consecutive lines by one speaker joined."""
    paras: list[tuple[str, list[str]]] = []
    for r in lines:
        sp = r.get("speaker") or "Speaker"
        if paras and paras[-1][0] == sp:
            paras[-1][1].append(r["text"])
        else:
            paras.append((sp, [r["text"]]))
    return "\n\n".join(f"**{sp}:** {' '.join(ts)}" for sp, ts in paras)


def _clean_notes(raw: Any) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    if not isinstance(raw, list):
        return out
    for n in raw[:12]:
        if not isinstance(n, dict):
            continue
        kind = str(n.get("kind") or "").strip().lower().rstrip("s")
        kind = {"action item": "action", "todo": "action", "key term": "term"}.get(kind, kind)
        text = " ".join(str(n.get("text") or "").split())[:300]
        if kind in NOTE_KINDS and text:
            out.append({"kind": kind, "text": text})
    return out


CLEANUP_SYSTEM = (
    "You turn raw speech-to-text into a clean transcript. Rules: keep every speaker's meaning "
    "and order; never invent content; drop fillers (uh, um, you know), false starts and "
    "repeated words; fix obvious mis-hearings only when the context makes them certain; keep "
    "speaker labels as '**Name:** ' at the start of each paragraph (one paragraph per speaker "
    "turn; join a speaker's consecutive lines). Then add margin notes for what matters: "
    "action items (who does what), decisions, open questions, key terms/names. Then update "
    "the rolling summary of the WHOLE session so far (the previous summary plus this part), "
    "at most 120 words. Reply with JSON only:\n"
    '{"clean": "<markdown>", "notes": [{"kind": "action|decision|question|term", "text": "..."}], '
    '"summary": "..."}'
)

FINAL_SYSTEM = (
    "You write the wrap-up for a transcribed conversation. Reply with JSON only: "
    '{"title": "<= 8 words", "summary": "<markdown: 3-8 bullet points or a short paragraph '
    'covering what was discussed, decided and left open>"}'
)


def _plausible(clean: str, raw_chars: int) -> bool:
    """A cleanup that kept far too little (or ballooned) is not trusted."""
    n = len(clean.strip())
    if not n:
        return False
    if raw_chars >= 200 and n < raw_chars * 0.2:
        return False
    return n <= raw_chars * 3 + 400


async def _clean_batch(doc: dict[str, Any], lines: list[dict[str, Any]]) -> dict[str, Any]:
    raw_chars = sum(len(r["text"]) for r in lines)
    prev = (doc.get("chunks") or [{}])[-1].get("text", "")[-600:] if doc.get("chunks") else ""
    user = (f"Previous summary:\n{doc.get('summary') or '(none yet)'}\n\n"
            f"End of the cleaned transcript so far (context only, don't repeat it):\n{prev or '(start)'}\n\n"
            f"New raw lines to clean:\n{_raw_block(lines)}")
    chunk: dict[str, Any] = {"from": lines[0]["n"], "to": lines[-1]["n"] + 1, "at": _now()}
    try:
        reply = await _llm.chat(CLEANUP_SYSTEM, user, max_tokens=2000, timeout=CLEANUP_TIMEOUT_S)
        obj = _llm.parse_json_object(reply)
        clean = str(obj.get("clean") or "").strip()
        if not _plausible(clean, raw_chars):
            raise _llm.LocalLLMUnavailable("implausible cleanup length")
        chunk.update(text=clean, notes=_clean_notes(obj.get("notes")))
        summary = " ".join(str(obj.get("summary") or "").split())[:1500]
        return {"chunk": chunk, "summary": summary or None}
    except _llm.LocalLLMUnavailable as e:
        log.info("transcripts: cleanup model unavailable (%s); raw kept as the chunk", e)
        chunk.update(text=fallback_text(lines), notes=[], fallback=True)
        return {"chunk": chunk, "summary": None}


async def cleanup(sid: str, *, final: bool = False) -> dict[str, Any]:
    lock = _CLEAN_LOCKS.setdefault(sid, asyncio.Lock())
    async with lock:
        while True:
            with _FILE_LOCK:
                doc = _load(sid)
            upto = cleaned_upto(doc)
            pending = doc["raw"][upto:upto + MAX_BATCH]
            if not pending:
                break
            res = await _clean_batch(doc, pending)
            with _FILE_LOCK:
                cur = _load(sid)
                if cleaned_upto(cur) == upto:     # nobody else got there first
                    cur["chunks"].append(res["chunk"])
                    if res["summary"]:
                        cur["summary"] = res["summary"]
                    _save(cur)
            if not final:
                break
        if final:
            with _FILE_LOCK:
                doc = _load(sid)
            await _final_pass(doc)
            with _FILE_LOCK:
                cur = _load(sid)
                cur["summary"] = doc["summary"]
                cur["title"] = cur.get("title") or doc.get("title") or ""
                cur["final"] = doc["final"]
                cur["status"] = "done"
                cur["ended"] = _now()
                _save(cur)
        with _FILE_LOCK:
            return _load(sid)


async def _final_pass(doc: dict[str, Any]) -> None:
    body = "\n\n".join(c.get("text", "") for c in doc.get("chunks") or [])
    if not body.strip():
        return
    if len(body) > FINAL_INPUT_CHARS:
        half = FINAL_INPUT_CHARS // 2
        body = body[:half] + "\n\n[…middle omitted…]\n\n" + body[-half:]
    notes = "\n".join(f"- {n['kind']}: {n['text']}" for c in doc.get("chunks") or [] for n in c.get("notes") or [])
    try:
        reply = await _llm.chat(FINAL_SYSTEM, f"Transcript:\n{body}\n\nMargin notes:\n{notes or '(none)'}",
                                max_tokens=700, timeout=CLEANUP_TIMEOUT_S)
        obj = _llm.parse_json_object(reply)
    except _llm.LocalLLMUnavailable as e:
        log.info("transcripts: final summary unavailable (%s); rolling summary kept", e)
        return
    summary = str(obj.get("summary") or "").strip()[:4000]
    if summary:
        doc["summary"] = summary
        doc["final"] = True
    title = " ".join(str(obj.get("title") or "").split())[:120]
    if title and not doc.get("title"):
        doc["title"] = title


# ─── markdown ───────────────────────────────────────────────────────────

def _hms(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%H:%M:%S")
    except (TypeError, ValueError):
        return ""


def default_title(doc: dict[str, Any]) -> str:
    try:
        t = datetime.fromisoformat(doc["started"]).astimezone()
        return f"Transcript {t:%Y-%m-%d %H:%M}"
    except (KeyError, TypeError, ValueError):
        return "Transcript"


def to_markdown(doc: dict[str, Any]) -> str:
    out = [f"# {doc.get('title') or default_title(doc)}", ""]
    meta = f"Started {doc.get('started') or '?'}"
    if doc.get("ended"):
        meta += f" · ended {doc['ended']}"
    out += [meta + f" · {len(doc.get('raw') or [])} raw lines", ""]
    if doc.get("summary"):
        out += ["## Summary", "", doc["summary"], ""]
    notes = [n for c in doc.get("chunks") or [] for n in c.get("notes") or []]
    if notes:
        out += ["## Notes", ""]
        for kind in NOTE_KINDS:
            items = [n["text"] for n in notes if n["kind"] == kind]
            if items:
                out += [f"### {NOTE_LABELS[kind]}", ""] + [f"- {t}" for t in items] + [""]
    if doc.get("chunks"):
        out += ["## Transcript (cleaned)", ""]
        for c in doc["chunks"]:
            out += [c.get("text", ""), ""]
    upto = cleaned_upto(doc)
    if doc.get("raw") and upto < len(doc["raw"]):
        out += ["_Not cleaned yet:_", "", fallback_text(doc["raw"][upto:]), ""]
    out += ["## Raw transcript", ""]
    for r in doc.get("raw") or []:
        out.append(f"- `{_hms(r.get('at', ''))}` **{r.get('speaker') or 'Speaker'}:** {r['text']}")
    return "\n".join(out).rstrip() + "\n"


def summary_row(doc: dict[str, Any]) -> dict[str, Any]:
    return {"id": doc["id"], "title": doc.get("title") or default_title(doc),
            "started": doc.get("started"), "ended": doc.get("ended"), "status": doc.get("status"),
            "lines": len(doc.get("raw") or []), "summary": (doc.get("summary") or "")[:240]}


def list_sessions() -> list[dict[str, Any]]:
    if not DIR.is_dir():
        return []
    rows = []
    for p in DIR.glob("tx-*.json"):
        try:
            rows.append(summary_row(json.loads(p.read_text())))
        except (OSError, ValueError, KeyError):
            continue
    rows.sort(key=lambda r: r.get("started") or "", reverse=True)
    return rows


# ─── routes ─────────────────────────────────────────────────────────────

router = APIRouter(prefix="/api/voice/transcripts")


async def _body(request: Request) -> dict[str, Any]:
    try:
        b = await request.json()
    except ValueError:
        return {}
    return b if isinstance(b, dict) else {}


@router.get("")
async def tx_list() -> JSONResponse:
    return JSONResponse({"sessions": await asyncio.to_thread(list_sessions)})


@router.post("")
async def tx_new(request: Request) -> JSONResponse:
    b = await _body(request)
    doc = await asyncio.to_thread(new_session, str(b.get("title") or ""))
    return JSONResponse(doc)


@router.get("/{sid}")
async def tx_get(sid: str) -> JSONResponse:
    with _FILE_LOCK:
        doc = _load(sid)
    return JSONResponse(doc)


@router.post("/{sid}/lines")
async def tx_lines(sid: str, request: Request) -> JSONResponse:
    b = await _body(request)
    return JSONResponse(await asyncio.to_thread(append_lines, sid, b.get("lines")))


@router.post("/{sid}/cleanup")
async def tx_cleanup(sid: str, request: Request) -> JSONResponse:
    b = await _body(request)
    _path(sid)
    return JSONResponse(await cleanup(sid, final=bool(b.get("final"))))


@router.get("/{sid}/markdown")
async def tx_markdown(sid: str, download: int = 0) -> Response:
    with _FILE_LOCK:
        doc = _load(sid)
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    if download:
        headers["Content-Disposition"] = f'attachment; filename="{sid}.md"'
    return Response(to_markdown(doc), media_type="text/markdown; charset=utf-8", headers=headers)
