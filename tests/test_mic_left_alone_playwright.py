"""Scrolling a page, or an answer coming in on it, during a conversation in the phone app: no sound.

Wraps ``apps/alice-console/scripts/verify_mic_left_alone.py`` (loopback, fake voice). Skips when
playwright, chromium or the console's deps are missing.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("playwright.async_api")
pytest.importorskip("ruamel.yaml")
pytest.importorskip("uvicorn")
pytest.importorskip("PIL")

SCRIPT = Path(__file__).resolve().parents[1] / "apps/alice-console/scripts/verify_mic_left_alone.py"


def test_a_page_leaves_the_apps_microphone_alone():
    r = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True, timeout=600)
    out = r.stdout + r.stderr
    if "Executable doesn't exist" in out or "playwright install" in out:
        pytest.skip("chromium not installed for playwright")
    assert r.returncode == 0, "\n".join(ln for ln in out.splitlines() if ln.startswith("FAIL")) or out[-4000:]
