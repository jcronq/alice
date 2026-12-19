"""The red-team probe passes against a local fake-backed console, and
refuses targets that aren't ours (security/RED_TEAM.md)."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "apps" / "alice-console" / "scripts" / "redteam_probe.py"


def test_probe_self_test_passes():
    # The self-test boots a real console subprocess: needs its deps.
    for mod in ("ruamel.yaml", "uvicorn", "fastapi", "multipart"):
        pytest.importorskip(mod)
    r = subprocess.run([sys.executable, str(SCRIPT), "--self-test"], capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, (r.stdout + r.stderr)[-4000:]
    assert " 0 failed" in r.stdout


def test_probe_refuses_foreign_and_unflagged_public_targets():
    for url in ("https://example.com", "https://dash.cloudflare.com", "https://console.jcronq.com"):
        r = subprocess.run([sys.executable, str(SCRIPT), url], capture_output=True, text=True, timeout=30)
        assert r.returncode == 2 and "refusing" in r.stdout, url
