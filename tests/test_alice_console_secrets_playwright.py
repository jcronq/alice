"""Browser pass of the console's Secrets page: ``scripts/verify_secrets_page.py``
(loopback fakes, made-up values). Skips without playwright/chromium or py_webauthn."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("playwright.async_api")
pytest.importorskip("ruamel.yaml")
pytest.importorskip("uvicorn")
pytest.importorskip("webauthn")

SCRIPT = Path(__file__).resolve().parents[1] / "apps/alice-console/scripts/verify_secrets_page.py"


def test_secrets_page_in_browser(tmp_path):
    r = subprocess.run([sys.executable, str(SCRIPT), "--out", str(tmp_path)], capture_output=True, text=True, timeout=600)
    out = r.stdout + r.stderr
    if "Executable doesn't exist" in out or "playwright install" in out:
        pytest.skip("chromium not installed for playwright")
    assert r.returncode == 0, out[-4000:]
    assert {"phone-saved.png", "desktop-colours.png", "app-password.png"} <= {p.name for p in tmp_path.glob("*.png")}
