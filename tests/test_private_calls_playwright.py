"""Browser pass for the words of private calls: the owner's page, deleting, the loudspeaker.
Wraps ``apps/alice-console/scripts/verify_private_calls.py`` (loopback, its own
status directory). Skips without playwright/chromium."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("playwright.async_api")
pytest.importorskip("ruamel.yaml")
pytest.importorskip("uvicorn")

SCRIPT = Path(__file__).resolve().parents[1] / "apps/alice-console/scripts/verify_private_calls.py"


def test_private_calls_in_browser(tmp_path):
    r = subprocess.run([sys.executable, str(SCRIPT), "--out", str(tmp_path)],
                       capture_output=True, text=True, timeout=300)
    out = r.stdout + r.stderr
    if "Executable doesn't exist" in out or "playwright install" in out:
        pytest.skip("chromium not installed for playwright")
    assert r.returncode == 0, out[-4000:]
