"""alice-voice-gpu: speech separation on a shared GPU, for the console.

    GET  /health                    → {"ok", "gpu", "free_mb", "loaded", ...}
    POST /separate  multipart audio → {"sr", "stems": [b64 wav, b64 wav], "ms", ...}
    POST /emotion   multipart audio + segments (JSON [[s, e], ...]) →
                    {"scores": [{"a", "v", "d"} | null, ...], "ms", ...}
    POST /laughter  multipart audio →
                    {"spans": [{"s", "e", "p", "kind": {giggle, snicker, belly, chuckle}}],
                     "max_p", "ms", ...}   (AST AudioSet tagger, 1 s windows)

Runs on the grandparents' 3070 box (10.200.0.2), listening only on the
WireGuard address; every route needs ``Authorization: Bearer <token>``
(token file mode 600). The model (SpeechBrain SepFormer wsj02mix) lives
in a child process (worker.py) that starts on first use and is killed
after ``ALICE_VOICE_IDLE_S`` idle, so the card is free for test ComfyUI
the rest of the time. Before loading, free VRAM is checked; short → 503
``busy``. One job at a time.

Env: ALICE_VOICE_GPU (default 0, nvidia-smi / PCI order), ALICE_VOICE_TOKEN_FILE,
ALICE_VOICE_IDLE_S (300), ALICE_VOICE_PYTHON (worker interpreter).
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse

GPU = os.environ.get("ALICE_VOICE_GPU", "0")
TOKEN_FILE = Path(os.environ.get("ALICE_VOICE_TOKEN_FILE",
                                 "~/.config/alice-voice/token")).expanduser()
IDLE_S = float(os.environ.get("ALICE_VOICE_IDLE_S", "300"))
PYTHON = os.environ.get("ALICE_VOICE_PYTHON", sys.executable)
WORKER = Path(__file__).with_name("worker.py")
LOAD_TIMEOUT_S = 180.0
JOB_TIMEOUT_S = 60.0
QUEUE_WAIT_S = 10.0          # a second caller waits this long for the GPU, then "busy"
MAX_AUDIO_BYTES = 10 * 1024 * 1024
MAX_AUDIO_S = 15.0           # SepFormer memory grows with length; clips are seconds
# Headroom to start the model: weights ~0.11 GB + CUDA context + activations
# for a 15 s clip at 8 kHz (a 10 s clip peaks ~1.4 GB). See README.
NEED_MB = int(os.environ.get("ALICE_VOICE_SEP_NEED_MB", "2000"))
# SER: wav2vec2-large in fp16 (~0.65 GB) + activations for a 30 s clip.
SER_NEED_MB = int(os.environ.get("ALICE_VOICE_SER_NEED_MB", "2500"))
MAX_SER_AUDIO_S = 30.0
# Laughter: AST (~87 M params, fp16 ~0.2 GB) + a batch of ≤64 one-second windows.
EVENTS_NEED_MB = int(os.environ.get("ALICE_VOICE_EVENTS_NEED_MB", "1500"))


def read_token(path: Path | None = None) -> str:
    path = path or TOKEN_FILE
    st = path.stat()
    if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise SystemExit(f"{path} must be mode 600")
    tok = path.read_text().strip()
    if len(tok) < 32:
        raise SystemExit(f"{path}: token too short")
    return tok


def gpu_free_mb(gpu: str = GPU) -> int | None:
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits", "-i", gpu],
            capture_output=True, text=True, timeout=5, check=True).stdout
        return int(out.strip().splitlines()[0])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def proc_vram_mb(pid: int) -> int | None:
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid,used_memory", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for row in out.splitlines():
        p, _, mb = row.partition(",")
        if p.strip() == str(pid):
            return int(mb.strip())
    return None


class Busy(Exception):
    pass


class Worker:
    """One model process: started lazily, killed after IDLE_S."""

    def __init__(self, engine: str, need_mb: int) -> None:
        self.engine = engine
        self.need_mb = need_mb
        self.proc: asyncio.subprocess.Process | None = None
        self.info: dict[str, Any] = {}
        self.last_used = 0.0
        self.lock = asyncio.Lock()

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def _start(self) -> None:
        free = await asyncio.to_thread(gpu_free_mb)
        if free is None or free < self.need_mb:
            raise Busy(f"gpu {GPU} has {free} MB free, need {self.need_mb}")
        env = dict(os.environ, CUDA_DEVICE_ORDER="PCI_BUS_ID", CUDA_VISIBLE_DEVICES=GPU,
                   PYTHONUNBUFFERED="1")
        self.proc = await asyncio.create_subprocess_exec(
            PYTHON, str(WORKER), self.engine, env=env, limit=64 * 1024 * 1024,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=None)
        try:
            msg = await asyncio.wait_for(self._read(), LOAD_TIMEOUT_S)
        except (asyncio.TimeoutError, RuntimeError):
            await self.stop()
            raise
        if not msg.get("ready"):
            await self.stop()
            raise RuntimeError(f"worker failed to load: {msg}")
        self.info = {"load_s": msg.get("load_s"), "sr": msg.get("sr"), "pid": self.proc.pid}

    async def _read(self) -> dict[str, Any]:
        assert self.proc and self.proc.stdout
        line = await self.proc.stdout.readline()
        if not line:
            raise RuntimeError(f"{self.engine} worker exited")
        return json.loads(line)

    async def call(self, req: dict[str, Any]) -> dict[str, Any]:
        try:
            await asyncio.wait_for(self.lock.acquire(), QUEUE_WAIT_S)
        except asyncio.TimeoutError:
            raise Busy("another job is running")
        try:
            cold = not self.alive
            if cold:
                await self._start()
            assert self.proc and self.proc.stdin
            self.proc.stdin.write((json.dumps(req) + "\n").encode())
            await self.proc.stdin.drain()
            try:
                msg = await asyncio.wait_for(self._read(), JOB_TIMEOUT_S)
            except (asyncio.TimeoutError, RuntimeError):
                await self.stop()
                raise
            self.last_used = time.monotonic()
            msg["cold"] = cold
            return msg
        finally:
            self.lock.release()

    async def stop(self) -> None:
        p, self.proc = self.proc, None
        self.info = {}
        if p is not None and p.returncode is None:
            p.kill()
            await p.wait()

    async def reap_if_idle(self) -> None:
        if self.alive and not self.lock.locked() and time.monotonic() - self.last_used > IDLE_S:
            await self.stop()


SEP = Worker("sepformer", NEED_MB)
SER = Worker("ser", SER_NEED_MB)
EVENTS = Worker("events", EVENTS_NEED_MB)


def workers() -> dict[str, Worker]:
    return {"separate": SEP, "emotion": SER, "laughter": EVENTS}
_TOKEN: str | None = None


def require_token(request: Request) -> None:
    global _TOKEN
    if _TOKEN is None:
        _TOKEN = read_token()
    got = request.headers.get("authorization", "")
    if not hmac.compare_digest(got.encode(), f"Bearer {_TOKEN}".encode()):
        raise HTTPException(status_code=401, detail="unauthorized")


@contextlib.asynccontextmanager
async def lifespan(_app: FastAPI):
    global _TOKEN
    _TOKEN = read_token()  # fail fast on a missing / loose token file

    async def reaper() -> None:
        while True:
            await asyncio.sleep(30)
            for w in workers().values():
                await w.reap_if_idle()

    task = asyncio.create_task(reaper())
    try:
        yield
    finally:
        task.cancel()
        for w in workers().values():
            await w.stop()


app = FastAPI(title="alice-voice-gpu", docs_url=None, redoc_url=None, openapi_url=None,
              lifespan=lifespan)


@app.get("/health", dependencies=[Depends(require_token)])
async def health() -> JSONResponse:
    loaded: dict[str, Any] = {}
    for name, w in workers().items():
        if not w.alive:
            continue
        pid = w.info.get("pid")
        loaded[name] = {
            "engine": w.engine, "pid": pid,
            "vram_mb": await asyncio.to_thread(proc_vram_mb, pid) if pid else None,
            "idle_s": round(time.monotonic() - w.last_used, 1) if w.last_used else None,
            "load_s": w.info.get("load_s"),
        }
    return JSONResponse({"ok": True, "gpu": int(GPU), "free_mb": await asyncio.to_thread(gpu_free_mb),
                         "need_mb": {k: w.need_mb for k, w in workers().items()}, "idle_unload_s": IDLE_S,
                         "loaded": loaded,
                         "jobs_running": sum(int(w.lock.locked()) for w in workers().values()),
                         "endpoints": list(workers())})


async def _upload(audio: UploadFile, max_s: float) -> tuple[Path, float]:
    """Spool an upload to a temp file (caller unlinks); → (path, seconds)."""
    suffix = Path(audio.filename or "clip.wav").suffix[:8] or ".wav"
    fd, name = tempfile.mkstemp(suffix=suffix, prefix="alice-voice-")
    path = Path(name)
    try:
        n = 0
        with os.fdopen(fd, "wb") as fh:
            while chunk := await audio.read(1 << 20):
                n += len(chunk)
                if n > MAX_AUDIO_BYTES:
                    raise HTTPException(status_code=413, detail="clip too large")
                fh.write(chunk)
        dur = await asyncio.to_thread(_duration_s, path)
        if dur is None:
            raise HTTPException(status_code=400, detail="undecodable audio (wav/flac/ogg)")
        if dur > max_s:
            raise HTTPException(status_code=413, detail=f"clip over {max_s:.0f} s")
        return path, dur
    except BaseException:
        path.unlink(missing_ok=True)
        raise


@app.post("/emotion", dependencies=[Depends(require_token)])
async def emotion(audio: UploadFile, segments: str | None = Form(None)) -> JSONResponse:
    """Arousal / valence / dominance per segment (seconds; whole clip when
    none). Segments under 0.4 s score null."""
    t0 = time.perf_counter()
    try:
        segs = json.loads(segments) if segments else []
        segs = [[float(a), float(b)] for a, b in segs][:16]
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="segments: JSON [[start, end], ...]")
    path, dur = await _upload(audio, MAX_SER_AUDIO_S)
    try:
        try:
            msg = await SER.call({"op": "emotion", "path": str(path), "segments": segs})
        except Busy as e:
            raise HTTPException(status_code=503, detail=f"busy: {e}")
        except (asyncio.TimeoutError, RuntimeError) as e:
            raise HTTPException(status_code=502, detail=f"worker failed ({type(e).__name__})")
        if "error" in msg:
            if msg.get("oom"):
                raise HTTPException(status_code=503, detail="busy: gpu out of memory")
            raise HTTPException(status_code=500, detail=msg["error"])
        return JSONResponse({"scores": msg["scores"], "duration_s": round(dur, 3),
                             "gen_ms": round(msg["gen_s"] * 1000, 1), "cold": msg["cold"],
                             "model": "audeering/wav2vec2-large-robust-12-ft-emotion-msp-dim",
                             "ms": round((time.perf_counter() - t0) * 1000, 1)})
    finally:
        path.unlink(missing_ok=True)


@app.post("/laughter", dependencies=[Depends(require_token)])
async def laughter(audio: UploadFile) -> JSONResponse:
    """Where in the clip someone laughs: spans (seconds) with a score and
    AudioSet's laugh-subtype scores as hints. No speech content is read."""
    t0 = time.perf_counter()
    path, dur = await _upload(audio, MAX_SER_AUDIO_S)
    try:
        try:
            msg = await EVENTS.call({"op": "laughter", "path": str(path)})
        except Busy as e:
            raise HTTPException(status_code=503, detail=f"busy: {e}")
        except (asyncio.TimeoutError, RuntimeError) as e:
            raise HTTPException(status_code=502, detail=f"worker failed ({type(e).__name__})")
        if "error" in msg:
            if msg.get("oom"):
                raise HTTPException(status_code=503, detail="busy: gpu out of memory")
            raise HTTPException(status_code=500, detail=msg["error"])
        lg = msg["laughter"]
        return JSONResponse({"spans": lg["spans"], "max_p": lg["max_p"], "speech_p": lg.get("speech_p"),
                             "duration_s": round(dur, 3), "gen_ms": round(msg["gen_s"] * 1000, 1),
                             "cold": msg["cold"], "model": "MIT/ast-finetuned-audioset-10-10-0.4593",
                             "ms": round((time.perf_counter() - t0) * 1000, 1)})
    finally:
        path.unlink(missing_ok=True)


@app.post("/separate", dependencies=[Depends(require_token)])
async def separate(audio: UploadFile) -> JSONResponse:
    t0 = time.perf_counter()
    suffix = Path(audio.filename or "clip.wav").suffix[:8] or ".wav"
    fd, name = tempfile.mkstemp(suffix=suffix, prefix="alice-sep-")
    path = Path(name)
    try:
        n = 0
        with os.fdopen(fd, "wb") as fh:
            while chunk := await audio.read(1 << 20):
                n += len(chunk)
                if n > MAX_AUDIO_BYTES:
                    raise HTTPException(status_code=413, detail="clip too large")
                fh.write(chunk)
        dur = await asyncio.to_thread(_duration_s, path)
        if dur is None:
            raise HTTPException(status_code=400, detail="undecodable audio (wav/flac/ogg)")
        if dur > MAX_AUDIO_S:
            raise HTTPException(status_code=413, detail=f"clip over {MAX_AUDIO_S:.0f} s")
        try:
            msg = await SEP.call({"op": "separate", "path": str(path)})
        except Busy as e:
            raise HTTPException(status_code=503, detail=f"busy: {e}")
        except (asyncio.TimeoutError, RuntimeError) as e:
            raise HTTPException(status_code=502, detail=f"worker failed ({type(e).__name__})")
        if "error" in msg:
            if msg.get("oom"):
                raise HTTPException(status_code=503, detail="busy: gpu out of memory")
            raise HTTPException(status_code=500, detail=msg["error"])
        return JSONResponse({"sr": msg["sr"], "stems": msg["stems"], "duration_s": round(dur, 3),
                             "gen_ms": round(msg["gen_s"] * 1000, 1), "cold": msg["cold"],
                             "ms": round((time.perf_counter() - t0) * 1000, 1)})
    finally:
        path.unlink(missing_ok=True)


def _duration_s(path: Path) -> float | None:
    """Clip length without decoding it; None if it isn't audio we can read."""
    import wave

    try:
        with wave.open(str(path)) as w:
            return w.getnframes() / w.getframerate()
    except (wave.Error, EOFError, ZeroDivisionError):
        pass
    try:
        import soundfile as sf  # flac / ogg

        info = sf.info(str(path))
        return info.frames / info.samplerate
    except Exception:
        return None
