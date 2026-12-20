"""Voice mode for the console chat: push-to-talk STT + spoken replies.

    POST /api/voice/transcribe   multipart ``audio`` → {"text": "..."}
    POST /api/voice/speak        {"text": "..."}     → audio/wav
    GET  /api/voice/status                            → {"enabled", "backend"}

The transcript is NOT sent to Alice here — the browser feeds it into the
normal ``POST /api/chat`` path, so a voice message is byte-for-byte a
typed one.

Engines run in-process on the CPU (``ALICE_CONSOLE_VOICE``):
  * ``local`` (default) — Parakeet TDT 0.6B v3 (onnx-asr int8) for STT (``ALICE_CONSOLE_STT=whisper`` → faster-whisper ``small.en``),
    kokoro-onnx for TTS. CPU only: the hosts' GPUs are the live LLM
    resource. Models load lazily on first use; Kokoro's two model files
    download once into ``ALICE_CONSOLE_VOICE_DIR``.
  * ``fake`` — deterministic stand-ins for tests / local browser passes.
  * ``off`` — endpoints answer 503; the mic button hides itself.
"""
from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Any, Protocol

from fastapi import APIRouter, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response

log = logging.getLogger("alice-console.voice")

VOICE_BACKEND = os.environ.get("ALICE_CONSOLE_VOICE", "local").strip().lower() or "local"
VOICE_DIR = Path(
    os.environ.get("ALICE_CONSOLE_VOICE_DIR", str(Path.home() / ".cache/alice-console/voice"))
).expanduser()
# STT engine: ``parakeet`` (default) or ``whisper``. See scripts/stt_eval.py
# for the numbers behind the default.
STT_ENGINE = os.environ.get("ALICE_CONSOLE_STT", "parakeet").strip().lower() or "parakeet"
PARAKEET_MODEL = "nemo-parakeet-tdt-0.6b-v3"
WHISPER_MODEL = "small.en"
STT_RATE = 16000
PAD_S = 0.5             # silence added on each side of a clip
SILENCE_RMS = 0.003     # loudest 30 ms window below this = no speech (~-50 dBFS)
TTS_VOICE = "af_sarah"
CPU_THREADS = 8                     # leave the rest of the box alone
MAX_AUDIO_BYTES = 20 * 1024 * 1024  # ~10 min of opus; PTT clips are seconds
MAX_SPEAK_CHARS = 2000              # longer replies are cut at a sentence
KOKORO_URLS = {
    "kokoro-v1.0.onnx": "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx",
    "voices-v1.0.bin": "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin",
}


class STT(Protocol):
    def transcribe(self, path: Path) -> str: ...


class TTS(Protocol):
    def synth(self, text: str) -> bytes: ...  # WAV bytes


# ─── text shaping for speech ─────────────────────────────────────────────

_CODE_BLOCK = re.compile(r"```.*?```", re.S)
_INLINE_CODE = re.compile(r"`([^`]*)`")
_MD_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_URL = re.compile(r"https?://\S+")
_MD_MARKS = re.compile(r"(^|\s)#{1,6}\s+|[*_~>|]+", re.M)
_BULLET = re.compile(r"^\s*(?:[-+•]|\d+[.)])\s+", re.M)


def speech_text(text: str, limit: int = MAX_SPEAK_CHARS) -> str:
    """Markdown reply → what should be read aloud.

    Code blocks and URLs are not read; link text is; formatting marks go.
    Over ``limit`` the text is cut at the last sentence end before it.
    """
    t = _CODE_BLOCK.sub(" (code omitted) ", text or "")
    t = _MD_LINK.sub(r"\1", t)
    t = _URL.sub(" (link) ", t)
    t = _INLINE_CODE.sub(r"\1", t)
    t = _BULLET.sub("", t)
    t = _MD_MARKS.sub(lambda m: m.group(1) or " ", t)
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\s*\n\s*", "\n", t).strip()
    if len(t) > limit:
        cut = t[:limit]
        end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "), cut.rfind("\n"))
        t = (cut[: end + 1] if end > limit // 2 else cut).rstrip()
    return t


def wav_bytes(samples: Any, rate: int) -> bytes:
    """float32 [-1, 1] mono samples (numpy array or list) → 16-bit WAV."""
    try:
        import numpy as np

        pcm = (np.clip(np.asarray(samples, dtype="float32"), -1.0, 1.0) * 32767).astype("<i2").tobytes()
    except ImportError:  # fake backend without numpy
        import struct

        pcm = b"".join(struct.pack("<h", int(max(-1.0, min(1.0, s)) * 32767)) for s in samples)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


# ─── engines ─────────────────────────────────────────────────────────────


def load_clip(path: Path):
    """Any browser clip (webm/opus, mp4/aac, wav) → 16 kHz mono float32."""
    from faster_whisper.audio import decode_audio  # PyAV under the hood

    return decode_audio(str(path), sampling_rate=STT_RATE)


def prepare_clip(x):
    """Pad a push-to-talk clip for the recogniser; None when it holds no speech.

    PTT clips start and stop right on the words, and both model families
    misread a word that touches the clip edge ("hello" → "below."), so
    PAD_S of silence goes on each side. A clip whose loudest 30 ms window
    is below SILENCE_RMS is silence: nothing is run, so the model can't
    invent a "Thank you." for it.
    """
    import numpy as np

    x = np.asarray(x, dtype="float32")
    f = STT_RATE * 30 // 1000
    n = len(x) // f
    if n == 0 or float(np.sqrt((x[: n * f].reshape(n, f) ** 2).mean(axis=1)).max()) < SILENCE_RMS:
        return None
    pad = np.zeros(int(PAD_S * STT_RATE), dtype="float32")
    return np.concatenate([pad, x, pad])


_LATIN = re.compile(r"[A-Za-z0-9]")


def clean_transcript(text: str) -> str:
    """Collapse whitespace; "" for output with no English letters or digits
    (a lone "." on noise, or Parakeet v3 — multilingual — answering a
    clipped "hello" in Cyrillic)."""
    text = " ".join((text or "").split())
    return text if _LATIN.search(text) else ""


class FasterWhisperSTT:
    def __init__(self, model: str = WHISPER_MODEL) -> None:
        self._name = model
        self._model = None
        self._lock = threading.Lock()

    def _load(self):
        with self._lock:
            if self._model is None:
                from faster_whisper import WhisperModel

                self._model = WhisperModel(
                    self._name, device="cpu", compute_type="int8", cpu_threads=CPU_THREADS,
                    download_root=str(VOICE_DIR / "whisper"),
                )
        return self._model

    def transcribe(self, path: Path) -> str:
        x = prepare_clip(load_clip(path))
        if x is None:
            return ""
        # No vad_filter: the user already delimited speech with the button,
        # and Silero drops a clipped first word outright.
        segments, _info = self._load().transcribe(
            x, language="en", beam_size=5, vad_filter=False,
            condition_on_previous_text=False, without_timestamps=True,
        )
        kept = [s.text.strip() for s in segments
                if not (s.no_speech_prob > 0.6 and s.avg_logprob < -1.0)]
        return clean_transcript(" ".join(kept))


class ParakeetSTT:
    """NVIDIA Parakeet TDT 0.6B (onnx-asr, int8 ONNX, CPU)."""

    def __init__(self, model: str = PARAKEET_MODEL) -> None:
        self._name = model
        self._model = None
        self._lock = threading.Lock()

    def _load(self):
        with self._lock:
            if self._model is None:
                import onnx_asr
                import onnxruntime as rt

                so = rt.SessionOptions()
                so.intra_op_num_threads = CPU_THREADS
                so.inter_op_num_threads = 1
                self._model = onnx_asr.load_model(
                    self._name, str(VOICE_DIR / "parakeet" / self._name), quantization="int8",
                    sess_options=so, providers=["CPUExecutionProvider"],
                )
        return self._model

    def transcribe(self, path: Path) -> str:
        x = prepare_clip(load_clip(path))
        if x is None:
            return ""
        return clean_transcript(self._load().recognize(x, sample_rate=STT_RATE))


def _fetch(url: str, dest: Path) -> None:
    import httpx

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    with httpx.stream("GET", url, follow_redirects=True, timeout=httpx.Timeout(30.0, read=300.0)) as r:
        r.raise_for_status()
        with tmp.open("wb") as fh:
            for chunk in r.iter_bytes(1 << 20):
                fh.write(chunk)
    tmp.replace(dest)


class KokoroTTS:
    def __init__(self, voice: str = TTS_VOICE) -> None:
        self._voice = voice
        self._k = None
        self._lock = threading.Lock()

    def _load(self):
        with self._lock:
            if self._k is None:
                os.environ.setdefault("OMP_NUM_THREADS", str(CPU_THREADS))
                from kokoro_onnx import Kokoro  # before any download: no deps, no fetch

                d = VOICE_DIR / "kokoro"
                for name, url in KOKORO_URLS.items():
                    if not (d / name).exists():
                        log.info("voice: downloading %s", name)
                        _fetch(url, d / name)

                self._k = Kokoro(str(d / "kokoro-v1.0.onnx"), str(d / "voices-v1.0.bin"))
        return self._k

    def synth(self, text: str) -> bytes:
        samples, rate = self._load().create(text, voice=self._voice, speed=1.0, lang="en-us")
        return wav_bytes(samples, rate)


class FakeSTT:
    """Returns ``ALICE_CONSOLE_VOICE_FAKE_TEXT`` (default fixed phrase)."""

    def transcribe(self, path: Path) -> str:
        if path.stat().st_size == 0:
            return ""
        return os.environ.get("ALICE_CONSOLE_VOICE_FAKE_TEXT", "hello alice this is a voice test")


class FakeTTS:
    """A short 440 Hz beep, length scaled to the text (max 1.5 s)."""

    def synth(self, text: str) -> bytes:
        import math

        rate = 16000
        n = int(rate * min(1.5, 0.2 + 0.01 * len(text)))
        return wav_bytes([0.2 * math.sin(2 * math.pi * 440 * i / rate) for i in range(n)], rate)


_ENGINES: dict[str, Any] = {}


def engines() -> tuple[STT, TTS] | None:
    if VOICE_BACKEND == "off":
        return None
    if not _ENGINES:
        if VOICE_BACKEND == "fake":
            _ENGINES.update(stt=FakeSTT(), tts=FakeTTS())
        else:
            stt = FasterWhisperSTT() if STT_ENGINE == "whisper" else ParakeetSTT()
            _ENGINES.update(stt=stt, tts=KokoroTTS())
    return _ENGINES["stt"], _ENGINES["tts"]


def start_warmup() -> None:
    """Load the local models in the background so the first press isn't
    a 5-25 s wait (first boot also downloads Kokoro, ~340 MB)."""
    if VOICE_BACKEND != "local":
        return

    def _warm() -> None:
        try:
            e = engines()
            if e is None:
                return
            e[0]._load()
            e[1]._load()
            log.info("voice: models loaded")
        except Exception as ex:  # missing deps / offline: endpoints report it per call
            log.warning("voice: warm-up failed: %s", ex)

    threading.Thread(target=_warm, name="voice-warmup", daemon=True).start()


# One job of each kind at a time: CPU inference, a burst of taps shouldn't
# fan out into N parallel model runs.
_STT_SEM = asyncio.Semaphore(1)
_TTS_SEM = asyncio.Semaphore(1)


# ─── routes ──────────────────────────────────────────────────────────────

router = APIRouter(prefix="/api/voice")


def _require() -> tuple[STT, TTS]:
    e = engines()
    if e is None:
        raise HTTPException(status_code=503, detail="voice disabled on this host")
    return e


@router.get("/status")
async def voice_status() -> JSONResponse:
    return JSONResponse({"enabled": VOICE_BACKEND != "off", "backend": VOICE_BACKEND})


@router.post("/transcribe")
async def voice_transcribe(audio: UploadFile) -> JSONResponse:
    stt, _ = _require()
    suffix = Path(audio.filename or "clip.webm").suffix[:8] or ".webm"
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        path = Path(tmp.name)
        n = 0
        while chunk := await audio.read(1 << 20):
            n += len(chunk)
            if n > MAX_AUDIO_BYTES:
                path.unlink(missing_ok=True)
                raise HTTPException(status_code=413, detail="recording too long")
            tmp.write(chunk)
    try:
        async with _STT_SEM:
            t0 = time.perf_counter()
            text = await asyncio.to_thread(stt.transcribe, path)
            ms = round((time.perf_counter() - t0) * 1000, 1)
    except HTTPException:
        raise
    except Exception as e:  # decode failure, model load failure
        log.warning("voice: transcribe failed: %s", e)
        raise HTTPException(status_code=500, detail=f"transcription failed ({type(e).__name__})")
    finally:
        path.unlink(missing_ok=True)
    # ``ms``: model time only (no upload / queueing) — the browser's
    # conversation mode reports it in its latency breakdown.
    return JSONResponse({"text": text, "bytes": n, "ms": ms})


@router.post("/speak")
async def voice_speak(request: Request) -> Response:
    _, tts = _require()
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="json body required")
    text = speech_text(str((body or {}).get("text") or ""))
    if not text:
        raise HTTPException(status_code=400, detail="nothing to say")
    try:
        async with _TTS_SEM:
            t0 = time.perf_counter()
            wav = await asyncio.to_thread(tts.synth, text)
            ms = round((time.perf_counter() - t0) * 1000, 1)
    except Exception as e:
        log.warning("voice: synth failed: %s", e)
        raise HTTPException(status_code=500, detail=f"speech failed ({type(e).__name__})")
    return Response(content=wav, media_type="audio/wav",
                    headers={"Cache-Control": "no-store", "X-Voice-Ms": str(ms)})
