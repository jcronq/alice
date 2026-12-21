#!/usr/bin/env python3
"""Add a second (third, …) person to alice-console, or reset their initial
password.

    add_principal.py katie --display-name Katie            # role: household
    add_principal.py katie --reset                         # new initial password

* Adds ``<id>`` to ``principals.yaml`` next to auth.json (creating the
  file with the existing auth.json user as the primary owner if needed).
  The primary's ``auth.json`` / ``passkeys.json`` are never touched.
* Writes ``users/<id>/auth.json`` (mode 600): a random **initial
  password** that works only from the home network (not through the
  tunnel) and only until it expires (default 7 days). A session from it
  can do one thing: set their own password. Printed to stdout ONCE.
* ``--reset`` keeps their passkeys, replaces the password with a new
  initial one, and rotates their session key (signs them out everywhere).

Run on the console host as the console's user.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import secrets
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend import principals as pr  # noqa: E402
from backend.security import write_private_json  # noqa: E402

SCRYPT_N, SCRYPT_R, SCRYPT_P, SCRYPT_KEY_LEN, SCRYPT_SALT_LEN = 2**14, 8, 1, 32, 16
# No 0/O/1/l/I: read aloud or typed off a phone screen.
_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def gen_password() -> str:
    """4 groups of 5 from a 31-char alphabet: ~99 bits."""
    return "-".join("".join(secrets.choice(_ALPHABET) for _ in range(5)) for _ in range(4))


def _write_principals(path: Path, doc: dict) -> None:
    import yaml  # noqa: PLC0415

    header = (
        "# alice-console principals (backend/principals.py). Host-only: holds no\n"
        "# secrets, but never commit it. Template: config/principals.yaml.example\n"
    )
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(header + yaml.safe_dump(doc, sort_keys=False))
    os.replace(tmp, path)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("id", help="principal id = login username (lowercase, e.g. katie)")
    ap.add_argument("--role", default=None, choices=pr.ROLES, help="default household (new) / unchanged (--reset)")
    ap.add_argument("--display-name", default=None)
    ap.add_argument("--expires-days", type=float, default=7.0)
    ap.add_argument("--reset", action="store_true", help="new initial password for an existing person")
    ap.add_argument(
        "--auth",
        default=os.environ.get("ALICE_CONSOLE_AUTH", str(Path.home() / ".config/alice-console/auth.json")),
    )
    args = ap.parse_args(argv)

    auth_file = Path(args.auth)
    if not auth_file.is_file():
        print(f"refuse: {auth_file} missing (run init_auth.py for the owner first)", file=sys.stderr)
        return 2
    if not pr.ID_RE.match(args.id):
        print(f"refuse: bad id {args.id!r} (lowercase letters/digits/_)", file=sys.stderr)
        return 2
    primary_user = json.loads(auth_file.read_text()).get("username") or ""
    if args.id == primary_user:
        print(f"refuse: {args.id!r} is the primary owner (use init_auth.py / change password)", file=sys.stderr)
        return 2
    if not 0 < args.expires_days <= 30:
        print("refuse: --expires-days must be in (0, 30]", file=sys.stderr)
        return 2

    import yaml  # noqa: PLC0415

    pfile = pr.principals_file(auth_file)
    if pfile.exists():
        doc = yaml.safe_load(pfile.read_text()) or {}
        pr.parse(pfile.read_text(), primary_user)  # refuse to build on a broken file
    else:
        pid = primary_user if pr.ID_RE.match(primary_user) else "owner"
        doc = {"principals": {pid: {"role": "owner", "primary": True, "display_name": primary_user.capitalize()}}}
    people = doc.setdefault("principals", {})
    existing = people.get(args.id)
    if existing and existing.get("primary"):
        print(f"refuse: {args.id!r} is the primary", file=sys.stderr)
        return 2

    role = args.role or (existing or {}).get("role") or "household"
    name = args.display_name or (existing or {}).get("display_name") or args.id.capitalize()
    p = pr.Principal(args.id, role, name, False)
    afile = pr.auth_path(auth_file, p)
    if afile.exists() and not args.reset:
        print(f"refuse: {afile} exists (use --reset for a new initial password)", file=sys.stderr)
        return 2
    if args.reset and not afile.exists():
        print(f"refuse: --reset but {afile} doesn't exist", file=sys.stderr)
        return 2

    people[args.id] = {**(existing or {}), "role": role, "display_name": name}
    pr.parse(yaml.safe_dump(doc), primary_user)  # validate before writing anything

    password = gen_password()
    salt = secrets.token_bytes(SCRYPT_SALT_LEN)
    h = hashlib.scrypt(password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=SCRYPT_KEY_LEN)
    now = datetime.now(timezone.utc)
    auth = {
        "username": args.id,
        "hash": _b64(h),
        "salt": _b64(salt),
        "session_key": _b64(secrets.token_bytes(32)),
        "params": {"n": SCRYPT_N, "r": SCRYPT_R, "p": SCRYPT_P, "dklen": SCRYPT_KEY_LEN},
        "initial_password": {
            "created": now.isoformat(timespec="seconds"),
            "expires": (now + timedelta(days=args.expires_days)).isoformat(timespec="seconds"),
        },
    }
    afile.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(afile.parent.parent, 0o700)
    os.chmod(afile.parent, 0o700)
    write_private_json(afile, auth)
    _write_principals(pfile, doc)

    print(f"principal : {args.id} ({role})")
    print(f"username  : {args.id}")
    print(f"password  : {password}")
    print(f"expires   : {auth['initial_password']['expires']} (home network only; must be changed on first sign-in)")
    print("")
    print("Plaintext is shown only once.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
