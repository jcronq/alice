"""Auth.

Two separate things:
  * API auth (/v1/*): the same Bearer master key every client already
    sends LiteLLM (LITELLM_MASTER_KEY). Constant-time compare.
  * Viewer auth (/requests/*): same pattern as alice-console — scrypt
    password hash + HMAC-signed session cookie, stored in an auth.json
    written by scripts/init_auth.py.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from pathlib import Path
from typing import Any

SESSION_COOKIE = "llmproxy_session"
SESSION_TTL_S = 30 * 86400


def b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def bearer_ok(headers: Any, master_key: str | None) -> bool:
    if not master_key:
        return True  # auth disabled (tests / explicitly unset)
    cand = None
    auth = headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        cand = auth[7:].strip()
    cand = cand or headers.get("x-api-key") or headers.get("api-key")
    if not cand:
        return False
    return hmac.compare_digest(cand.encode(), master_key.encode())


def make_auth_doc(username: str, password: str) -> dict[str, Any]:
    salt = secrets.token_bytes(16)
    params = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}
    h = hashlib.scrypt(password.encode(), salt=salt, **params)
    return {
        "username": username,
        "hash": b64e(h),
        "salt": b64e(salt),
        "session_key": b64e(secrets.token_bytes(32)),
        "params": params,
    }


class ViewerAuth:
    def __init__(self, path: Path):
        self.path = Path(path)

    def _doc(self) -> dict[str, Any] | None:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return None

    @property
    def configured(self) -> bool:
        return self._doc() is not None

    def check_password(self, username: str, password: str) -> bool:
        d = self._doc()
        if not d or not hmac.compare_digest(
            username.encode(), str(d["username"]).encode()
        ):
            return False
        p = d.get("params") or {"n": 2**14, "r": 8, "p": 1, "dklen": 32}
        h = hashlib.scrypt(password.encode(), salt=b64d(d["salt"]), **p)
        return hmac.compare_digest(h, b64d(d["hash"]))

    def issue(self, username: str) -> str:
        d = self._doc()
        assert d is not None
        now = int(time.time())
        body = b64e(
            json.dumps(
                {"u": username, "iat": now, "exp": now + SESSION_TTL_S}, sort_keys=True
            ).encode()
        )
        mac = b64e(
            hmac.new(b64d(d["session_key"]), body.encode(), hashlib.sha256).digest()
        )
        return f"{body}.{mac}"

    def verify(self, cookie: str | None) -> dict[str, Any] | None:
        d = self._doc()
        if not d or not cookie or "." not in cookie:
            return None
        body, mac = cookie.split(".", 1)
        want = hmac.new(b64d(d["session_key"]), body.encode(), hashlib.sha256).digest()
        try:
            if not hmac.compare_digest(want, b64d(mac)):
                return None
            payload = json.loads(b64d(body))
        except Exception:
            return None
        if payload.get("exp", 0) < time.time():
            return None
        return payload
