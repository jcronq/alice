"""Pages in a browser, phone and computer: ``scripts/verify_pages.py``. Skips without playwright/chromium."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("playwright.async_api")
pytest.importorskip("ruamel.yaml")
pytest.importorskip("uvicorn")

SCRIPT = Path(__file__).resolve().parents[1] / "apps/alice-console/scripts/verify_pages.py"


@pytest.mark.parametrize("parts", [("empty", "tap", "outside", "mounted"), ("comment", "changes", "history"), ("offline", "two", "old"), ("thread",), ("notify",)], ids="-".join)
def test_pages_in_a_browser(tmp_path, parts):
    r = subprocess.run([sys.executable, str(SCRIPT), "--out", str(tmp_path), *(a for p in parts for a in ("--part", p))],
                       capture_output=True, text=True, timeout=600)
    out = r.stdout + r.stderr
    if "Executable doesn't exist" in out or "playwright install" in out:
        pytest.skip("chromium not installed for playwright")
    assert r.returncode == 0, "\n".join(ln for ln in out.splitlines() if ln.startswith("FAIL")) or out[-4000:]
