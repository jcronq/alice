"""The first sign-in of a new install: a one-time code, then a name and a password.

``python -m backend.first_run code`` (run at the computer, by ``bin/alice-app code``) prints a code
such as ``K7QM-4XWP`` and keeps its hash in ``first-code.json`` beside ``auth.json``. ``/welcome``
takes it, once, within MINUTES. With ``--reset`` the code also works when there is an owner already:
a new password, every session ended, all passkeys gone, everything else as it was, also under another
name: what is the owner's hangs on their id, which stays.

Without a live code none of this does anything, so a host whose ``auth.json`` came from
``scripts/init_auth.py`` has no first sign-in. Five wrong tries end a code: 40 random bits can't be
guessed in five, and whoever sits at the computer can have another.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import sys
import threading
import time
from pathlib import Path
from types import ModuleType
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response

MINUTES = 30
TRIES = 5
LETTERS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"      # 32, without 0 O 1 I
_LOCK = threading.Lock()


def code_path(auth_file: Path) -> Path:
    return auth_file.with_name("first-code.json")


def _plain(code: Any) -> str:
    """As typed on a phone: small letters, spaces, any dash."""
    return re.sub(r"[^A-Z0-9]", "", str(code or "").upper())[:32]


def _hash(code: str, salt: str) -> str:
    return hashlib.scrypt(code.encode(), salt=salt.encode(), n=2**14, r=8, p=1, dklen=32).hex()


def _write(path: Path, doc: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(doc, fh)
    os.replace(tmp, path)


def mint(auth_file: Path, reset: bool = False, minutes: int = MINUTES) -> str:
    code = "".join(secrets.choice(LETTERS) for _ in range(8))
    salt = secrets.token_hex(16)
    with _LOCK:
        _write(code_path(auth_file), {"h": _hash(code, salt), "salt": salt, "reset": reset, "left": TRIES,
                                      "exp": time.time() + minutes * 60})
    return f"{code[:4]}-{code[4:]}"


def _live(auth_file: Path) -> dict[str, Any] | None:
    try:
        doc = json.loads(code_path(auth_file).read_text())
        if float(doc["exp"]) <= time.time() or int(doc["left"]) <= 0:
            return None
        if auth_file.exists() and not doc.get("reset"):
            return None
        return doc
    except (OSError, ValueError, KeyError, TypeError):
        return None


def no_owner(auth_file: Path) -> bool:
    return not auth_file.exists()


def state(auth_file: Path) -> str:
    """``open``: a code is waiting. ``code``: nobody owns this yet, and a code is needed. ``done``."""
    if _live(auth_file):
        return "open"
    return "code" if no_owner(auth_file) else "done"


def take(auth_file: Path, code: Any, keep: bool = False) -> bool:
    """True once for the right code; ``keep``: it goes on working. A wrong one costs a try."""
    with _LOCK:
        doc = _live(auth_file)
        if doc is None:
            return False
        if secrets.compare_digest(_hash(_plain(code), doc["salt"]), doc["h"]):
            if not keep:
                code_path(auth_file).unlink(missing_ok=True)
            return True
        doc["left"] = int(doc["left"]) - 1
        _write(code_path(auth_file), doc)
        return False


def login_name(name: Any) -> str:
    """What somebody signs in with: small letters and digits of their first name."""
    first = (str(name or "").strip().lower().split() or [""])[0]
    return re.sub(r"[^a-z0-9_]", "", first)[:32].lstrip("0123456789_") or "owner"


def register(app: Any, m: ModuleType, frontend_dir: Path) -> None:
    from . import own_name
    from . import security as sec

    @app.get("/welcome", include_in_schema=False)
    async def welcome() -> Response:
        now = state(m.AUTH_FILE)
        if now == "done":
            return RedirectResponse("/login", status_code=302)
        html = m.versioned_html("welcome.html").replace("<body ", f'<body data-state="{now}" ', 1)
        return HTMLResponse(html, headers={"Cache-Control": "no-cache"})

    @app.get("/welcome.js", include_in_schema=False)
    async def welcome_js() -> Response:
        return FileResponse(frontend_dir / "welcome.js", media_type="application/javascript")

    @app.post("/api/first-run")
    async def first_run(request: Request) -> Response:
        ip = sec.LIMITER.guard(request, global_cap=False)
        if state(m.AUTH_FILE) != "open":
            raise HTTPException(status_code=403, detail="That code has expired or was used. Make a new one at the computer: alice-app code")
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="bad request")
        name, password = login_name(body.get("name")), str(body.get("password") or "")
        # Before the code is used up: a short password shouldn't cost it.
        if len(password) < sec.MIN_PASSWORD_LEN:
            raise HTTPException(status_code=400, detail=f"The password needs at least {sec.MIN_PASSWORD_LEN} characters.")
        if len(password) > 1024:
            raise HTTPException(status_code=400, detail="That password is too long.")
        old = m._principals.primary_auth(m.AUTH_FILE)            # {}: nobody yet, or not readable
        taken = own_name.taken(m, name) if name != old.get("username") else ""
        if not take(m.AUTH_FILE, body.get("code"), keep=bool(taken)):
            sec.LIMITER.fail(ip, global_cap=False)
            raise HTTPException(status_code=401, detail="That code isn't right. Look at it again; after five wrong tries you need a new one.")
        if taken:                                                 # said only to who has the code
            raise HTTPException(status_code=409, detail=taken)
        salt = secrets.token_bytes(m.SCRYPT_SALT_LEN)
        owner = name
        if old:
            own_name.settle(m)
            owner = m._principals.primary(m._principals_map()).id
        auth = {
            "username": name, "id": owner, **own_name.earlier(old, name), "hash": m._b64e(m._scrypt(password, salt)), "salt": m._b64e(salt),
            "session_key": m._b64e(secrets.token_bytes(32)),
            "params": {"n": m.SCRYPT_N, "r": m.SCRYPT_R, "p": m.SCRYPT_P, "dklen": m.SCRYPT_KEY_LEN},
            "password_changed": sec._now_iso(),
        }
        m.AUTH_FILE.with_name("passkeys.json").unlink(missing_ok=True)
        sec.write_private_json(m.AUTH_FILE, auth)
        m._principals.REGISTRY.clear()
        m.app.state.push.store.keep_only(owner, "")          # signed-out devices get no alerts
        sec.LIMITER.success(ip)
        m.log.warning("first sign-in: the owner's sign-in was set from %s", ip)
        resp = JSONResponse({"ok": True, "username": name, "redirect": "/"})
        m._issue_session(request, resp, auth, auth_at=time.time())
        return resp


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="first_run")
    ap.add_argument("what", choices=["code", "state"])
    ap.add_argument("--reset", action="store_true", help="also when there is an owner already")
    args = ap.parse_args(argv)
    auth = Path(os.environ.get("ALICE_CONSOLE_AUTH", Path.home() / ".config/alice-console/auth.json"))
    if args.what == "state":
        print(state(auth))
        return 0
    if not no_owner(auth) and not args.reset:
        print("This app has an owner already. For a new password: alice-app code --reset", file=sys.stderr)
        return 1
    print(mint(auth, args.reset))
    return 0


if __name__ == "__main__":
    sys.exit(main())
