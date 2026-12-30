"""The loops of thinking and memory (``sandbox/s6``) as they are, with stand-ins for s6 and for the runs:
off means no run and a fresh heartbeat, and switching on needs no restart."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from core.config import parts

REPO = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(not (shutil.which("bash") and shutil.which("flock") and shutil.which("jq")),
                                reason="needs bash, flock and jq")
CASES = {"thinking": ("alice-thinker", "alice-think", "thinking-alive"),
         "memory": ("alice-memory-worker", "alice-memory-worker-wake", "memory-worker-alive")}


def until(what, seconds: float = 30) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if what():
            return True
        time.sleep(0.05)
    return False


@pytest.mark.parametrize("part", CASES)
def test_off_waits_and_on_needs_no_restart(tmp_path: Path, part: str) -> None:
    service, wake, alive = CASES[part]
    mind, state, bin_ = tmp_path / "mind", tmp_path / "state", tmp_path / "bin"
    for d in (mind / "config", mind / "inner/notes", state, bin_):
        d.mkdir(parents=True)
    (mind / "config/model.yml").write_text("thinking:\n  model: x\n")
    (mind / "config/alice.config.json").write_text("{}")
    parts.switch(mind, part, False)
    runs = tmp_path / "runs"
    for name, text in {"s6-setuidgid": 'shift; exec "$@"', "redirfd": 'shift 3; exec "$@"', "chown": "exit 0",
                       "sleep": "exec /bin/sleep 0.1", "inotifywait": "exec /bin/sleep 0.1",
                       wake: f"echo run >> {runs}"}.items():
        (bin_ / name).write_text(f"#!/bin/bash\n{text}\n")
        (bin_ / name).chmod(0o755)
    script = (REPO / "sandbox/s6" / service / "run").read_text()
    for real, ours in {"#!/command/with-contenv bash": "#!/usr/bin/env bash", "/state/worker": str(state),
                       "/home/alice/alice-mind": str(mind), "/opt/alice-venv/bin/python": sys.executable,
                       "/usr/local/bin/": f"{bin_}/"}.items():
        script = script.replace(real, ours)
    (tmp_path / "run").write_text(script)
    env = {"PATH": f"{bin_}:{os.environ['PATH']}", "ALICE_SRC": str(REPO / "src"), "HOME": str(tmp_path)}
    loop = subprocess.Popen(["bash", str(tmp_path / "run")], env=env, start_new_session=True)
    try:
        assert until((state / alive).exists), "no heartbeat while it is off"
        time.sleep(1)
        assert not runs.exists() and loop.poll() is None
        parts.switch(mind, part, True)
        assert until(runs.exists), "switched on, and nothing ran"
        parts.switch(mind, part, False)
        time.sleep(1)
        so_far = runs.read_text()
        time.sleep(1)
        assert runs.read_text() == so_far
        loop.send_signal(signal.SIGTERM)
        assert loop.wait(10) == 0
    finally:
        if loop.poll() is None:
            os.killpg(loop.pid, signal.SIGKILL)
