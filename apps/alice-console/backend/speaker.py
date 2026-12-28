"""Speaker identification for console voice messages (Jason, Katie, Junie, … any number).

Every clip that goes through ``/api/voice/transcribe`` is also embedded
with a CPU speaker-embedding model and scored (cosine) against the
enrolled speakers. The result rides back to the browser as an opaque,
single-use ``voice_token``; ``POST /api/chat`` resolves the token here,
so the speaker on a message is the server's verdict on the very clip
that was transcribed, never a name the client claims.

    GET    /api/voice/speakers          → enrolled names (never embeddings), prompts, policy
    PUT    /api/voice/speakers/<name>   multipart ``clips`` (3-8 WAVs) → enroll / re-enroll
    DELETE /api/voice/speakers/<name>   → forget

Model: 3D-Speaker ERes2Net (VoxCeleb, English, 16 kHz; Apache-2.0) run by
sherpa-onnx on 2 CPU threads (~10 ms for 1 s, ~50 ms for 5 s of audio).
Downloaded once into ``ALICE_CONSOLE_VOICE_DIR/speaker/`` and sha256-checked.

Storage: ``speakers.json`` next to ``passkeys.json`` (mode 600): per name,
the L2-normalised mean of the enrollment clips' embeddings. Scores of
every identification are appended to ``speaker-scores.jsonl`` (mode 600;
names + scores + speech length only, no audio or text) for tuning the
threshold on real enrollments.

Policy:
  * no one enrolled → identification is off; voice messages look as before
  * < MIN_SPEECH_S of speech → "short": embeddings of sub-second clips are
    unreliable, so the clip is not identified (PTT sends it tagged; the
    conversation mode treats it like an unknown voice)
  * best score ≥ THRESHOLD → that speaker, else "unknown"
  * Signal calls are judged over the whole call instead (calls/voices.py)
"""
from __future__ import annotations

import asyncio
import datetime as _dt
import hashlib
import json
import logging
import os
import re
import secrets
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Any, Protocol

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

log = logging.getLogger("alice-console.speaker")

RATE = 16000
MODEL_NAME = "3dspeaker_speech_eres2net_sv_en_voxceleb_16k.onnx"
MODEL_URL = ("https://github.com/k2-fsa/sherpa-onnx/releases/download/"
             "speaker-recongition-models/" + MODEL_NAME)
MODEL_SHA256 = "c4947caf150b8502fdd75bbe4089b971ab1ec42e90ee3ba547faca2cde44d9ee"
MODEL_ID = "eres2net-voxceleb-" + MODEL_SHA256[:8]
THREADS = 2
# Cosine threshold for a match. Set from scripts/speaker_eval.py on Kokoro
# voices (EER point, see PROJECT_PROFILE). Synthetic voices are only a
# proxy: retune from speaker-scores.jsonl once real enrollments exist.
THRESHOLD = float(os.environ.get("ALICE_CONSOLE_SPEAKER_THRESHOLD", "0.62"))
# Real phone clips from Jason (aimax1 speaker-scores.jsonl): 3.6 s → 0.73 and
# 6.4 s → 0.75 (accepted); 1.7 s → 0.59 and 1.2 s → 0.57 (him, rejected at
# 0.62). Short clips score lower, so they get a lower bar; and a band below
# the bar is "probably <name>" (ask, don't guess) instead of "unknown".
SHORT_CLIP_S = 2.5
THRESHOLD_SHORT = round(THRESHOLD - 0.07, 3)   # 0.55 by default
PROBABLE_MIN = 0.50
MIN_SPEECH_S = 1.0          # identify only clips with at least this much speech
ENROLL_MIN_SPEECH_S = 1.5   # per enrollment clip
ENROLL_CLIPS = (3, 8)
TOKEN_TTL_S = 600
NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
DISPLAY_RE = re.compile(r"^[^\W\d_][\w' .-]{0,39}$")
DEFAULT_NAMES = ("jason", "katie")
PROMPTS = (
    "The quick brown fox jumps over the lazy dog near the riverbank.",
    "Alice, please turn the kitchen lights down to fifty percent.",
    "My favorite season is autumn, when the leaves turn orange and red.",
    "Remind me to call the pharmacy tomorrow morning at nine thirty.",
    "She sells seashells by the seashore on sunny summer afternoons.",
)

_AUTH = Path(os.environ.get("ALICE_CONSOLE_AUTH",
                            str(Path.home() / ".config/alice-console/auth.json"))).expanduser()
SPEAKERS_FILE = _AUTH.with_name("speakers.json")
SCORES_LOG = _AUTH.with_name("speaker-scores.jsonl")


class Embedder(Protocol):
    def embed(self, x: Any) -> Any: ...  # float32 16 kHz mono → unit vector


# ─── audio helpers ───────────────────────────────────────────────────────


def decode(path: Path):
    """A clip → 16 kHz mono float32. The browser sends 16 kHz WAV; other
    containers go through the STT decoder (PyAV)."""
    import numpy as np

    try:
        with wave.open(str(path), "rb") as w:
            if w.getsampwidth() == 2:
                n, ch, rate = w.getnframes(), w.getnchannels(), w.getframerate()
                x = np.frombuffer(w.readframes(n), dtype="<i2").astype("float32") / 32768.0
                if ch > 1:
                    x = x.reshape(-1, ch).mean(axis=1)
                if rate != RATE:
                    t = np.arange(0, len(x) * RATE / rate) * rate / RATE
                    x = np.interp(t, np.arange(len(x)), x).astype("float32")
                return x
    except (wave.Error, EOFError):
        pass
    from faster_whisper.audio import decode_audio

    return decode_audio(str(path), sampling_rate=RATE)


def speech_seconds(x) -> float:
    """Seconds of 30 ms frames that carry speech: within 20 dB of the clip's
    loudest frame and above a -60 dBFS floor. Only the fallback when Silero
    didn't run (``identify(speech_s=…)`` takes Silero's, which is
    gain-invariant): hands-free phone audio peaks around -42 dBFS, and the
    old 0.01 (-40 dBFS) floor counted 0.0 s of speech in a 14 s clip, so
    every conversation clip came back "short"."""
    import numpy as np

    x = np.asarray(x, dtype="float32")
    f = RATE * 30 // 1000
    n = len(x) // f
    if n == 0:
        return 0.0
    rms = np.sqrt((x[: n * f].reshape(n, f) ** 2).mean(axis=1))
    floor = max(0.001, float(rms.max()) * 0.1)
    return round(float((rms > floor).sum()) * 0.03, 2)


def _unit(v):
    import numpy as np

    v = np.asarray(v, dtype="float32")
    n = float(np.linalg.norm(v))
    return v / n if n > 0 else v


# ─── embedders ───────────────────────────────────────────────────────────


class SherpaEmbedder:
    def __init__(self, model_dir: Path) -> None:
        self._dir = model_dir
        self._ex = None
        self._lock = threading.Lock()

    def _load(self):
        with self._lock:
            if self._ex is None:
                import sherpa_onnx  # before any download: no dep, no fetch

                path = self._dir / MODEL_NAME
                if not path.exists():
                    from .voice import _fetch

                    log.info("speaker: downloading %s", MODEL_NAME)
                    _fetch(MODEL_URL, path)
                h = hashlib.sha256(path.read_bytes()).hexdigest()
                if h != MODEL_SHA256:
                    path.unlink(missing_ok=True)
                    raise RuntimeError(f"speaker model checksum mismatch ({h[:12]})")
                self._ex = sherpa_onnx.SpeakerEmbeddingExtractor(
                    sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                        model=str(path), num_threads=THREADS, provider="cpu"))
        return self._ex

    def embed(self, x):
        import numpy as np

        ex = self._load()
        s = ex.create_stream()
        s.accept_waveform(RATE, np.asarray(x, dtype="float32"))
        s.input_finished()
        return _unit(ex.compute(s))


class FakeEmbedder:
    """Deterministic stand-in for tests / browser passes: the clip's
    log-spaced spectrum, so two different test tones are two speakers."""

    def embed(self, x):
        import numpy as np

        x = np.asarray(x, dtype="float32")
        spec = np.abs(np.fft.rfft(x * np.hanning(len(x)))) if len(x) else np.zeros(2)
        freqs = np.fft.rfftfreq(max(len(x), 2), 1 / RATE)[: len(spec)]
        edges = np.geomspace(80, 4000, 49)
        bands = [spec[(freqs >= lo) & (freqs < hi)].sum() for lo, hi in zip(edges[:-1], edges[1:])]
        v = np.log1p(np.asarray(bands, dtype="float32"))
        v = np.convolve(v, [0.25, 0.5, 1.0, 0.5, 0.25], mode="same")  # neighbours blur
        return _unit(v - v.mean())


_EMB: dict[str, Any] = {}


def embedder() -> Embedder | None:
    from . import voice

    if voice.VOICE_BACKEND == "off":
        return None
    if "e" not in _EMB:
        _EMB["e"] = FakeEmbedder() if voice.VOICE_BACKEND == "fake" else SherpaEmbedder(
            voice.VOICE_DIR / "speaker")
    return _EMB["e"]


# ─── enrollment store ────────────────────────────────────────────────────

_store_lock = threading.Lock()


def _write_600(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def load_store() -> dict[str, Any]:
    try:
        d = json.loads(SPEAKERS_FILE.read_text())
        if isinstance(d, dict) and isinstance(d.get("speakers"), dict):
            return d
    except (OSError, ValueError):
        pass
    return {"version": 1, "speakers": {}}


def _model_id() -> str:
    from . import voice

    return MODEL_ID if voice.VOICE_BACKEND != "fake" else "fake"


def enrolled() -> dict[str, Any]:
    """Speakers enrolled with the current model (an entry from another
    model can't be compared and needs re-enrolling)."""
    mid = _model_id()
    return {k: v for k, v in load_store()["speakers"].items() if v.get("model") == mid}


def save_speaker(name: str, emb, clips: int, consistency: float, display: str | None = None) -> None:
    with _store_lock:
        d = load_store()
        d["speakers"][name] = {
            "display": display or name.capitalize(), "model": _model_id(), "clips": clips,
            "consistency": round(consistency, 4),
            "enrolled_at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
            "embedding": [round(float(v), 6) for v in emb],
        }
        _write_600(SPEAKERS_FILE, json.dumps(d))


def delete_speaker(name: str) -> bool:
    with _store_lock:
        d = load_store()
        if name not in d["speakers"]:
            return False
        del d["speakers"][name]
        d.get("phone", {}).pop(name, None)
        _write_600(SPEAKERS_FILE, json.dumps(d))
        return True


# A second voiceprint, learned on a Signal call when somebody asked for it
# (calls/learn.py). It is kept next to the first ("phone" in the same file), counts
# only on calls, and is forgotten with the person or on its own.


def phone_prints() -> dict[str, Any]:
    mid = _model_id()
    return {k: v for k, v in (load_store().get("phone") or {}).items() if v.get("model") == mid}


def save_phone(name: str, emb, clips: int, speech_s: float) -> dict[str, Any] | None:
    """→ the one it replaces, for ``restore_phone``."""
    return restore_phone(name, {
        "model": _model_id(), "clips": clips, "speech_s": round(speech_s, 1),
        "enrolled_at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
        "embedding": [round(float(v), 6) for v in emb]})


def restore_phone(name: str, entry: dict[str, Any] | None) -> dict[str, Any] | None:
    """Put this phone voiceprint in the place of whatever is there (``None``: nothing)."""
    with _store_lock:
        d = load_store()
        phone = d.setdefault("phone", {})
        before = phone.pop(name, None)
        if entry is not None and name in d["speakers"]:
            phone[name] = entry
        if entry is not None or before is not None:
            _write_600(SPEAKERS_FILE, json.dumps(d))
    return before


# ─── identification ──────────────────────────────────────────────────────


def score_all(emb, people: dict[str, Any]) -> dict[str, float]:
    import numpy as np

    return {k: round(float(np.dot(emb, np.asarray(v["embedding"], dtype="float32"))), 4)
            for k, v in people.items()}


def threshold_for(speech_s: float) -> float:
    """The match bar for a clip with this much speech."""
    return THRESHOLD_SHORT if speech_s < SHORT_CLIP_S else THRESHOLD


def decide(scores: dict[str, float], speech_s: float, threshold: float | None = None) -> str:
    """→ enrolled name, "probably:<name>", "unknown", or "short"."""
    if speech_s < MIN_SPEECH_S:
        return "short"
    if not scores:
        return "unknown"
    thr = threshold_for(speech_s) if threshold is None else threshold
    best = max(scores, key=scores.get)
    if scores[best] >= thr:
        return best
    if threshold is None and scores[best] >= PROBABLE_MIN:
        return "probably:" + best
    return "unknown"


def _log_scores(rec: dict[str, Any]) -> None:
    try:
        SCORES_LOG.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(SCORES_LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except OSError as e:
        log.warning("speaker: score log failed: %s", e)


def identify(x, speech_s: float | None = None) -> dict[str, Any] | None:
    """Embed a decoded clip and score it against everyone enrolled.

    The embedding (``emb``) is computed whenever there's enough speech, even
    with no one enrolled: unrecognized voices are clustered for "Who is
    this?" (backend/clusters.py). ``id_on`` is False when no one is enrolled;
    then the browser sees no verdict and nothing is held or tagged. None only
    when voice is off. ``speech_s``: the clip's speech length from Silero
    (backend/vad.py), when it ran; else measured here by energy."""
    people = enrolled()
    emb_ = embedder()
    if emb_ is None:
        return None
    sp = round(float(speech_s), 2) if speech_s is not None else speech_seconds(x)
    t0 = time.perf_counter()
    emb = emb_.embed(x) if sp >= MIN_SPEECH_S else None
    scores = score_all(emb, people) if emb is not None and people else {}
    ms = round((time.perf_counter() - t0) * 1000, 1)
    who = decide(scores, sp)
    if people:
        _log_scores({"ts": time.time(), "kind": "identify", "speech_s": sp, "scores": scores,
                     "decision": who, "threshold": threshold_for(sp), "ms": ms})
    out: dict[str, Any] = {"speaker": who, "speech_s": sp, "ms": ms, "id_on": bool(people), "emb": emb}
    if who.startswith("probably:"):
        cand = who.split(":", 1)[1]
        out["display"] = people[cand].get("display") or cand.capitalize()
        out["score"] = scores[cand]
    elif who not in ("unknown", "short"):
        out["display"] = people[who].get("display") or who.capitalize()
        out["score"] = scores[who]
    return out


def merge_clip(slug: str, display: str, emb) -> bool:
    """A clip Jason/Katie confirmed is ``slug``: fold it into that voiceprint
    (weighted by clip count), or start a new person from it. Confirmed by a
    human, so no score bar. Returns True when it merged into someone."""
    import numpy as np

    e = _unit(emb)
    with _store_lock:
        d = load_store()
        p = d["speakers"].get(slug)
        if p and p.get("model") == _model_id():
            n = int(p.get("clips") or 1)
            p["embedding"] = [round(float(v), 6) for v in _unit(
                (np.asarray(p["embedding"], dtype="float32") * n + e) / (n + 1))]
            p["clips"] = n + 1
            p["confirmed_clips"] = int(p.get("confirmed_clips", 0)) + 1
            _write_600(SPEAKERS_FILE, json.dumps(d))
            return True
    save_speaker(slug, e, 1, 1.0, display)
    return False


REFINE_MIN_SCORE = 0.75   # only clips that are clearly this person…
REFINE_MIN_SPEECH_S = 2.0
REFINE_N_CAP = 50         # …and none of them can drag the voiceprint far


def refine(name: str, emb, score: float, speech_s: float) -> bool:
    """Fold a confidently-identified clip into that person's voiceprint, so
    it tracks their real voice / mic over time (explicit enrollment becomes
    optional). Weighted running mean, weight capped at REFINE_N_CAP."""
    import numpy as np

    if emb is None or score < REFINE_MIN_SCORE or speech_s < REFINE_MIN_SPEECH_S:
        return False
    with _store_lock:
        d = load_store()
        p = d["speakers"].get(name)
        if not p or p.get("model") != _model_id():
            return False
        n = min(int(p.get("refined", 0)) + int(p.get("clips") or 1), REFINE_N_CAP)
        p["embedding"] = [round(float(v), 6) for v in _unit(
            (np.asarray(p["embedding"], dtype="float32") * n + _unit(emb)) / (n + 1))]
        p["refined"] = int(p.get("refined", 0)) + 1
        _write_600(SPEAKERS_FILE, json.dumps(d))
    return True


# Single-use tokens: /transcribe's verdict → /api/chat. In memory (one
# uvicorn process); a restart between the two just makes the message
# "unverified", which shows as an unrecognized voice.
_tokens: dict[str, tuple[float, dict[str, Any]]] = {}
_tok_lock = threading.Lock()


# Recent verdicts in issue order (clip id, speaker, when), for inheritance:
# a short / unmatched clip right after a confident one (no other voice in
# between) is "probably" that person. The client proposes it (it knows the
# capture times); the server only accepts it when its own record agrees.
INHERIT_S = 15.0          # client rule: ≤5 s between captures; slack for STT + upload
_recent: list[tuple[float, str, str]] = []


def issue_token(result: dict[str, Any]) -> str:
    result = {k: v for k, v in result.items() if k != "emb"}
    tok = secrets.token_urlsafe(18)
    now = time.time()
    with _tok_lock:
        for k in [k for k, (exp, _) in _tokens.items() if exp < now]:
            del _tokens[k]
        _tokens[tok] = (now + TOKEN_TTL_S, result)
        if result.get("clip_id"):
            _recent.append((now, str(result["clip_id"]), str(result.get("speaker") or "")))
            del _recent[:-64]
    return tok


def _inherited(res: dict[str, Any], from_clip: str | None) -> str | None:
    """``probably:<name>`` when ``res`` (a short / unknown clip) may inherit
    the confident verdict of ``from_clip``: that clip was an enrolled name,
    came first, at most INHERIT_S earlier, and no other voice was identified
    (or guessed) in between."""
    if not from_clip or res.get("speaker") not in ("short", "unknown"):
        return None
    names = enrolled()
    with _tok_lock:
        rec = list(_recent)
    i = next((k for k, r in enumerate(rec) if r[1] == from_clip), None)
    j = next((k for k, r in enumerate(rec) if r[1] == res.get("clip_id")), None)
    if i is None or j is None or j <= i:
        return None
    t0, _, who = rec[i]
    if who not in names or rec[j][0] - t0 > INHERIT_S:
        return None
    for _, _, other in rec[i + 1:j]:
        base = other.split(":", 1)[1] if other.startswith(("probably:", "unconfirmed:")) else other
        if base in names and base != who or other.startswith("unconfirmed:"):
            return None
    return "probably:" + who


def consume_token(tok: str | None) -> dict[str, Any] | None:
    if not tok:
        return None
    with _tok_lock:
        item = _tokens.pop(str(tok), None)
    if not item or item[0] < time.time():
        return None
    return item[1]


def chat_speaker(voice: bool, token: str | None) -> str | None:
    """The ``speaker`` to store on a voice chat row: an enrolled name,
    "probably:<name>", "unconfirmed:<name>", "unknown", "short", or None
    when identification is off."""
    return chat_voice(voice, token)[0]


def chat_voice(voice: bool, token: str | None, text: str | None = None) -> tuple[str | None, str | None]:
    """(speaker, clip id) for a voice chat row, from /transcribe's token. The
    clip id lets "Who was this?" relabel the message later.

    ``multiple`` (a clip split into per-speaker lines by backend/diarize.py)
    holds only while ``text`` is still the server's lines: the "Name:" labels
    are trusted because the server wrote them. Edited lines → ``unknown``."""
    if not voice:
        return None, None
    res = consume_token(token)
    if res is not None:
        clip = res.get("clip_id")
        if res.get("speaker") == "multiple" and (
                text is None or " ".join(str(text).split()) != " ".join(str(res.get("text") or "").split())):
            return "unknown", clip
        # "It's Jason" / "Who said this?" tapped in this logged-in console before
        # sending: that confirmation outranks the voice-only verdict. Relabels
        # only ever name a person enrolled by such a tap, never a spoken claim.
        if clip:
            from . import clusters as _clusters

            rl = _clusters.relabels().get(clip)
            if rl and rl.get("speaker") in enrolled():
                return rl["speaker"], clip
        return res["speaker"], clip
    # No (valid) token: unverified. Only worth saying when ID is on.
    return ("unknown" if enrolled() else None), None


def chat_voice_multi(voice: bool, tokens: list[dict[str, Any]], text: str | None = None) -> tuple[str | None, str | None]:
    """(speaker, clip id) for a voice message stitched from several clips
    (conversation mode: one utterance = every VAD segment of it, each
    transcribed on its own). ``tokens``: ``[{token, inherit?}]`` in spoken
    order; ``inherit`` is the clip id of a confident clip the client says this
    one follows (checked by ``_inherited``).

    One enrolled name and nothing else that disagrees → that name; that name
    plus an unmatched clip → ``probably:<name>``; two enrolled names →
    ``unknown`` (the client keeps speakers apart, so this is rare);
    otherwise the best guess, else ``unknown`` / ``short``."""
    if not voice:
        return None, None
    if len(tokens) == 1 and not tokens[0].get("inherit"):
        return chat_voice(voice, tokens[0].get("token"), text)
    names = enrolled()
    verdicts: list[tuple[str, str | None]] = []
    for t in tokens[:8]:
        res = consume_token(t.get("token"))
        if res is None:
            verdicts.append(("unknown", None))
            continue
        clip = res.get("clip_id")
        who = str(res.get("speaker") or "unknown")
        if who == "multiple":
            who = "unknown"        # a diarized clip's lines don't survive stitching
        if clip:
            from . import clusters as _clusters

            rl = _clusters.relabels().get(clip)
            if rl and rl.get("speaker") in names:
                who = rl["speaker"]
        who = _inherited({**res, "speaker": who}, t.get("inherit")) or who
        verdicts.append((who, clip))
    if not verdicts:
        return ("unknown" if names else None), None
    known = {w for w, _ in verdicts if w in names}

    def base(w: str) -> str:
        return w.split(":", 1)[1] if w.startswith("probably:") else w

    if len(known) == 1:
        (name,) = known
        clip = next(c for w, c in verdicts if w == name)
        agree = all(w == name or w == "short" or w == "probably:" + name for w, _ in verdicts)
        return (name if agree else "probably:" + name), clip
    if len(known) > 1:
        return "unknown", verdicts[0][1]
    guesses = {base(w) for w, _ in verdicts if w.startswith("probably:")}
    if len(guesses) == 1:
        (g,) = guesses
        return "probably:" + g, next(c for w, c in verdicts if w == "probably:" + g)
    unconf = {w for w, _ in verdicts if w.startswith("unconfirmed:")}
    if len(unconf) == 1 and not guesses:
        (u,) = unconf
        return u, next(c for w, c in verdicts if w == u)
    if all(w == "short" for w, _ in verdicts):
        return "short", verdicts[0][1]
    return "unknown", verdicts[0][1]


# ─── routes ──────────────────────────────────────────────────────────────

router = APIRouter(prefix="/api/voice/speakers")
_SEM = asyncio.Semaphore(1)


@router.get("")
async def list_speakers() -> JSONResponse:
    mid = _model_id()
    rows, phone = [], phone_prints()
    for k, v in sorted(load_store()["speakers"].items()):
        rows.append({"name": k, "display": v.get("display") or k.capitalize(),
                     "clips": v.get("clips"), "enrolled_at": v.get("enrolled_at"),
                     "stale": v.get("model") != mid,
                     **({"phone": {k2: phone[k].get(k2) for k2 in ("enrolled_at", "speech_s")}} if k in phone else {})})
    return JSONResponse({
        "enabled": embedder() is not None, "speakers": rows, "defaults": list(DEFAULT_NAMES),
        "prompts": list(PROMPTS), "threshold": THRESHOLD, "min_speech_s": MIN_SPEECH_S,
        "enroll_min_speech_s": ENROLL_MIN_SPEECH_S, "path": str(SPEAKERS_FILE),
    })


# Verdict words, never a person's name ("Unknown" can't enroll and become a verdict).
RESERVED_NAMES = frozenset(("unknown", "short", "multiple", "overlapping"))


def person_slug_ok(name: str) -> bool:
    return bool(NAME_RE.match(name or "")) and name not in RESERVED_NAMES


def _check_name(name: str) -> str:
    name = (name or "").strip().lower()
    if not NAME_RE.match(name):
        raise HTTPException(status_code=400, detail="name: lowercase letters, digits, - or _")
    if name in RESERVED_NAMES:
        raise HTTPException(status_code=400, detail="that name is reserved")
    return name


def _enroll(paths: list[Path]) -> tuple[Any, float, list[dict[str, Any]]]:
    import numpy as np

    emb_ = embedder()
    if emb_ is None:
        raise HTTPException(status_code=503, detail="voice disabled on this host")
    embs, info = [], []
    for i, p in enumerate(paths):
        try:
            x = decode(p)
        except Exception:
            raise HTTPException(status_code=422, detail=f"clip {i + 1}: couldn't read the audio")
        sp = speech_seconds(x)
        info.append({"clip": i + 1, "speech_s": sp})
        if sp < ENROLL_MIN_SPEECH_S:
            raise HTTPException(status_code=422, detail=(
                f"clip {i + 1}: only {sp:.1f} s of speech — read the whole sentence"))
        embs.append(emb_.embed(x))
    mean = _unit(np.mean(embs, axis=0))
    # Leave-one-out: each clip against the mean of the others. One clip
    # far from the rest (someone else talking, a door slam) spoils it.
    worst = 1.0
    for i, e in enumerate(embs):
        rest = _unit(np.mean([f for j, f in enumerate(embs) if j != i], axis=0))
        s = float(np.dot(e, rest))
        info[i]["consistency"] = round(s, 3)
        worst = min(worst, s)
    if worst < THRESHOLD:
        bad = min(info, key=lambda r: r["consistency"])
        raise HTTPException(status_code=422, detail=(
            f"clip {bad['clip']} doesn't sound like the others — re-record it"))
    return mean, worst, info


@router.put("/{name}")
async def enroll(name: str, request: Request) -> JSONResponse:
    name = _check_name(name)
    form = await request.form(max_files=ENROLL_CLIPS[1] + 1)
    display = " ".join(str(form.get("display") or "").split())
    if display and not DISPLAY_RE.match(display):
        raise HTTPException(status_code=400, detail="display name: letters, spaces, ' . -")
    ups = [v for v in form.getlist("clips") if hasattr(v, "read")]
    if not ENROLL_CLIPS[0] <= len(ups) <= ENROLL_CLIPS[1]:
        raise HTTPException(status_code=400,
                            detail=f"send {ENROLL_CLIPS[0]}–{ENROLL_CLIPS[1]} clips")
    paths: list[Path] = []
    try:
        for up in ups:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
                tmp.write(await up.read())
                paths.append(Path(tmp.name))
        async with _SEM:
            mean, worst, info = await asyncio.to_thread(_enroll, paths)
    finally:
        for p in paths:
            p.unlink(missing_ok=True)
    await asyncio.to_thread(save_speaker, name, mean, len(paths), worst, display or None)
    _log_scores({"ts": time.time(), "kind": "enroll", "name": name, "clips": info})
    log.info("speaker: enrolled %s (%d clips, consistency %.3f)", name, len(paths), worst)
    return JSONResponse({"ok": True, "name": name, "clips": len(paths),
                         "consistency": round(worst, 3), "per_clip": info})


@router.delete("/{name}")
async def forget(name: str) -> JSONResponse:
    name = _check_name(name)
    if not await asyncio.to_thread(delete_speaker, name):
        raise HTTPException(status_code=404, detail="not enrolled")
    log.info("speaker: deleted %s", name)
    return JSONResponse({"ok": True})


@router.delete("/{name}/phone")
async def forget_phone(name: str) -> JSONResponse:
    name = _check_name(name)
    if await asyncio.to_thread(restore_phone, name, None) is None:
        raise HTTPException(status_code=404, detail="nothing learned on the phone")
    log.info("speaker: deleted what was learned of %s on the phone", name)
    return JSONResponse({"ok": True})
