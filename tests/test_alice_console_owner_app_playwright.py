"""Browser pass of the owner's app while she waits for a sign-in: ``scripts/verify_owner_app.py``. Skips without playwright/chromium."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("playwright.async_api")
pytest.importorskip("ruamel.yaml")
pytest.importorskip("uvicorn")

SCRIPT = Path(__file__).resolve().parents[1] / "apps/alice-console/scripts/verify_owner_app.py"


def test_the_missing_sign_in_is_said_in_a_browser(tmp_path):
    r = subprocess.run([sys.executable, str(SCRIPT), "--out", str(tmp_path)], capture_output=True, text=True, timeout=300)
    out = r.stdout + r.stderr
    if "Executable doesn't exist" in out or "playwright install" in out:
        pytest.skip("chromium not installed for playwright")
    assert r.returncode == 0, out[-4000:]
    assert len(list(tmp_path.glob("*.png"))) == 12
