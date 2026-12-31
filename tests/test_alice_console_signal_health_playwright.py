"""Browser pass of Services → Signal: ``scripts/verify_signal_health.py``. Skips without playwright/chromium."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("playwright.async_api")
pytest.importorskip("ruamel.yaml")
pytest.importorskip("uvicorn")

SCRIPT = Path(__file__).resolve().parents[1] / "apps/alice-console/scripts/verify_signal_health.py"


def test_the_status_of_signal_in_a_browser(tmp_path):
    r = subprocess.run([sys.executable, str(SCRIPT), "--out", str(tmp_path)], capture_output=True, text=True, timeout=600)
    out = r.stdout + r.stderr
    if "Executable doesn't exist" in out or "playwright install" in out:
        pytest.skip("chromium not installed for playwright")
    assert r.returncode == 0, out[-4000:]
    assert len(list(tmp_path.glob("*.png"))) == 20
