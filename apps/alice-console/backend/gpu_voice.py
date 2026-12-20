"""Client for alice-voice-gpu (apps/alice-console/gpu_voice/), the speech
separation service on the grandparents' 3070 box, reached over WireGuard.

    separate(wav_bytes) → [stem_a_wav, stem_b_wav]   (8 kHz mono WAVs)
    emotion(wav, segs)  → [{a, v, d} | None] per segment (counselor affect)
    laughter(wav)       → [{s, e, p, kind}] laugh spans (counselor affect)
    health()            → the service's /health plus ``rtt_ms``

For a later diarization worker; nothing in STT calls this. Every failure
(not configured, unreachable, 401, busy, bad reply) raises
``GpuVoiceUnavailable`` so a caller can carry on without separation.

Config (per host, outside the tree):
  ALICE_CONSOLE_GPU_VOICE_URL         e.g. http://10.200.0.2:8790 (unset = off)
  ALICE_CONSOLE_GPU_VOICE_TOKEN_FILE  default ~/.config/alice-console/gpu-voice.token (mode 600)
"""
from __future__ import annotations

import base64
import os
import stat
import time
from pathlib import Path
from typing import Any

import httpx

CONNECT_S = 3.0
SEPARATE_TIMEOUT_S = 30.0   # cold start loads the model (~seconds) before the first job


class GpuVoiceUnavailable(RuntimeError):
    """The service can't do it now. ``busy`` is True when it said so (503)."""

    def __init__(self, msg: str, *, busy: bool = False) -> None:
        super().__init__(msg)
        self.busy = busy


def _url() -> str:
    return os.environ.get("ALICE_CONSOLE_GPU_VOICE_URL", "").strip().rstrip("/")


def _token_file() -> Path:
    return Path(os.environ.get("ALICE_CONSOLE_GPU_VOICE_TOKEN_FILE",
                               "~/.config/alice-console/gpu-voice.token")).expanduser()


def configured() -> bool:
    return bool(_url())


def _token() -> str:
    p = _token_file()
    try:
        if p.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise GpuVoiceUnavailable(f"{p} must be mode 600")
        return p.read_text().strip()
    except OSError as e:
        raise GpuVoiceUnavailable(f"token unreadable ({type(e).__name__})")


def _client(timeout: float, transport: httpx.BaseTransport | None = None) -> httpx.Client:
    if not configured():
        raise GpuVoiceUnavailable("gpu voice not configured")
    return httpx.Client(base_url=_url(), transport=transport,
                        headers={"Authorization": f"Bearer {_token()}"},
                        timeout=httpx.Timeout(timeout, connect=CONNECT_S))


def _check(r: httpx.Response) -> dict[str, Any]:
    if r.status_code == 503:
        raise GpuVoiceUnavailable(_detail(r), busy=True)
    if r.status_code != 200:
        raise GpuVoiceUnavailable(f"HTTP {r.status_code}: {_detail(r)}")
    try:
        return r.json()
    except ValueError:
        raise GpuVoiceUnavailable("bad reply (not json)")


def _detail(r: httpx.Response) -> str:
    try:
        return str(r.json().get("detail"))[:200]
    except (ValueError, AttributeError):
        return r.text[:200]


def health(*, transport: httpx.BaseTransport | None = None) -> dict[str, Any]:
    """The service's /health, plus ``rtt_ms`` (the WAN round trip)."""
    try:
        with _client(5.0, transport) as c:
            t0 = time.perf_counter()
            r = c.get("/health")
            rtt = (time.perf_counter() - t0) * 1000
    except httpx.HTTPError as e:
        raise GpuVoiceUnavailable(f"unreachable ({type(e).__name__})")
    out = _check(r)
    out["rtt_ms"] = round(rtt, 1)
    return out


def separate(audio: bytes, filename: str = "clip.wav", *,
             transport: httpx.BaseTransport | None = None) -> list[bytes]:
    """Split a 2-speaker clip (wav/flac/ogg, ≤15 s) into two WAV stems."""
    try:
        with _client(SEPARATE_TIMEOUT_S, transport) as c:
            r = c.post("/separate", files={"audio": (filename, audio, "application/octet-stream")})
    except httpx.HTTPError as e:
        raise GpuVoiceUnavailable(f"unreachable ({type(e).__name__})")
    j = _check(r)
    try:
        stems = [base64.b64decode(s, validate=True) for s in j["stems"]]
    except (KeyError, TypeError, ValueError):
        raise GpuVoiceUnavailable("bad reply (stems)")
    if len(stems) != 2 or not all(s[:4] == b"RIFF" for s in stems):
        raise GpuVoiceUnavailable("bad reply (expected 2 wav stems)")
    return stems


EMOTION_TIMEOUT_S = 20.0    # cold start loads wav2vec2-large (~seconds)


def emotion(audio: bytes, segments: list[tuple[float, float]] | None = None, filename: str = "clip.wav", *,
            timeout: float = EMOTION_TIMEOUT_S,
            transport: httpx.BaseTransport | None = None) -> list[dict[str, float] | None]:
    """Arousal / valence / dominance (~0-1) per segment of a clip (seconds;
    the whole clip when none). A segment too short to score → None."""
    import json as _json

    segs = [[round(float(a), 3), round(float(b), 3)] for a, b in (segments or [])]
    try:
        with _client(timeout, transport) as c:
            r = c.post("/emotion", files={"audio": (filename, audio, "application/octet-stream")},
                       data={"segments": _json.dumps(segs)} if segs else None)
    except httpx.HTTPError as e:
        raise GpuVoiceUnavailable(f"unreachable ({type(e).__name__})")
    j = _check(r)
    scores = j.get("scores")
    if not isinstance(scores, list) or (segs and len(scores) != len(segs)):
        raise GpuVoiceUnavailable("bad reply (scores)")
    out: list[dict[str, float] | None] = []
    for s in scores:
        if isinstance(s, dict) and all(isinstance(s.get(k), (int, float)) for k in ("a", "v", "d")):
            out.append({k: float(s[k]) for k in ("a", "v", "d")})
        else:
            out.append(None)
    return out


LAUGH_TIMEOUT_S = 20.0      # cold start loads AST (~seconds)
LAUGH_KINDS = ("giggle", "snicker", "belly", "chuckle")


def laughter(audio: bytes, filename: str = "clip.wav", *, timeout: float = LAUGH_TIMEOUT_S,
             transport: httpx.BaseTransport | None = None) -> list[dict[str, Any]]:
    """Laughs in a clip: [{s, e, p, kind: {giggle|snicker|belly|chuckle: score}}]
    (seconds into the clip; p = laugh score, AudioSet-calibrated, ≥ 0.15)."""
    try:
        with _client(timeout, transport) as c:
            r = c.post("/laughter", files={"audio": (filename, audio, "application/octet-stream")})
    except httpx.HTTPError as e:
        raise GpuVoiceUnavailable(f"unreachable ({type(e).__name__})")
    j = _check(r)
    spans = j.get("spans")
    if not isinstance(spans, list):
        raise GpuVoiceUnavailable("bad reply (spans)")
    out = []
    for sp in spans:
        try:
            s, e, p = float(sp["s"]), float(sp["e"]), float(sp["p"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (0 <= s < e and 0 <= p <= 1):
            continue
        kind = sp.get("kind") if isinstance(sp.get("kind"), dict) else {}
        out.append({"s": s, "e": e, "p": p,
                    "kind": {k: float(kind[k]) for k in LAUGH_KINDS if isinstance(kind.get(k), (int, float))}})
    return out
