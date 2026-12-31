#!/usr/bin/env python3
"""Initialize ~/.config/alice-console/auth.json.

Emits a freshly-generated 20-char base64-safe password to stdout ONCE.
Stores its scrypt hash + salt + a random session_key in the auth file.
Idempotent-friendly: if the file already exists and --force is not set,
refuses to overwrite.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import secrets
import sys
from pathlib import Path

SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_KEY_LEN = 32
SCRYPT_SALT_LEN = 16


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--out",
        default=os.environ.get(
            "ALICE_CONSOLE_AUTH",
            str(Path.home() / ".config/alice-console/auth.json"),
        ),
    )
    ap.add_argument("--username", default="jason")
    ap.add_argument("--force", action="store_true")
    ap.add_argument(
        "--password",
        default=None,
        help="Use this plaintext password instead of generating one.",
    )
    args = ap.parse_args()

    out = Path(args.out)
    if out.exists() and not args.force:
        print(f"refuse: {out} exists (use --force to overwrite)", file=sys.stderr)
        return 2
    try:                                  # what is theirs is kept under their id (backend/principals.py)
        before = json.loads(out.read_text())
        owner = before.get("id") or before.get("username")
    except (OSError, ValueError, AttributeError):
        owner = None
    out.parent.mkdir(parents=True, exist_ok=True)

    password = args.password or _gen_password()
    salt = secrets.token_bytes(SCRYPT_SALT_LEN)
    h = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_KEY_LEN,
    )
    session_key = secrets.token_bytes(32)

    doc = {
        "username": args.username,
        "hash": base64.urlsafe_b64encode(h).rstrip(b"=").decode(),
        "salt": base64.urlsafe_b64encode(salt).rstrip(b"=").decode(),
        "session_key": base64.urlsafe_b64encode(session_key).rstrip(b"=").decode(),
        "params": {"n": SCRYPT_N, "r": SCRYPT_R, "p": SCRYPT_P, "dklen": SCRYPT_KEY_LEN},
    }
    if owner:
        doc["id"] = owner
    out.write_text(json.dumps(doc, indent=2) + "\n")
    out.chmod(0o600)

    print(f"auth file: {out}")
    print(f"username : {args.username}")
    print(f"password : {password}")
    print("")
    print("SAVE THIS PASSWORD — plaintext is only shown once.")
    return 0


def _gen_password() -> str:
    """20 base64-safe chars, URL-safe."""
    raw = secrets.token_urlsafe(16)  # ~22 chars
    return raw[:20]


if __name__ == "__main__":
    sys.exit(main())
