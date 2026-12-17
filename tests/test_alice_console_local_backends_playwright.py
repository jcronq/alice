"""Browser pass over local alice-console in BOTH host configs.

Wraps ``apps/alice-console/scripts/verify_local_backends.py``: fake
status-site / fake podman / fake llama + hostinfo, then full-page
screenshots of every tab, chat sends once + shows once (before and after
reload) and the Inference tab renders — for ``statussite`` (aimax1) and
``podman-exec`` (Bazzite). Skips when playwright/chromium or the
console's deps are missing (e.g. the slim CI env).
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("playwright.async_api")
pytest.importorskip("ruamel.yaml")
pytest.importorskip("uvicorn")

SCRIPT = Path(__file__).resolve().parents[1] / "apps/alice-console/scripts/verify_local_backends.py"


def test_both_chat_backends_in_browser(tmp_path):
    r = subprocess.run(
        [sys.executable, str(SCRIPT), "--out", str(tmp_path)],
        capture_output=True, text=True, timeout=600,
    )
    out = r.stdout + r.stderr
    if "Executable doesn't exist" in out or "playwright install" in out:
        pytest.skip("chromium not installed for playwright")
    assert r.returncode == 0, out[-4000:]
    shots = {p.name for p in tmp_path.glob("*.png")}
    for mode in ("statussite", "podman-exec"):
        for tab in ("chat", "config", "services", "inference", "models", "credentials"):
            assert f"{mode}-{tab}.png" in shots
