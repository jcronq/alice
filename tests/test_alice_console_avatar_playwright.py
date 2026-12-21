"""Browser pass: profile picture upload → shown in the top bar → remove →
letter returns, at 1440 and 390 wide. Wraps
``apps/alice-console/scripts/verify_avatar.py`` (loopback fakes only).
Skips without playwright/chromium or Pillow.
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

SCRIPT = Path(__file__).resolve().parents[1] / "apps/alice-console/scripts/verify_avatar.py"


def test_avatar_upload_and_remove_in_browser(tmp_path):
    r = subprocess.run(
        [sys.executable, str(SCRIPT), "--out", str(tmp_path)],
        capture_output=True, text=True, timeout=300,
    )
    out = r.stdout + r.stderr
    if "Executable doesn't exist" in out or "playwright install" in out:
        pytest.skip("chromium not installed for playwright")
    assert r.returncode == 0, out[-4000:]
    names = {p.name for p in tmp_path.glob("*.png")}
    for vp in ("desktop", "phone"):
        assert {f"{vp}-2-uploaded.png", f"{vp}-4-removed.png"} <= names
