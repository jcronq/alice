"""Browser pass: passkey register + sign-in (Chromium virtual
authenticator), change password, raw HTML in a reply renders as text,
no CSP violations. Wraps ``apps/alice-console/scripts/verify_account_security.py``
(loopback fakes only). Skips without playwright/chromium or py_webauthn.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("playwright.async_api")
pytest.importorskip("ruamel.yaml")
pytest.importorskip("uvicorn")
pytest.importorskip("webauthn")

SCRIPT = Path(__file__).resolve().parents[1] / "apps/alice-console/scripts/verify_account_security.py"


def test_passkey_and_change_password_in_browser(tmp_path):
    r = subprocess.run(
        [sys.executable, str(SCRIPT), "--out", str(tmp_path)],
        capture_output=True, text=True, timeout=300,
    )
    out = r.stdout + r.stderr
    if "Executable doesn't exist" in out or "playwright install" in out:
        pytest.skip("chromium not installed for playwright")
    assert r.returncode == 0, out[-4000:]
    assert {"03-account-passkey-added.png", "04-signed-in-with-passkey.png",
            "06-password-changed.png"} <= {p.name for p in tmp_path.glob("*.png")}
