"""The viewer's s6 script waits while the viewer is switched off.

s6 restarts a longrun after any exit, so a switched-off viewer that exits 0
comes back every second.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

RUN = Path(__file__).resolve().parents[1] / "sandbox/s6/alice-viewer/run"


def _start(tmp_path: Path, model_yml: str | None) -> tuple[subprocess.Popen, Path, Path]:
    config = tmp_path / "config"
    config.mkdir()
    if model_yml is not None:
        (config / "model.yml").write_text(model_yml)
    started = tmp_path / "started"
    fake = tmp_path / "bin"
    fake.mkdir()
    setuidgid = fake / "s6-setuidgid"
    setuidgid.write_text(f'#!/bin/bash\necho "$@" > "{started}"\n')
    setuidgid.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{fake}:{os.environ['PATH']}",
        "ALICE_MIND": str(tmp_path),
        "ALICE_VIEWER_PYTHON": sys.executable,
        "ALICE_VIEWER_RECHECK_S": "0.1",
    }
    return subprocess.Popen(["bash", str(RUN)], env=env), started, config


@pytest.mark.parametrize(
    "model_yml",
    [None, "viewer:\n  enabled: true\n", "viewer:\n  model: x\n", "viewer: [broken"],
)
def test_starts_unless_switched_off(tmp_path: Path, model_yml: str | None) -> None:
    proc, started, _ = _start(tmp_path, model_yml)
    assert proc.wait(timeout=20) == 0
    assert started.read_text().split() == ["alice", sys.executable, "-m", "viewer.main"]


def test_waits_while_off_and_starts_when_switched_on(tmp_path: Path) -> None:
    proc, started, config = _start(tmp_path, "viewer:\n  enabled: false\n")
    try:
        time.sleep(1.5)
        assert proc.poll() is None
        assert not started.exists()
        (config / "model.yml").write_text("viewer:\n  enabled: true\n")
        assert proc.wait(timeout=20) == 0
        assert started.exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
