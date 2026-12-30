"""What needs a yes, in a browser. Wraps ``apps/alice-console/scripts/verify_approvals.py`` (loopback, invented requests)."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("playwright.async_api")
pytest.importorskip("ruamel.yaml")
pytest.importorskip("uvicorn")
pytest.importorskip("PIL")

SCRIPT = Path(__file__).resolve().parents[1] / "apps/alice-console/scripts/verify_approvals.py"


def test_asked_opened_answered(tmp_path):
    r = subprocess.run([sys.executable, str(SCRIPT), "--out", str(tmp_path)], capture_output=True, text=True, timeout=400)
    out = r.stdout + r.stderr
    if "Executable doesn't exist" in out or "playwright install" in out:
        pytest.skip("chromium not installed for playwright")
    assert r.returncode == 0, "\n".join(ln for ln in out.splitlines() if ln.startswith("FAIL")) or out[-4000:]
