"""Browser pass: the push service worker registers at "/", the page reports
presence, and Account → Notifications renders off / on / denied /
unsupported / plain-http / iPhone-Safari at 390 and 1440. Wraps
``apps/alice-console/scripts/verify_push.py`` (loopback fakes only; the
console's https egress goes to a dead proxy). Skips without
playwright/chromium.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("playwright.async_api")
pytest.importorskip("ruamel.yaml")
pytest.importorskip("uvicorn")

SCRIPT = (
    Path(__file__).resolve().parents[1] / "apps/alice-console/scripts/verify_push.py"
)


def test_push_worker_and_settings_states_in_browser(tmp_path):
    r = subprocess.run(
        [sys.executable, str(SCRIPT), "--out", str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=400,
    )
    out = r.stdout + r.stderr
    if "Executable doesn't exist" in out or "playwright install" in out:
        pytest.skip("chromium not installed for playwright")
    assert r.returncode == 0, out[-4000:]
    names = {p.name for p in tmp_path.glob("*.png")}
    for vp in ("390", "1440"):
        assert {
            f"{vp}-1-off.png",
            f"{vp}-2-on.png",
            f"{vp}-3-denied.png",
            f"{vp}-4-unsupported.png",
            f"{vp}-5-insecure.png",
            f"{vp}-6-ios-browser.png",
        } <= names
