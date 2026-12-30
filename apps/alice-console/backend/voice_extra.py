"""Voice as something the owner switches on in the app (docs/designs/app-in-install.md, 8).

An install doesn't carry speech: it is large, and not every computer is fast enough. The page
Settings → Talking says how big the download is, tests the processor, and on "Switch on" a process
of its own fetches the packages (``requirements-voice.txt``) and the models into
``ALICE_CONSOLE_VOICE_DIR``, tries them, and notes how fast they really are. Then the app starts
anew: ``prepare()``, called by ``serve.py`` before anything of the console is loaded, puts the
packages on the path and turns the voice part on. What was fetched stays when voice is switched off.

Which recogniser: Parakeet's small form only computes correctly on processors with VNNI (see
``voice.ParakeetSTT``); without it the large form would mean another 2.4 GB, so those get Whisper.

Only in an owner's app (``parts.home()``). The author's hosts install speech with the rest.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import signal
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Any

from fastapi import Depends, HTTPException
from fastapi.responses import FileResponse, Response

log = logging.getLogger("alice-console.voice-extra")

APP = Path(__file__).resolve().parents[1]
REQUIREMENTS = APP / "requirements-voice.txt"
MB = 1_000_000
#: On disk when all is there, measured 2026-12-30 (x86-64, Python 3.13).
PACKAGES_MB = 480
MODELS_MB = {"parakeet": 1000, "whisper": 850}
#: To download, the same day: packages are compressed, models hardly.
DOWNLOAD_MB = {"parakeet": 1130, "whisper": 980}


def folder() -> Path:
    return Path(os.environ.get("ALICE_CONSOLE_VOICE_DIR") or Path.home() / "voice").expanduser()


def _site() -> Path:
    return folder() / "packages"


def _file() -> Path:
    return folder() / "extra.json"


def _fits() -> str:
    """What the fetched packages belong to: this Python and this list."""
    return f"{sys.version_info[0]}.{sys.version_info[1]}-" + hashlib.sha256(REQUIREMENTS.read_bytes()).hexdigest()[:12]


def settings() -> dict[str, Any]:
    try:
        doc = json.loads(_file().read_text())
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def save(**values: Any) -> None:
    doc = {**settings(), **values}
    folder().mkdir(parents=True, exist_ok=True)
    tmp = _file().with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, indent=1))
    os.replace(tmp, _file())


def _run_dir() -> Path:
    d = folder() / "run"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _environment(engine: str) -> dict[str, str]:
    return {"PYTHONPATH": os.pathsep.join(filter(None, [str(_site()), os.environ.get("PYTHONPATH", "")])),
            "ALICE_CONSOLE_VOICE_DIR": str(folder()), "ALICE_CONSOLE_STT": engine,
            # The speech library runs from a copy in the temporary folder, and nothing may run in the
            # container's /tmp.
            "TMPDIR": str(_run_dir()),
            "HF_HOME": str(folder() / "hub"), "HF_HUB_DISABLE_TELEMETRY": "1"}


def prepare() -> bool:
    """Before the console is loaded. True when voice is on and ready."""
    if not os.environ.get("ALICE_CONSOLE_PARTS", "").strip():
        return False
    doc = settings()
    if not doc.get("on") or doc.get("fits") != _fits() or not _site().is_dir():
        return False
    shutil.rmtree(folder() / "run", ignore_errors=True)       # what the last start left
    os.environ.update(_environment(str(doc.get("engine") or "whisper")))
    os.environ["ALICE_CONSOLE_VOICE"] = "local"
    os.environ["ALICE_CONSOLE_PARTS"] += ",voice"
    sys.path.append(str(_site()))             # after our own packages: those were chosen for the app
    return True


# ─── this computer ───────────────────────────────────────────────────


def _cpu_flags() -> set[str]:
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith(("flags", "Features")):
                return set(line.split(":", 1)[1].split())
    except OSError:
        pass
    return set()


def machine() -> dict[str, Any]:
    flags = _cpu_flags()
    free = shutil.disk_usage(folder() if folder().is_dir() else folder().parent).free
    try:
        cores = len(os.sched_getaffinity(0))
    except AttributeError:
        cores = os.cpu_count() or 1
    engine = "parakeet" if flags & {"avx_vnni", "avx512_vnni"} else "whisper"
    return {"cores": cores, "engine": engine, "free_mb": free // MB,
            # Tried down to an Ivy Bridge of 2012 (AVX, no AVX2). On ARM there is nothing to miss.
            "too_old": "sse2" in flags and "avx" not in flags}


#: Runs apart, so that a busy test never holds up the app: how many billion multiplications a second.
_TEST = """
import time, numpy as np
a = np.random.rand(1024, 1024).astype(np.float32); a @ a
n, t = 0, time.perf_counter()
while time.perf_counter() - t < 3: a @ a; n += 1
print(2 * 1024**3 * n / (time.perf_counter() - t) / 1e9)
"""


def verdict(speed: float, engine: str) -> str:
    """From the test (billions a second) to what an owner can expect. Measured on 2026-12-30 in a
    virtual computer, for a sentence of 3.75 s, seconds to understand + to speak: Parakeet on four
    new cores 0.4 + 1.7; Whisper with an old processor's instructions 2.8 + 1.6 (four cores, 361),
    4.0 + 1.8 (four, 240) and 3.7 + 2.4 (two, 175)."""
    if engine == "parakeet":
        return "good" if speed >= 180 else "ok" if speed >= 80 else "slow"
    return "ok" if speed >= 120 else "slow"


# ─── fetching, in a process of its own ───────────────────────────────


def _said(step: str, **more: Any) -> None:
    print(json.dumps({"step": step, **more}), flush=True)


def fetch(engine: str) -> int:
    """``python -m backend.voice_extra fetch ENGINE``: packages, models, one try."""
    import subprocess  # noqa: PLC0415

    home, site = folder(), _site()
    home.mkdir(parents=True, exist_ok=True)
    if settings().get("fits") != _fits() or not site.is_dir():
        _said("packages")
        new, tmp = home / "packages.new", home / "tmp"
        for d in (new, tmp):
            shutil.rmtree(d, ignore_errors=True)
        tmp.mkdir()
        r = subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
                            "--no-cache-dir", "--only-binary=:all:", "--target", str(new), "-r", str(REQUIREMENTS)],
                           env={**os.environ, "TMPDIR": str(tmp)}, stdout=sys.stderr)
        shutil.rmtree(tmp, ignore_errors=True)
        if r.returncode:
            _said("failed", why="The speech programs could not be downloaded.")
            return 1
        shutil.rmtree(site, ignore_errors=True)
        new.rename(site)
        save(fits=_fits())
    _said("models")
    env = {**os.environ, **_environment(engine), "ALICE_CONSOLE_VOICE": "local"}
    r = subprocess.run([sys.executable, "-m", "backend.voice_extra", "try"], env=env, stdout=subprocess.PIPE, text=True)
    try:
        measured = json.loads((r.stdout or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        measured = None
    if r.returncode or not isinstance(measured, dict):
        _said("failed", why="The voices could not be downloaded, or don't run on this computer.")
        return 1
    save(engine=engine, measured=measured)
    _said("done")
    return 0


def try_out() -> int:
    """Load what the console will load, say a sentence and listen to it."""
    import tempfile  # noqa: PLC0415

    from . import voice  # noqa: PLC0415

    stt, tts = voice.engines() or (None, None)
    tts.synth("One moment.")                                       # loads, and downloads the first time
    t = time.perf_counter()
    wav = tts.synth("Good morning. The bread is on the list, and it will rain this afternoon.")
    say = time.perf_counter() - t
    with tempfile.NamedTemporaryFile(suffix=".wav") as fh:
        fh.write(wav)
        fh.flush()
        stt.transcribe(Path(fh.name))
        t = time.perf_counter()
        heard = stt.transcribe(Path(fh.name))
        hear = time.perf_counter() - t
    seconds = (len(wav) - 44) / 2 / 24000
    if "bread" not in heard.lower():
        print("heard something else", file=sys.stderr)
        return 1
    print(json.dumps({"seconds": round(seconds, 2), "say": round(say, 2), "hear": round(hear, 2)}))
    return 0


def _size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                st = os.lstat(os.path.join(root, f))
                total += st.st_size
            except OSError:
                pass
    return total


class Extra:
    """The switch, for as long as the app runs."""

    def __init__(self) -> None:
        self.task: asyncio.Task | None = None
        self.step, self.why = "", ""
        self.speed: float | None = None
        self.active = os.environ.get("ALICE_CONSOLE_VOICE", "").strip().lower() == "local"
        self._testing = asyncio.Lock()

    def busy(self) -> bool:
        return self.task is not None and not self.task.done()

    async def view(self) -> dict[str, Any]:
        doc, m = settings(), machine()
        engine = str(doc.get("engine") or m["engine"])
        state = "working" if self.busy() else "failed" if self.why else "on" if self.active else "off"
        out: dict[str, Any] = {
            "state": state, "machine": m, "measured": doc.get("measured"),
            "download_mb": DOWNLOAD_MB[engine], "disk_mb": PACKAGES_MB + MODELS_MB[engine],
            "have": doc.get("fits") == _fits() and bool(doc.get("measured")),
        }
        if self.speed is not None:
            out["verdict"] = "slow" if m["too_old"] else verdict(self.speed, engine)
        if state == "working":
            size = await asyncio.to_thread(_size, folder())
            out.update(step=self.step, percent=min(99, round(100 * size / (out["disk_mb"] * MB))))
        if self.why:
            out["why"] = self.why
        return out

    async def test(self) -> None:
        async with self._testing:
            if self.speed is not None:
                return
            p = await asyncio.create_subprocess_exec(sys.executable, "-c", _TEST, stdout=asyncio.subprocess.PIPE,
                                                     stderr=asyncio.subprocess.DEVNULL)
            try:
                out, _ = await asyncio.wait_for(p.communicate(), 60)
                self.speed = float(out)
            except (asyncio.TimeoutError, ValueError):
                if p.returncode is None:
                    p.kill()
                self.speed = 0.0

    def start(self) -> None:
        if not self.busy():
            self.why, self.step = "", "packages"
            self.task = asyncio.create_task(self._run(), name="voice-extra")

    async def _run(self) -> None:
        engine = str(settings().get("engine") or machine()["engine"])
        p = await asyncio.create_subprocess_exec(sys.executable, "-m", "backend.voice_extra", "fetch", engine,
                                                 cwd=APP, stdout=asyncio.subprocess.PIPE)
        try:
            assert p.stdout is not None
            async for line in p.stdout:
                try:
                    said = json.loads(line)
                except ValueError:
                    continue
                self.step = str(said.get("step") or "")
                if self.step == "failed":
                    self.why = str(said.get("why") or "")
            if await p.wait() or self.step != "done":
                self.why = self.why or "The download stopped."
                log.warning("voice extra: %s", self.why)
                return
        except asyncio.CancelledError:
            p.terminate()
            raise
        save(on=True)
        start_anew()


def start_anew() -> None:
    """Docker starts the app again as soon as it has ended."""
    log.info("voice extra: starting the app anew")
    asyncio.get_running_loop().call_later(1.0, os.kill, os.getpid(), signal.SIGTERM)


def register(app: Any, m: ModuleType, frontend_dir: Path) -> None:
    from . import parts  # noqa: PLC0415

    @app.get("/voice_extra.js", include_in_schema=False)
    async def js() -> Response:
        return FileResponse(frontend_dir / "voice_extra.js", media_type="application/javascript")

    extra = Extra()

    def owners_app() -> None:
        if not parts.home():
            raise HTTPException(status_code=404, detail="not found")

    guards = [Depends(m.require_session), Depends(owners_app)]

    @app.get("/api/voice-extra", dependencies=guards)
    async def view() -> dict[str, Any]:
        return await extra.view()

    @app.post("/api/voice-extra/test", dependencies=guards)
    async def test() -> dict[str, Any]:
        await extra.test()
        return await extra.view()

    @app.post("/api/voice-extra/on", dependencies=guards)
    async def on() -> dict[str, Any]:
        now = await extra.view()
        if now["state"] in ("on", "working"):
            return now
        if now["machine"]["too_old"]:
            raise HTTPException(status_code=409, detail="This processor is too old for it.")
        if not now["have"] and now["machine"]["free_mb"] < now["disk_mb"] * 1.5:
            raise HTTPException(status_code=409, detail="There isn't enough free space on the disk.")
        extra.start()
        return await extra.view()

    @app.post("/api/voice-extra/off", dependencies=guards)
    async def off() -> dict[str, Any]:
        if extra.busy() and extra.task is not None:
            extra.task.cancel()
        save(on=False)
        if extra.active:
            start_anew()
        return {"state": "off"}

    @app.on_event("startup")
    async def again() -> None:
        # Voice was on, and this version of the app needs its packages anew.
        if parts.home() and settings().get("on") and not extra.active:
            extra.start()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    sys.exit(try_out() if sys.argv[1] == "try" else fetch(sys.argv[2]))
