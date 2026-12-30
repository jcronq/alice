"""Published pages are live in the console + status site, and render colours / tables / images.

Wraps ``apps/alice-console/scripts/verify_live_pages.py`` (all loopback, temp
STATUS_DIR, desktop + iPhone): new / hidden pages show without reload, the
open page's markdown refreshes in place (scroll kept, no "Loading…"), no
polling while the tab is hidden; hex swatches, phone-scrollable tables,
``assets/`` thumbnails + lightbox; the real status site serves ``assets/``
images only. Skips when playwright/chromium or the console's deps are missing.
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

SCRIPT = Path(__file__).resolve().parents[1] / "apps/alice-console/scripts/verify_live_pages.py"


@pytest.mark.parametrize("viewport", ["desktop", "iphone"])
@pytest.mark.parametrize("part", ["console", "render", "status"])        # side by side: they wait for polls
def test_pages_are_live_and_render(tmp_path, part, viewport):
    r = subprocess.run([sys.executable, str(SCRIPT), "--out", str(tmp_path), "--part", part, "--viewport", viewport],
                       capture_output=True, text=True, timeout=600)
    out = r.stdout + r.stderr
    if "Executable doesn't exist" in out or "playwright install" in out:
        pytest.skip("chromium not installed for playwright")
    assert r.returncode == 0, "\n".join(ln for ln in out.splitlines() if ln.startswith("FAIL")) or out[-4000:]
