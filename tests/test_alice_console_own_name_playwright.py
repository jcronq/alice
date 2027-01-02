"""Browser pass of Profile & sign-in → Your name: ``scripts/verify_own_name.py``. Skips without playwright/chromium."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("playwright.async_api")
pytest.importorskip("ruamel.yaml")
pytest.importorskip("uvicorn")
pytest.importorskip("webauthn")

SCRIPT = Path(__file__).resolve().parents[1] / "apps/alice-console/scripts/verify_own_name.py"


def test_a_new_name_in_a_browser(tmp_path):
    r = subprocess.run([sys.executable, str(SCRIPT), "--out", str(tmp_path)], capture_output=True, text=True, timeout=300)
    out = r.stdout + r.stderr
    if "Executable doesn't exist" in out or "playwright install" in out:
        pytest.skip("chromium not installed for playwright")
    assert r.returncode == 0, out[-4000:]
    assert len(list(tmp_path.glob("*.png"))) == 30
