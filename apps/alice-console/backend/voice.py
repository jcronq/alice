"""Voice mode for the console chat: push-to-talk STT + spoken replies.

    POST /api/voice/transcribe   multipart ``audio`` → {"text": "..."}
    POST /api/voice/speak        {"text": "..."}     → audio/wav
    POST /api/voice/speakable    {"text", "id"}      → NDJSON spoken sentences
    GET  /api/voice/status                            → {"enabled", "backend"}

The transcript is NOT sent to Alice here — the browser feeds it into the
normal ``POST /api/chat`` path, so a voice message is byte-for-byte a
typed one.

Engines run in-process on the CPU (``ALICE_CONSOLE_VOICE``):
  * ``local`` (default) — Parakeet TDT 0.6B (onnx-asr int8; fp32 if int8 fails its start-up self-test) for STT (``ALICE_CONSOLE_STT=whisper`` → faster-whisper),
    kokoro-onnx for TTS. CPU only: the hosts' GPUs are the live LLM
    resource. Models load lazily on first use; Kokoro's two model files
    download once into ``ALICE_CONSOLE_VOICE_DIR``.
  * ``fake`` — deterministic stand-ins for tests / local browser passes.
  * ``off`` — endpoints answer 503; the mic button hides itself.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import re
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Any, Callable, Protocol

from fastapi import APIRouter, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse

from . import clips as _clips
from . import clusters as _clusters
from . import diarize as _diarize
from . import kept_audio as _kept
from . import parts as _parts
from . import vad as _vad
from . import speaker as _speaker
from . import speakable as _speakable
from . import by_context as _by_context
from . import say_as as _say_as
from . import word_times as _word_times

log = logging.getLogger("alice-console.voice")

VOICE_BACKEND = os.environ.get("ALICE_CONSOLE_VOICE", "local").strip().lower() or "local"
VOICE_DIR = Path(
    os.environ.get("ALICE_CONSOLE_VOICE_DIR", str(Path.home() / ".cache/alice-console/voice"))
).expanduser()
# STT engine: ``parakeet`` (default) or ``whisper``. See scripts/stt_eval.py
# for the numbers behind the default.
STT_ENGINE = os.environ.get("ALICE_CONSOLE_STT", "parakeet").strip().lower() or "parakeet"
# Transcription language: ``en`` (default) runs an English-only model, so
# a short or clipped English clip can't come back in French ("status
# update" → "C'était la sautée." on v3). Any other ISO 639-1 code (``es``
# for a Spanish lesson) runs a multilingual model, loaded only once picked.
# Runtime switch: ``stt_lang`` in voice.json (scripts/stt-lang.sh), read
# on every clip, so no restart; else ALICE_CONSOLE_STT_LANG, else ``en``.
PARAKEET_MODEL = "nemo-parakeet-tdt-0.6b-v2"         # English only
PARAKEET_MODEL_MULTI = "nemo-parakeet-tdt-0.6b-v3"   # 25 European languages, auto-detected
WHISPER_MODEL = "small.en"
WHISPER_MODEL_MULTI = "small"                        # told the language explicitly
STT_LANG = os.environ.get("ALICE_CONSOLE_STT_LANG", "en").strip().lower() or "en"
INTERRUPT = "word"      # interrupt() where voice.json says nothing
QUIET_MIN = 480         # quiet_min() where it says nothing
QUIET_MAX = 7 * 24 * 60
WAIT_MS = 800           # call_wait_ms(), the same
LANG_RE = re.compile(r"^[a-z]{2}$")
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
    t = _speakable.for_ears(t)
    t = _BULLET.sub("", t)
    t = _MD_MARKS.sub(lambda m: m.group(1) or " ", t)
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\s*\n\s*", "\n", t).strip()
    if len(t) > limit:
        cut = t[:limit]
        end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "), cut.rfind("\n"))
        t = (cut[: end + 1] if end > limit // 2 else cut).rstrip()
    return t if re.search(r"\w", t) else ""       # "…" makes no sound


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
    (a lone "." on noise, or multilingual Parakeet v3 answering a clipped
    "hello" in Cyrillic)."""
    text = " ".join((text or "").split())
    return text if _LATIN.search(text) else ""


def _cpu(threads: int = 0):
    """How a model uses the CPU. By default a session's threads go on spinning
    between two steps, waiting for work. In a conversation the recogniser runs while
    speech is being made, and each then waits for cores the other one only burns:
    without it, a word while she speaks takes 0.16 s instead of 0.45, and her
    sentences half the time (2026-12-28)."""
    import onnxruntime as rt

    so = rt.SessionOptions()
    so.intra_op_num_threads = threads          # 0: as many as there are cores
    so.inter_op_num_threads = 1
    so.add_session_config_entry("session.intra_op.allow_spinning", "0")
    return so


class FasterWhisperSTT:
    def __init__(self, model: str = WHISPER_MODEL, language: str = "en") -> None:
        self._name = model
        self.language = language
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
            x, language=self.language, beam_size=5, vad_filter=False,
            condition_on_previous_text=False, without_timestamps=True,
        )
        kept = [s.text.strip() for s in segments
                if not (s.no_speech_prob > 0.6 and s.avg_logprob < -1.0)]
        return clean_transcript(" ".join(kept))

    def words_of(self, x) -> tuple[str, list[tuple[str, float, float]]]:
        """A 16 kHz float32 array (no padding) → text + (word, start, end)
        on the array's own timeline. Streaming partials (stream_stt.py)."""
        y = prepare_clip(x)
        if y is None:
            return "", []
        segments, _info = self._load().transcribe(
            y, language=getattr(self, "language", "en"), beam_size=1, vad_filter=False,
            condition_on_previous_text=False, word_timestamps=True,
        )
        out: list[tuple[str, float, float]] = []
        for seg in segments:
            if seg.no_speech_prob > 0.6 and seg.avg_logprob < -1.0:
                continue
            for w in seg.words or []:
                out.append((w.word.strip(), round(w.start - PAD_S, 3), round(w.end - PAD_S, 3)))
        text = clean_transcript(" ".join(w for w, _, _ in out))
        return (text, out) if text else ("", [])


SELFTEST_CLIP = Path(__file__).resolve().parents[1] / "assets" / "stt-selftest.wav"
SELFTEST_TEXT = "Hello Alice, this is a voice test."  # Kokoro af_sarah reading it


def selftest_ok(text: str) -> bool:
    """Did the recogniser hear the self-test clip? Most of its words, any case."""
    words = lambda s: set(re.findall(r"[a-z]+", s.lower()))  # noqa: E731
    want = words(SELFTEST_TEXT)
    return len(want & words(text)) * 2 >= len(want)


class ParakeetSTT:
    """NVIDIA Parakeet TDT 0.6B (onnx-asr, CPU): int8, fp32 when int8 fails.

    The int8 encoder (DynamicQuantizeLinear + MatMulInteger, full-range s8
    weights) only computes correctly on CPUs with VNNI. On AVX2-only CPUs
    (Bazzite's i9-9900K) ORT's u8s8 kernel saturates its int16 intermediate
    sums, so the encoder output is noise and every decode step is blank:
    empty transcripts on clean speech, in every ORT version and at every
    graph-optimisation level. So after loading, the model transcribes a
    bundled clip; if it misses, fp32 is loaded instead (~2.4 GB, its own
    cache dir, downloaded once).
    """

    def __init__(self, model: str = PARAKEET_MODEL) -> None:
        self._name = model
        self._model = None
        self.quantization: str | None = None  # what's loaded: "int8" / "fp32"
        self._ts = None
        self._lock = threading.Lock()

    def _open(self, quantization: str | None):
        import onnx_asr

        # Separate dir: onnx-asr won't fetch missing files into an existing one.
        d = VOICE_DIR / "parakeet" / (self._name + ("" if quantization else "-fp32"))
        return onnx_asr.load_model(self._name, str(d), quantization=quantization,
                                   sess_options=_cpu(CPU_THREADS), providers=["CPUExecutionProvider"])

    def _selftest(self, model) -> str:
        x = prepare_clip(load_clip(SELFTEST_CLIP))
        return clean_transcript(model.recognize(x, sample_rate=STT_RATE))

    def _load(self):
        with self._lock:
            if self._model is None:
                model, q = self._open("int8"), "int8"
                heard = self._selftest(model)
                if not selftest_ok(heard):
                    log.error("voice: STT SELF-TEST FAILED on Parakeet int8 (heard %r, want %r)"
                              " — int8 kernels broken on this CPU (no VNNI?); loading fp32",
                              heard, SELFTEST_TEXT)
                    del model
                    model, q = self._open(None), "fp32"
                    heard = self._selftest(model)
                    if not selftest_ok(heard):
                        log.error("voice: STT SELF-TEST FAILED on Parakeet fp32 too (heard %r)"
                                  " — transcripts from this host will be wrong", heard)
                log.info("voice: Parakeet %s loaded; self-test heard %r", q, heard)
                self._model, self.quantization = model, q
        return self._model

    def transcribe(self, path: Path) -> str:
        x = prepare_clip(load_clip(path))
        if x is None:
            return ""
        return clean_transcript(self._load().recognize(x, sample_rate=STT_RATE))

    def transcribe_words(self, path: Path) -> tuple[str, list[tuple[str, float, float]]]:
        """Text + (word, start s, end s) on the clip's own timeline (the
        PAD_S of leading silence taken off). Same model run as ``transcribe``
        (onnx-asr ``with_timestamps()`` costs no extra time)."""
        return self.words_of(load_clip(path))

    def words_of(self, x) -> tuple[str, list[tuple[str, float, float]]]:
        """``transcribe_words`` on a 16 kHz float32 array (streaming partials)."""
        x = prepare_clip(x)
        if x is None:
            return "", []
        m = self._load()
        if self._ts is None:
            self._ts = m.with_timestamps()
        r = self._ts.recognize(x, sample_rate=STT_RATE)
        text = clean_transcript(r.text)
        if not text:
            return "", []
        return text, group_words(r.tokens, r.timestamps, getattr(r, "end_timestamps", None), PAD_S)


_PUNCT_TOKEN = re.compile(r"^\s*[^\w\s]+\s*$")
TOKEN_MAX_S = 0.5   # no single token lasts longer (bounds the "until the next token" end)
LAST_TOKEN_S = 0.25  # the last timed token: no next start to end at (TDT frames are 80 ms; a syllable ~0.2-0.3 s)


def group_words(tokens, starts, ends=None, offset: float = 0.0) -> list[tuple[str, float, float]]:
    """SentencePiece tokens (a word starts with " ") → (word, start, end).

    Without ``ends`` (onnx-asr < 0.13) a token ends where the next word token
    starts, but never more than TOKEN_MAX_S after its own start: the word
    before a pause must not end after it. Punctuation tokens join the text
    but carry no time: Parakeet emits a sentence's final "." at the very end
    of the audio, which made the last word "end" wherever the buffer ended
    (every streamed partial pushed it later, so the turn never ended).
    """
    toks = list(tokens or [])
    starts = [float(x) for x in (starts or [])]
    m = min(len(toks), len(starts))
    timed = [i for i in range(m) if not _PUNCT_TOKEN.match(toks[i])]
    if ends:
        end_of = {i: min(float(ends[i]), starts[i] + TOKEN_MAX_S) for i in timed if i < len(ends)}
    else:
        end_of = {}
        for k, i in enumerate(timed):
            nxt = starts[timed[k + 1]] if k + 1 < len(timed) else starts[i] + LAST_TOKEN_S
            end_of[i] = max(starts[i], min(nxt, starts[i] + TOKEN_MAX_S))
    out: list[list[Any]] = []
    for i in range(m):
        tok = toks[i]
        if i not in end_of:                    # punctuation: text only
            if out:
                out[-1][0] += tok.strip()
            continue
        if tok.startswith(" ") or not out:
            out.append([tok.strip(), starts[i], end_of[i]])
        else:
            out[-1][0] += tok
            out[-1][2] = end_of[i]
    return [(w, round(max(0.0, s - offset), 3), round(max(0.0, e - offset), 3)) for w, s, e in out if w]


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


# ─── voice catalog + the live voice setting ─────────────────────────────

# Kokoro v1.0 shortlist by its own quality grades (hexgrad/Kokoro-82M
# VOICES.md). ``live``: usable as the console's speaking voice (CPU).
VOICES: list[dict[str, Any]] = [
    {"id": "af_heart", "label": "Heart", "grade": "A", "accent": "American", "gender": "female"},
    {"id": "af_bella", "label": "Bella", "grade": "A-", "accent": "American", "gender": "female"},
    {"id": "af_nicole", "label": "Nicole", "grade": "B-", "accent": "American", "gender": "female"},
    {"id": "bf_emma", "label": "Emma", "grade": "B-", "accent": "British", "gender": "female"},
    {"id": "am_michael", "label": "Michael", "grade": "C+", "accent": "American", "gender": "male"},
    {"id": "bm_george", "label": "George", "grade": "C", "accent": "British", "gender": "male"},
    {"id": "af_sarah", "label": "Sarah", "grade": "C+", "accent": "American", "gender": "female"},
]
for _v in VOICES:
    _v.update(engine="kokoro", live=True)
# GPU engines: recorded samples only (the hosts' GPUs are the live LLM
# resource, so these can't be the console's voice). Shipped as AAC/m4a
# (plays on iOS) under assets/, served only through the session-gated
# preview route.
PREVIEW_ASSETS = Path(__file__).resolve().parents[1] / "assets" / "voice-previews"
VOICES += [
    {"id": "chatterbox", "label": "Chatterbox", "engine": "chatterbox", "file": "chatterbox.m4a"},
    {"id": "chatterbox-turbo", "label": "Chatterbox Turbo", "engine": "chatterbox",
     "file": "chatterbox-turbo.m4a"},
    {"id": "qwen3-serena", "label": "Serena", "engine": "qwen3-tts 0.6B", "gender": "female",
     "file": "qwen3-tts-0.6b-serena.m4a"},
    {"id": "qwen3-aiden", "label": "Aiden", "engine": "qwen3-tts 0.6B", "gender": "male",
     "file": "qwen3-tts-0.6b-aiden.m4a"},
]
for _v in VOICES:
    _v.setdefault("live", False)
VOICES_BY_ID = {v["id"]: v for v in VOICES}
# The same sentence the GPU samples read, so previews compare like for like.
PREVIEW_TEXT = (
    "Hi Jason, the red team run finished, and nothing serious turned up. "
    "Your dentist appointment is tomorrow at ten, so I moved the gym session "
    "to the evening. Kitchen lights are off. Want me to set the thermostat "
    "to 68 for the night?"
)
if _parts.home():                    # an owner's app: nobody's name, and only voices it can speak with
    PREVIEW_TEXT = "Hello, this is how I sound. " + PREVIEW_TEXT.split(". ", 1)[1]
    VOICES = [v for v in VOICES if v["live"]]
    VOICES_BY_ID = {v["id"]: v for v in VOICES}
# Next to auth.json / passkeys.json (per-host state, outside the tree).
SETTINGS_FILE = Path(
    os.environ.get("ALICE_CONSOLE_AUTH", str(Path.home() / ".config/alice-console/auth.json"))
).expanduser().with_name("voice.json")
_settings_lock = threading.Lock()
_current_voice: str | None = None


def current_voice() -> str:
    """The live TTS voice: ``voice.json`` → ``tts_voice``, else af_sarah."""
    global _current_voice
    if _current_voice is None:
        v = TTS_VOICE
        try:
            saved = json.loads(SETTINGS_FILE.read_text()).get("tts_voice")
            if saved in VOICES_BY_ID and VOICES_BY_ID[saved]["live"]:
                v = saved
        except (OSError, ValueError, AttributeError):
            pass
        _current_voice = v
    return _current_voice


def _save(key: str, value: Any) -> None:
    """One entry of voice.json (mode 600, atomic replace)."""
    with _settings_lock:
        data: dict[str, Any] = {}
        try:
            data = json.loads(SETTINGS_FILE.read_text())
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            pass
        data[key] = value
        SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = SETTINGS_FILE.with_suffix(".json.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=2)
        os.chmod(tmp, 0o600)
        tmp.replace(SETTINGS_FILE)


def set_voice(vid: str) -> None:
    """Persist the live voice and switch to it."""
    global _current_voice
    if vid not in VOICES_BY_ID or not VOICES_BY_ID[vid]["live"]:
        raise ValueError(vid)
    _save("tts_voice", vid)
    _current_voice = vid


def preview_path(vid: str) -> Path:
    """Cache file for a Kokoro voice's rendered preview. Keyed by the
    sentence too, so changing PREVIEW_TEXT re-renders."""
    tag = hashlib.sha256(PREVIEW_TEXT.encode()).hexdigest()[:10]
    prefix = "" if VOICE_BACKEND == "local" else VOICE_BACKEND + "-"
    return VOICE_DIR / "previews" / f"{prefix}{vid}-{tag}.wav"


_preview_lock = threading.Lock()


def render_preview(tts: "TTS", vid: str) -> Path:
    """Render (once) and cache a Kokoro voice's preview; returns the file."""
    path = preview_path(vid)
    with _preview_lock:
        if not path.exists():
            wav = tts.synth(PREVIEW_TEXT, voice=vid)  # type: ignore[call-arg]
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".part")
            tmp.write_bytes(wav)
            tmp.replace(path)
    return path


class KokoroTTS:
    def __init__(self, voice: str | None = None, threads: int = 0) -> None:
        self._voice = voice  # None = follow the live setting (current_voice())
        self._threads = threads
        self._k = None
        self._own: _say_as.Session | None = None
        self._lock = threading.Lock()
        self._run = threading.Lock()  # one synth at a time (warm-up previews vs /speak)

    def _load(self):
        with self._lock:
            if self._k is None:
                import onnxruntime as rt
                from kokoro_onnx import Kokoro  # before any download: no deps, no fetch

                d = VOICE_DIR / "kokoro"
                for name, url in KOKORO_URLS.items():
                    if not (d / name).exists():
                        log.info("voice: downloading %s", name)
                        _fetch(url, d / name)

                path = str(d / "kokoro-v1.0.onnx")
                model = _say_as.with_lengths(Path(path).read_bytes())
                session = rt.InferenceSession(model or path, _cpu(self._threads), providers=["CPUExecutionProvider"])
                if model:
                    session._model_path = path                # kokoro_onnx looks whether it exists
                    session._model_bytes = None               # else 325 MB are kept for nothing
                    session = self._own = _say_as.Session(session)
                else:
                    log.warning("voice: an unknown Kokoro file: a hum is said as it comes")
                self._k = Kokoro.from_session(session, str(d / "voices-v1.0.bin"))
                if self._own:
                    self._own.vocab = self._k.tokenizer.vocab
        return self._k

    def synth(self, text: str, voice: str | None = None) -> bytes:
        k = self._load()
        words = _say_as.words(SETTINGS_FILE.with_name("say-as.json"))
        how = {"voice": voice or self._voice or current_voice(), "speed": 1.0, "lang": "en-us"}
        text_, own = words.respelt(text)
        if not own and not _by_context.any_in(text_):
            with self._run:
                samples, rate = k.create(text_, **how)
            return wav_bytes(samples, rate)
        phonemes, sounds = words.phonemes(text, lambda t: k.tokenizer.phonemize(t, "en-us"))
        with self._run:
            if self._own is None:
                phonemes = phonemes.replace(_say_as.MARK, "")
            else:
                self._own.sounds, self._own.cut = sounds, _say_as.only_hums(phonemes, sounds)
                if self._own.cut:
                    phonemes = phonemes.rstrip(" " + _say_as.MARKS) + _say_as.AFTER
            samples, rate = k.create(phonemes, is_phonemes=True, **how)
        return wav_bytes(samples, rate)

    def timed(self, text: str, voice: str | None = None) -> "tuple[bytes, _word_times.Said | None]":
        """The same, and when each word of it is said. ``None``: this model doesn't tell."""
        self._load()
        if self._own is None:
            return self.synth(text, voice), None
        self._own.here.runs = runs = []
        try:
            wav = self.synth(text, voice)
        finally:
            self._own.here.runs = None
        try:
            return wav, _word_times.from_voice(text, runs, (len(wav) - 44) // 2)
        except Exception as e:  # noqa: BLE001 — she speaks all the same
            log.warning("voice: when the words are said isn't known: %s", type(e).__name__)
            return wav, None


class FakeSTT:
    """Returns ``ALICE_CONSOLE_VOICE_FAKE_TEXT`` (default fixed phrase)."""

    def __init__(self, language: str = "en") -> None:
        self._name = f"fake-{language}"
        self.language = language

    def transcribe(self, path: Path) -> str:
        if path.stat().st_size == 0:
            return ""
        return os.environ.get("ALICE_CONSOLE_VOICE_FAKE_TEXT", "hello alice this is a voice test")

    def transcribe_words(self, path: Path) -> tuple[str, list[tuple[str, float, float]]]:
        """The fake phrase, its words spread evenly over the clip."""
        text = self.transcribe(path)
        if not text:
            return "", []
        try:
            with wave.open(str(path), "rb") as w:
                dur = w.getnframes() / w.getframerate()
        except (wave.Error, EOFError):
            return text, []
        ws = text.split()
        step = dur / len(ws)
        return text, [(w, round(i * step, 3), round((i + 1) * step, 3)) for i, w in enumerate(ws)]


    def words_of(self, x) -> tuple[str, list[tuple[str, float, float]]]:
        """Streaming fake: one word of the fake phrase (cycled) per 300 ms of
        audio louder than -40 dBFS, so words appear only where there is
        sound and stop when it does. Deterministic, no model."""
        import numpy as np

        x = np.asarray(x, dtype="float32")
        f = STT_RATE * 30 // 1000
        n = len(x) // f
        if n == 0:
            return "", []
        rms = np.sqrt((x[: n * f].reshape(n, f) ** 2).mean(axis=1))
        on = list(rms > 0.01)
        phrase = os.environ.get("ALICE_CONSOLE_VOICE_FAKE_TEXT", "hello alice this is a voice test").split()
        out: list[tuple[str, float, float]] = []
        run = 0
        for i, v in enumerate(on):
            run = run + 1 if v else 0
            if run == 10:            # 300 ms of sound → a word
                out.append((phrase[len(out) % len(phrase)], round((i - 9) * 0.03, 3), round((i + 1) * 0.03, 3)))
                run = 0
        return " ".join(w for w, _, _ in out), out


class FakeTTS:
    """A short beep, length scaled to the text (max 1.5 s). 440 Hz for
    the live voice; a per-voice pitch when one is named (previews)."""

    def synth(self, text: str, voice: str | None = None) -> bytes:
        import math

        rate = 16000
        hz = 440 if voice is None else 300 + 40 * (sum(map(ord, voice)) % 10)
        n = int(rate * min(1.5, 0.2 + 0.01 * len(text)))
        return wav_bytes([0.2 * math.sin(2 * math.pi * hz * i / rate) for i in range(n)], rate)


_ENGINES: dict[str, Any] = {}
_LAST_ACTIVITY = [time.monotonic()]   # a chat / voice POST or streamed audio (deploy.sh's quiet window)


def mark_activity() -> None:
    _LAST_ACTIVITY[0] = time.monotonic()


def idle_s() -> float:
    """Seconds since the last chat / voice activity (since start if none)."""
    return round(time.monotonic() - _LAST_ACTIVITY[0], 1)


_lang_cache: tuple[float, str] | None = None   # (voice.json mtime, its stt_lang)


def stt_lang() -> str:
    """The transcription language now: voice.json ``stt_lang`` (re-read when
    the file changes), else ALICE_CONSOLE_STT_LANG, else ``en``."""
    global _lang_cache
    lang = STT_LANG
    try:
        mtime = SETTINGS_FILE.stat().st_mtime
        if _lang_cache is None or _lang_cache[0] != mtime:
            saved = json.loads(SETTINGS_FILE.read_text()).get("stt_lang")
            _lang_cache = (mtime, str(saved or "").strip().lower())
        lang = _lang_cache[1] or lang
    except (OSError, ValueError, AttributeError):
        pass
    return lang if LANG_RE.match(lang) else "en"


def interrupt() -> str:
    """What stops Alice when somebody speaks over her, on a call and in
    conversation mode: voice.json ``interrupt``, read when a conversation begins.
    turn-machine.js (TM_INTERRUPTS) says what there is."""
    try:
        return str(json.loads(SETTINGS_FILE.read_text()).get("interrupt") or INTERRUPT)
    except (OSError, ValueError, AttributeError):
        return INTERRUPT


def quiet_min() -> int:
    """After so many minutes of quiet conversation mode in the browser ends; 0: never.
    voice.json ``conversation_quiet_min``, read when a conversation begins."""
    try:
        return min(QUIET_MAX, max(0, int(json.loads(SETTINGS_FILE.read_text())["conversation_quiet_min"])))
    except (OSError, ValueError, TypeError, KeyError):
        return QUIET_MIN


def call_wait_ms() -> int:
    """How long after the caller's last word their turn is over, on a call: voice.json
    ``call_wait_ms``, read when a call begins."""
    try:
        return min(3000, max(200, int(json.loads(SETTINGS_FILE.read_text())["call_wait_ms"])))
    except (OSError, ValueError, TypeError, KeyError):
        return WAIT_MS


def _stt_key(lang: str) -> str:
    """Engines that can be shared: every non-English language runs the
    same multilingual Parakeet (it auto-detects); Whisper is told which."""
    if lang == "en":
        return "en"
    return "multi" if VOICE_BACKEND == "local" and STT_ENGINE != "whisper" else lang


def _new_stt(lang: str) -> STT:
    if VOICE_BACKEND == "fake":
        return FakeSTT(lang)
    if STT_ENGINE == "whisper":
        return FasterWhisperSTT(WHISPER_MODEL if lang == "en" else WHISPER_MODEL_MULTI, lang)
    return ParakeetSTT(PARAKEET_MODEL if lang == "en" else PARAKEET_MODEL_MULTI)


def stt_for(lang: str) -> STT:
    """The recogniser for ``lang``, built on first use (constructors are
    lazy: the model loads on the first clip, so the other language's model
    costs nothing until it's picked)."""
    k = _stt_key(lang)
    key = "stt" if k == "en" else "stt:" + k   # "stt": the default engine (tests seed it)
    if key not in _ENGINES:
        _ENGINES[key] = _new_stt(lang)
    return _ENGINES[key]


def engines() -> tuple[STT, TTS] | None:
    """(STT for the current language, TTS)."""
    if VOICE_BACKEND == "off":
        return None
    if "tts" not in _ENGINES:
        _ENGINES["tts"] = FakeTTS() if VOICE_BACKEND == "fake" else KokoroTTS()
    return stt_for(stt_lang()), _ENGINES["tts"]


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
            # Pre-render the Voice picker's previews (cached on disk, so
            # only the first boot pays ~2-4 s CPU per voice).
            for v in VOICES:
                if v["live"] and not preview_path(v["id"]).exists():
                    render_preview(e[1], v["id"])
            log.info("voice: previews ready")
            v = _vad.vad()
            if isinstance(v, _vad.SileroVAD):
                v._load()
                log.info("voice: vad model loaded")
            emb = _speaker.embedder()
            if isinstance(emb, _speaker.SherpaEmbedder):
                emb._load()
                log.info("voice: speaker model loaded")
            d = _diarize.diarizer()
            if isinstance(d, _diarize.SherpaDiarizer):
                d.load()
                log.info("voice: diarization model loaded")
        except Exception as ex:  # missing deps / offline: endpoints report it per call
            log.warning("voice: warm-up failed: %s", ex)

    threading.Thread(target=_warm, name="voice-warmup", daemon=True).start()


def _clips_on() -> bool:
    """Keep every clip (backend/clips.py) on real hosts; fakes don't, unless
    a test points ALICE_CONSOLE_VOICE_CLIPS_DIR somewhere."""
    return VOICE_BACKEND == "local" or bool(os.environ.get("ALICE_CONSOLE_VOICE_CLIPS_DIR"))


# One job of each kind at a time: CPU inference, a burst of taps shouldn't
# fan out into N parallel model runs.
_STT_SEM = asyncio.Semaphore(1)
_TTS_SEM = asyncio.Semaphore(1)
CALL_NAME_WAIT_S = 0.1   # on a call: how much longer than the words the speaker's name may take


# ─── routes ──────────────────────────────────────────────────────────────

router = APIRouter(prefix="/api/voice")


def _require() -> tuple[STT, TTS]:
    e = engines()
    if e is None:
        raise HTTPException(status_code=503, detail="voice disabled on this host")
    return e


@router.get("/status")
async def voice_status() -> JSONResponse:
    if VOICE_BACKEND == "off":
        return JSONResponse({"enabled": False, "backend": VOICE_BACKEND})
    lang = stt_lang()
    return JSONResponse({"enabled": True, "backend": VOICE_BACKEND, "stt_lang": lang,
                         "stt_model": getattr(stt_for(lang), "_name", None)})


@router.get("/voices")
async def voice_list() -> JSONResponse:
    """The Voice picker's catalog (Config → Voice)."""
    out = []
    for v in VOICES:
        item = {k: v[k] for k in ("id", "label", "engine", "live", "grade", "accent", "gender")
                if k in v}
        item["preview_url"] = f"/api/voice/preview/{v['id']}"
        if not v["live"]:
            item["note"] = "needs GPU — preview only"
        out.append(item)
    return JSONResponse({"current": current_voice(), "voices": out, "quiet_min": quiet_min(),
                         "sample": PREVIEW_TEXT, "path": str(SETTINGS_FILE)})


@router.post("/voice")
async def voice_select(request: Request) -> JSONResponse:
    """Set the live TTS voice (persists in voice.json next to auth.json)."""
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="json body required")
    vid = str((body or {}).get("voice") or "")
    v = VOICES_BY_ID.get(vid)
    if v is None:
        raise HTTPException(status_code=404, detail="unknown voice")
    if not v["live"]:
        raise HTTPException(status_code=400, detail="preview only (needs GPU)")
    try:
        await asyncio.to_thread(set_voice, vid)
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"could not save ({type(e).__name__})")
    log.info("voice: live TTS voice → %s", vid)
    return JSONResponse({"ok": True, "current": vid})


@router.post("/quiet")
async def quiet_select(request: Request) -> JSONResponse:
    """When conversation mode ends by itself: ``{"minutes": n}``, 0 for never."""
    try:
        n = (await request.json())["minutes"]
    except (ValueError, TypeError, KeyError):
        n = None
    if type(n) is not int or not 0 <= n <= QUIET_MAX:
        raise HTTPException(status_code=400, detail=f"minutes: 0 (never) to {QUIET_MAX}")
    try:
        await asyncio.to_thread(_save, "conversation_quiet_min", n)
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"could not save ({type(e).__name__})")
    return JSONResponse({"ok": True, "quiet_min": n})


@router.get("/preview/{vid}")
async def voice_preview(vid: str) -> Response:
    """The fixed sample sentence in one voice. Kokoro: rendered once,
    cached on disk. GPU engines: the shipped recording. FileResponse, so
    Range → 206 (iOS Safari's <audio> needs it)."""
    v = VOICES_BY_ID.get(vid)
    if v is None:
        raise HTTPException(status_code=404, detail="unknown voice")
    if v["live"]:
        path = preview_path(vid)
        if not path.exists():
            _, tts = _require()
            try:
                async with _TTS_SEM:
                    path = await asyncio.to_thread(render_preview, tts, vid)
            except Exception as e:
                log.warning("voice: preview %s failed: %s", vid, e)
                raise HTTPException(status_code=500, detail=f"preview failed ({type(e).__name__})")
        media = "audio/wav"
    else:
        path = PREVIEW_ASSETS / v["file"]
        if not path.is_file():
            raise HTTPException(status_code=404, detail="sample missing")
        media = "audio/mp4"
    return FileResponse(path, media_type=media,
                        headers={"Cache-Control": "private, no-cache",
                                 "X-Content-Type-Options": "nosniff"})


#: Clip modes of <alice-chat> whose audio and text may be kept (voice-clips/).
#: Any other mode is private. Table mode is, too, but for what it learns of voices.
KEPT_MODES = (None, "ptt", "conv", "transcript")


@router.post("/transcribe")
async def voice_transcribe(request: Request, audio: UploadFile, meta: str | None = Form(None)) -> JSONResponse:
    _require()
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
    return JSONResponse(await transcribe_file(path, suffix, n, meta, of=_clips.whose(request),
                                              client=_kept.client_of(request)))


async def transcribe_file(path: Path, suffix: str, n: int, meta: str | None,
                          judge: Callable[[Any, float], dict[str, Any] | None] | None = None, *,
                          of: str | None = None, client: str = "") -> dict[str, Any]:
    """The whole /transcribe pipeline on a clip already on disk (deleted
    after): Silero gate + trim, STT, speaker ID / diarization, names, clip
    log, voice token. Also conversation mode's final pass on a streamed
    utterance (stream_stt.py), so both paths send exactly the same thing.

    ``judge``: a call says whose voice it is (calls/voices.py): the trimmed sound and
    its seconds of speech → what ``_identify_and_diarize`` returns.

    ``of``: who is signed in, so in whose folder the clip goes ("" = the primary
    owner's; None = nobody knows, then it isn't kept). ``client``: with what (kept_audio.py)."""
    stt, _ = _require()
    stt_path = path
    x = vinfo = None
    x_raw = kept = None    # the untrimmed clip + what trim kept: laughter lives in the cut-outs
    mode = _clips.client_meta(meta).get("mode")
    # Fireside talks and phone calls: nothing is kept, nothing is learned. The
    # same for a mode this version doesn't know (a page from another version).
    private = mode not in KEPT_MODES or of is None
    learns = not private or mode == "table" and of is not None
    on_call = mode == "call"
    try:
        # Silero first (~20-30 ms): a squeal / laugh / TV clip never reaches
        # STT (Parakeet turns those into "Yeah, yeah."), and a squeal inside
        # a sentence is trimmed out before it does.
        x = await asyncio.to_thread(_speaker.decode, path)
        vinfo = await asyncio.to_thread(_vad.analyze, x)
        # A clip that resumed an unfinished-sounding utterance: if the part
        # after the join holds no speech (a squeal in his pause), it isn't a
        # continuation; the browser sends the first part on its own.
        cm = _clips.client_meta(meta)
        if not vinfo["noise"] and cm.get("merge_at_ms"):
            after = _vad.speech_after(vinfo["segments"], cm["merge_at_ms"] / 1000)
            vinfo["speech_after_merge_s"] = after
            if after < _vad.MIN_SPEECH_S:
                vinfo["noise"] = True
                vinfo["continuation_noise"] = True
        if not vinfo["noise"]:
            x_raw = x
            kept = _vad.kept_spans(len(x), vinfo["segments"]) if vinfo["segments"] else None
            x = await asyncio.to_thread(_vad.trim, x, vinfo["segments"])
            stt_path = path.with_name(path.stem + "-speech.wav")
            stt_path.write_bytes(wav_bytes(x, STT_RATE))
    except Exception as e:  # undecodable here / model unavailable: STT decides alone
        log.warning("voice: vad skipped: %s", e)
        x = vinfo = None

    words: list[tuple[str, float, float]] = []

    async def _stt() -> tuple[str, float]:
        async with _STT_SEM:
            t0 = time.perf_counter()
            if hasattr(stt, "transcribe_words"):   # Parakeet: word timestamps for diarization
                text, ws = await asyncio.to_thread(stt.transcribe_words, stt_path)
                words.extend(ws)
            else:
                text = await asyncio.to_thread(stt.transcribe, stt_path)
            return text, round((time.perf_counter() - t0) * 1000, 1)

    async def _who() -> dict[str, Any] | None:
        # Speaker ID on the same (trimmed) clip, alongside STT. A failure here
        # never costs the transcript: the message just goes out unidentified.
        if on_call and (judge is None or vinfo is None):
            return None
        try:
            if on_call:
                return await asyncio.to_thread(judge, x, vinfo["speech_s"])
            async with _speaker._SEM:
                return await asyncio.to_thread(_identify_and_diarize, x, path,
                                               vinfo["speech_s"] if vinfo is not None else None)
        except Exception as e:
            log.warning("voice: speaker id failed: %s", e)
            return {"speaker": "unknown", "error": type(e).__name__, "id_on": bool(_speaker.enrolled())}

    try:
        if vinfo is not None and vinfo["noise"]:
            text, ms, who = "", 0.0, None
        elif on_call:          # somebody is waiting on the line: the name may be missing, not late
            naming = asyncio.ensure_future(_who())
            text, ms = await _stt()
            t0 = time.perf_counter()
            await asyncio.wait({naming}, timeout=CALL_NAME_WAIT_S)
            who = naming.result() if naming.done() else {"speaker": "short", "id_on": bool(_speaker.enrolled())}
            if who is not None and who.get("error"):
                who["speaker"] = "short"       # nobody can tell, which isn't "nobody she knows"
            log.info("voice: call: the name %s, %d ms after the words",
                     "came" if naming.done() else "is missing", (time.perf_counter() - t0) * 1000)
        else:
            (text, ms), who = await asyncio.gather(_stt(), _who())
        # Private: no clip (audio or text) is kept. The app's conversations: only for good, or not at all.
        me = _kept.signed_in(of) if of is not None else ""
        for_good = of is not None and _kept.may(me, mode)
        wav = path.read_bytes() if _clips_on() and (for_good or not private) else b""
    except HTTPException:
        raise
    except Exception as e:  # decode failure, model load failure
        log.warning("voice: transcribe failed: %s", e)
        raise HTTPException(status_code=500, detail=f"transcription failed ({type(e).__name__})")
    finally:
        path.unlink(missing_ok=True)
        if stt_path != path:
            stt_path.unlink(missing_ok=True)
    raw_text = text
    if who is not None and who.get("diar"):
        try:
            text = _split_turns(who, words, text)
        except Exception as e:  # a split failure never costs the message
            log.warning("voice: per-word speakers failed: %s", e)
        # Pulling apart what was said at once can take seconds: not on a call.
        if not on_call and x is not None and any(t["speaker"] == _diarize.OVERLAPPING for t in who.get("turns") or []):
            text = await _separate_overlaps(who, x, stt, text)
    try:   # "June" → "Junie": household names Parakeet mishears
        from . import names as _names
        text = _names.correct(text)
    except Exception as e:  # never costs the transcript
        log.warning("voice: name correction skipped (%s)", type(e).__name__)
    clip_id, good = None, False
    if wav:
        rec: dict[str, Any] = {"text": raw_text, "stt_ms": ms, "suffix": suffix,
                               "stt_model": getattr(stt, "_name", None), **_clips.client_meta(meta),
                               "client": client}
        if who is not None and who.get("diar"):
            rec["diar"] = {k: who["diar"][k] for k in ("segments", "overlaps", "ms") if k in who["diar"]}
            if who.get("sep"):
                rec["diar"]["sep"] = who["sep"]
            if who.get("turns"):
                rec["lines"] = text
        if vinfo is not None:
            rec["vad"] = vinfo
        if who is not None:
            rec["speaker"] = {k: who[k] for k in ("speaker", "score", "speech_s") if k in who}
            if who.get("emb") is not None:
                rec["emb"] = [round(float(v), 5) for v in who["emb"]]
        good = for_good and raw_text and _kept.may(me, mode, who)
        if good:
            rec |= {"person": me, "conversation": _kept.they_spoke(me, client, True)}
        if good or not private:
            clip_id = await asyncio.to_thread(_clips.save, wav, rec, of or "", for_good=bool(good))
    if raw_text and of is not None and not on_call and not good:
        _kept.they_spoke(me, client, False)
    if who is not None and _clips_on() and learns:        # only where clips are kept, and at the table
        try:
            # "Who is this?" plays a sample of a voice to the primary owner: only his own clips.
            await asyncio.to_thread(_learn, who, None if of else clip_id, _clips.client_meta(meta).get("mode"))
        except Exception as e:  # learning never costs the message
            log.warning("voice: clustering failed: %s", e)
    # ``ms``: model time only (no upload / queueing) — the browser's
    # conversation mode reports it in its latency breakdown.
    out: dict[str, Any] = {"text": text, "bytes": n, "ms": ms}
    # Fireside mode: how each turn was said (prosody + optional GPU speech
    # emotion), one entry per line of ``text``. Never costs the transcript.
    if x is not None and text and mode == "fireside":
        try:
            out["affect"], marks = await _fireside_affect(x, who, text, raw=x_raw, kept=kept, words=words)
            text = out["text"] = _laugh_marks(text, marks, diarized=bool((who or {}).get("turns")))
        except Exception as e:
            log.warning("voice: affect failed: %s", e)
    if vinfo is not None:
        out["speech_s"] = vinfo["speech_s"]
        if vinfo["noise"]:
            out["noise"] = True   # not speech: the browser drops it quietly
            if vinfo.get("continuation_noise"):
                out["continuation_noise"] = True
    if clip_id:
        out["clip_id"] = clip_id
    if who is not None and who.get("id_on"):
        # The verdict itself stays server-side behind a single-use token;
        # /api/chat resolves it. The copy here is for the UI only.
        out["speaker"] = {k: who[k] for k in ("speaker", "display", "score", "speech_s", "ms",
                                              "cluster", "ask", "ignored", "turns", "all_known",
                                              "diar_ms", "sep") if k in who}
        who["clip_id"] = clip_id
        who["text"] = text
        out["voice_token"] = _speaker.issue_token(who)
    return out


AFFECT_SER_BUDGET_S = 2.0
LAUGH_MARK_P = 0.25    # laugh score that earns "(laughs)" in the transcript (softer ones: cue line only)


async def _fireside_affect(x, who: dict[str, Any] | None, text: str, *, raw=None,
                          kept: list[list[int]] | None = None,
                          words: list[tuple[str, float, float]] | None = None
                          ) -> tuple[list[dict[str, Any]], list[tuple[int, int]]]:
    """Per line of ``text`` (the diarized turns, or the one-speaker clip):
    prosody from backend/affect.py, plus arousal / valence / dominance and
    laughter from alice-voice-gpu when configured and back within
    AFFECT_SER_BUDGET_S (both run at once). Laughter is looked for in the
    untrimmed clip ``raw`` (Silero cuts most of a laugh out), mapped onto
    the trimmed timeline through ``kept``. → (affect per line, "(laughs)"
    marks as (line index, words before it))."""
    from . import affect as _affect
    from . import gpu_voice as _gpu

    dur = len(x) / STT_RATE
    turns = (who or {}).get("turns") or []
    lines = [ln for ln in text.split("\n") if ln.strip()]
    if turns and len(turns) == len(lines) and all("start" in t and "end" in t for t in turns):
        spans = [(float(t["start"]), float(t["end"]), len(str(t.get("text") or "").split())) for t in turns]
    else:
        spans = [(0.0, dur, len(text.split()))]
    feats = await asyncio.to_thread(_affect.prosody, x, spans)
    laughs: list[dict[str, Any]] = []
    if _gpu.configured():
        async def _ser():
            return await asyncio.to_thread(_gpu.emotion, wav_bytes(x, STT_RATE), [(a, b) for a, b, _ in spans],
                                           timeout=AFFECT_SER_BUDGET_S + 1)

        async def _laugh():
            src = raw if raw is not None else x
            return await asyncio.to_thread(_gpu.laughter, wav_bytes(src, STT_RATE),
                                           timeout=AFFECT_SER_BUDGET_S + 1)

        res = await asyncio.gather(*(asyncio.wait_for(c(), AFFECT_SER_BUDGET_S) for c in (_ser, _laugh)),
                                   return_exceptions=True)
        for name, r in zip(("speech emotion", "laughter"), res):
            if isinstance(r, BaseException):   # off / busy / slow / any client error: prosody only
                log.info("voice: %s skipped (%s: %r)", name, type(r).__name__, r)
        if not isinstance(res[0], BaseException):
            for f, sc in zip(feats, res[0]):
                if sc:
                    f.update(sc)
        if not isinstance(res[1], BaseException):
            laughs = [{**lg, "ts": _vad.to_trimmed(lg["s"], kept), "te": _vad.to_trimmed(lg["e"], kept)}
                      for lg in res[1]]
    marks: list[tuple[int, int]] = []
    for lg in laughs:
        i = _nearest_span(lg["ts"], lg["te"], spans)
        _affect.add_laugh(feats[i], lg)
        if lg["p"] >= LAUGH_MARK_P:
            k = _words_before(lg["ts"], spans[i], words, dur)
            if len(spans) > 1:
                marks.append((i, k))
            else:   # one span, maybe several lines: find the line holding word k
                li = 0
                while li < len(lines) - 1 and k > len(lines[li].split()):
                    k -= len(lines[li].split())
                    li += 1
                marks.append((li, k))
    if len(spans) == 1 and len(lines) > 1:   # undiarized multi-line text: same reading each
        feats = feats * len(lines)
    return feats, marks


def _nearest_span(a: float, b: float, spans: list[tuple[float, float, int]]) -> int:
    """The line a laugh at [a, b] (trimmed seconds) belongs to: most overlap,
    else the closest."""
    def score(sp):
        s, e, _ = sp
        ov = min(b, e) - max(a, s)
        return (ov, -min(abs(a - e), abs(b - s))) if ov > 0 else (0.0, -min(abs(a - e), abs(b - s)))
    return max(range(len(spans)), key=lambda i: score(spans[i]))


def _words_before(t: float, span: tuple[float, float, int], words, dur: float) -> int:
    """How many of the line's words come before time ``t``: from the STT
    word timings when there are any, else by the line's length share."""
    s, e, n = span
    if words:
        return sum(1 for _, ws, _ in words if s - 0.05 <= ws < min(t, e))
    return round(n * min(1.0, max(0.0, (t - s) / max(e - s, 1e-3))))


def _laugh_marks(text: str, marks: list[tuple[int, int]], diarized: bool = False) -> str:
    """Put "(laughs)" into ``text`` after the given word of the given line
    (a "Name:" prefix on a diarized line isn't a word). One per spot."""
    if not marks:
        return text
    lines = [ln for ln in text.split("\n") if ln.strip()]
    for li in sorted({li for li, _ in marks}):
        if li >= len(lines):
            continue
        ln = lines[li]
        prefix = ""
        m = re.match(r"^([^:\n]{1,60}:)\s", ln)
        if m and diarized:
            prefix, ln = m.group(1) + " ", ln[m.end():]
        toks = ln.split()
        for k in sorted({min(max(0, k), len(toks)) for l2, k in marks if l2 == li}, reverse=True):
            if (k > 0 and toks[k - 1] == "(laughs)") or (k < len(toks) and toks[k] == "(laughs)"):
                continue
            toks.insert(k, "(laughs)")
        lines[li] = prefix + " ".join(toks)
    return "\n".join(lines)


def _identify_and_diarize(x, path: Path, speech_s: float | None = None) -> dict[str, Any] | None:
    """Speaker ID on the clip, then (long or ambiguous clips, ID on) who
    spoke when: backend/diarize.py. Runs alongside STT. ``speech_s``:
    Silero's speech length for the clip (gain-invariant; see speaker.identify)."""
    x = x if x is not None else _speaker.decode(path)
    who = _speaker.identify(x, speech_s=speech_s)
    if who is not None and _diarize.wanted(who, len(x) / _speaker.RATE):
        try:
            info = _diarize.speakers(x, _speaker.enrolled())
            if info is not None:
                who["diar"] = info
                who["diar_ms"] = info["ms"]
        except Exception as e:  # diarization never costs the verdict
            log.warning("voice: diarization failed: %s", e)
    return who


def _split_turns(who: dict[str, Any], words: list[tuple[str, float, float]], text: str) -> str:
    """More than one person in the clip → per-speaker lines (the message
    text) and speaker ``multiple``; else the text as it was."""
    turns = _diarize.assign(words, who["diar"]) if words else None
    if not turns:
        return text
    people = _speaker.enrolled()
    seen: list[str] = []
    for t in turns:
        if t["speaker"] != _diarize.OVERLAPPING and t["display"] not in seen:
            seen.append(t["display"])
    who.update(speaker="multiple", turns=turns, display=" + ".join(seen),
               all_known=_diarize.all_known(who["diar"], people))
    who.pop("score", None)
    return _diarize.render(turns)


async def _separate_overlaps(who: dict[str, Any], x, stt: STT, text: str) -> str:
    """Overlapped words → GPU separation → one line per voice, within
    diarize.SEPARATE_BUDGET_S. Off / busy / unreachable / slow → unchanged
    ("overlapping" lines)."""
    from . import gpu_voice as _gpu

    if not (_diarize.SEPARATE_OVERLAPS and _gpu.configured()):
        return text

    def _stt16(y) -> str:
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
            p = Path(tmp.name)
        try:
            p.write_bytes(wav_bytes(y, STT_RATE))
            return stt.transcribe(p)
        finally:
            p.unlink(missing_ok=True)

    t0 = time.perf_counter()
    try:
        # Its own thread, not awaited past the budget: a slow GPU box costs
        # this clip its separation, never the turn.
        fut = asyncio.ensure_future(asyncio.to_thread(
            _diarize.separate_overlaps, who["turns"], x, _speaker.enrolled(), _gpu.separate, _stt16))
        fut.add_done_callback(lambda f: f.cancelled() or f.exception())   # late failures: no warning
        turns, n = await asyncio.wait_for(asyncio.shield(fut), timeout=_diarize.SEPARATE_BUDGET_S)
    except asyncio.TimeoutError:
        who["sep"] = {"ok": False, "why": "budget", "ms": round((time.perf_counter() - t0) * 1000, 1)}
        log.info("voice: separation over %.1f s budget; keeping overlapping tags", _diarize.SEPARATE_BUDGET_S)
        return text
    except Exception as e:  # GpuVoiceUnavailable (busy, unreachable, 401…), bad stems
        who["sep"] = {"ok": False, "why": type(e).__name__, "ms": round((time.perf_counter() - t0) * 1000, 1)}
        log.info("voice: separation skipped: %s", e)
        return text
    who["sep"] = {"ok": n > 0, "n": n, "ms": round((time.perf_counter() - t0) * 1000, 1)}
    if not n:
        return text
    who["turns"] = turns
    people = _speaker.enrolled()
    who["all_known"] = bool(who.get("all_known")) and all(
        t["speaker"] in people or t["speaker"] == _diarize.OVERLAPPING for t in turns)
    seen: list[str] = []
    for t in turns:
        d = t["display"].removesuffix(" (overlapping)").removesuffix("?")
        if t["speaker"] != _diarize.OVERLAPPING and d not in seen:
            seen.append(d)
    who["display"] = " + ".join(seen)
    return _diarize.render(turns)


def _learn(who: dict[str, Any], clip_id: str | None, mode: str | None = None) -> None:
    """After identification: refine a confidently-recognised person's
    voiceprint, or put an unrecognized voice in its cluster (and say whether
    to ask who it is). Mutates ``who`` with the cluster verdict."""
    emb = who.get("emb")
    sp = float(who.get("speech_s") or 0)
    name = who.get("speaker")
    if emb is None or name in ("short", "multiple"):   # a mixed clip teaches no one voiceprint
        return
    if name != "unknown":
        _speaker.refine(name, emb, float(who.get("score") or 0), sp)
        return
    cl = _clusters.observe(emb, clip_id, sp)
    if not cl:
        return
    who["cluster"] = cl["cid"]
    if cl["ignored"]:
        who["ignored"] = True      # marked "not a person" (TV, radio…)
    elif cl["label"]:
        who["speaker"] = "unconfirmed:" + cl["label"]["name"]
        who["display"] = cl["label"]["display"]
    elif who.get("id_on") and mode == "conv" and _clusters.should_ask(cl["cid"]):
        # Only conversation mode asks out loud; a push-to-talk clip mustn't
        # use up the cluster's ask.
        who["ask"] = True


@router.post("/speakable")
async def voice_speakable(request: Request) -> StreamingResponse:
    """A whole reply (or one block of a streamed one, with ``context`` = the
    sentence spoken just before it) → the sentences to speak, as NDJSON lines
    ``{"text": "...", "to": 42}`` streamed as they're ready (``to``: said up to there in ``text``), then
    ``{"done": true, "source": fast|cache|model|fallback, "first_ms", "ms"}``.
    The browser feeds each line to ``/speak``. See backend/speakable.py."""
    _require()
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="json body required")
    text = str((body or {}).get("text") or "")
    mid = str((body or {}).get("id") or "")[:80]
    context = str((body or {}).get("context") or "")
    backend = _speakable.active_backend(VOICE_BACKEND)

    async def lines():
        t0 = time.perf_counter()
        res = _speakable.Result()
        n = 0
        to = 0                                 # up to where in ``text`` that is
        async for s in _speakable.stream(text, res, backend=backend, context=context):
            n += 1
            to = _word_times.reach(text, to, s)
            yield json.dumps({"text": s, "to": to}) + "\n"
        ms = round((time.perf_counter() - t0) * 1000, 1)
        log.info("voice: speakable id=%s source=%s first_ms=%s ms=%s sentences=%d%s",
                 mid or "-", res.source, res.first_ms, ms, n, f" error={res.error}" if res.error else "")
        yield json.dumps({"done": True, "source": res.source, "first_ms": res.first_ms,
                          "ms": ms, "sentences": n}) + "\n"

    return StreamingResponse(lines(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@router.post("/speak")
async def voice_speak(request: Request) -> Response:
    """``{"text": "...", "shown": "..."}`` → the sound. ``X-Voice-Words``: when each word of ``shown`` (the same
    as it stands on the screen; without it ``text``) is said, in ms. docs/components/words_as_spoken.md"""
    _, tts = _require()
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="json body required")
    raw = str((body or {}).get("text") or "")
    shown = str((body or {}).get("shown") or "") or raw
    # Live-draft chunks arrive here unrewritten: a cheap deterministic pass
    # (no model, no latency); already-speakable text passes through as is.
    if _speakable.needs_rewrite(raw):
        raw = _speakable.cleanup(raw)
    text = speech_text(raw)
    if not text:
        raise HTTPException(status_code=400, detail="nothing to say")
    try:
        async with _TTS_SEM:
            t0 = time.perf_counter()
            wav, said = await asyncio.to_thread(_word_times.make, tts, text)
            ms = round((time.perf_counter() - t0) * 1000, 1)
    except Exception as e:
        log.warning("voice: synth failed: %s", e)
        raise HTTPException(status_code=500, detail=f"speech failed ({type(e).__name__})")
    clip_id = _keep_hers(request, body, text, wav)
    return Response(content=wav, media_type="audio/wav",
                    headers={"Cache-Control": "no-store", "X-Voice-Ms": str(ms), "X-Voice-Words-By": said.by,
                             "X-Voice-Words": ",".join(map(str, _word_times.onto(shown[:MAX_SPEAK_CHARS], said))),
                             **({"X-Voice-Clip": clip_id} if clip_id else {})})


_keeping: set[asyncio.Task] = set()


def _keep_hers(request: Request, body: dict[str, Any], text: str, wav: bytes) -> str:
    """A sentence of hers, beside what they said (kept_audio.py). Whoever plays it says under the id this
    returns how much of it was heard (clips.py, ``outcome``). Nobody waits for it. "": it isn't kept."""
    try:
        of = getattr(request.state, "recordings_of", None)
        if of is None or not _clips_on():
            return ""
        me, client = _kept.signed_in(of), _kept.client_of(request)
        # The app only ever speaks in a conversation, and doesn't say so.
        mode = str(body.get("mode") or ("conversation" if client == "app" else ""))
        if not (talk := _kept.she_speaks(me, client, mode)):
            return ""
        clip_id = _clips.new_id()
        job = asyncio.create_task(asyncio.to_thread(_kept.save, wav, ".wav", {
            "by": "alice", "text": text, "mode": mode, "person": me, "client": client, "conversation": talk,
            "ts": time.time()}, clip_id))
    except Exception as e:  # noqa: BLE001 — she speaks all the same
        log.warning("voice: what she says couldn't be kept: %s", type(e).__name__)
        return ""
    _keeping.add(job)
    job.add_done_callback(_keeping.discard)
    return clip_id
