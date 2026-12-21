#!/usr/bin/env python3
"""Add a second (third, …) person to alice-console, or give them a fresh
start.

    add_principal.py katie --display-name Katie --email her@gmail.com
    add_principal.py katie --reset          # new setup link, signs her out everywhere

* Adds ``<id>`` to ``principals.yaml`` next to auth.json (creating the
  file with the existing auth.json user as the primary owner if needed).
  The primary's ``auth.json`` / ``passkeys.json`` are never touched.
* Writes ``users/<id>/auth.json`` (mode 600) with their own session key
  and a random password nobody is ever shown: they sign in with passkeys.
* Mints a one-time **setup link** (scripts/setup_link.py): home Wi-Fi
  only, https, one use, expires (default 72 h). Printed, or ``--append``ed
  to a 600 file.
* ``--reset`` keeps their passkeys, rotates their session key (signs them
  out everywhere), drops their unused links and mints a new one.
* ``--email``: their Cloudflare Access identity, needed to sign in away
  from home (Access) and for away-from-home setup links.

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
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from backend import principals as pr  # noqa: E402
from backend import setup_links as sl  # noqa: E402
from backend.security import write_private_json  # noqa: E402

SCRYPT_N, SCRYPT_R, SCRYPT_P, SCRYPT_KEY_LEN, SCRYPT_SALT_LEN = 2**14, 8, 1, 32, 16


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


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
    ap.add_argument("--email", default=None, help="Cloudflare Access email (away-from-home passkey)")
    ap.add_argument("--hours", type=float, default=72.0, help="setup link lifetime (max 168)")
    ap.add_argument("--append", help="append the setup link to this file (600) instead of printing it")
    ap.add_argument("--reset", action="store_true", help="new session key + setup link for an existing person")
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
    if not 0 < args.hours <= 168:
        print("refuse: --hours must be in (0, 168]", file=sys.stderr)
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
        print(f"refuse: {afile} exists (use --reset)", file=sys.stderr)
        return 2
    if args.reset and not afile.exists():
        print(f"refuse: --reset but {afile} doesn't exist", file=sys.stderr)
        return 2

    people[args.id] = {**(existing or {}), "role": role, "display_name": name}
    if args.email:
        people[args.id]["email"] = args.email.strip().lower()
    pr.parse(yaml.safe_dump(doc), primary_user)  # validate before writing anything

    if args.reset:
        auth = json.loads(afile.read_text())
        auth["session_key"] = _b64(secrets.token_bytes(32))
        auth["sessions_revoked"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    else:
        # A password nobody is ever shown: sign-in is passkeys (setup link).
        salt = secrets.token_bytes(SCRYPT_SALT_LEN)
        h = hashlib.scrypt(secrets.token_bytes(32).hex().encode(), salt=salt,
                           n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=SCRYPT_KEY_LEN)
        auth = {
            "username": args.id,
            "hash": _b64(h),
            "salt": _b64(salt),
            "session_key": _b64(secrets.token_bytes(32)),
            "params": {"n": SCRYPT_N, "r": SCRYPT_R, "p": SCRYPT_P, "dklen": SCRYPT_KEY_LEN},
            "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
    afile.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(afile.parent.parent, 0o700)
    os.chmod(afile.parent, 0o700)
    write_private_json(afile, auth)
    _write_principals(pfile, doc)
    pr.REGISTRY.clear()
    if args.reset:
        sl.revoke_for(auth_file, args.id)

    print(f"principal : {args.id} ({role})")
    link_args = [args.id, "--hours", str(args.hours), "--auth", str(auth_file)]
    if args.append:
        link_args += ["--append", args.append]
    import setup_link  # noqa: PLC0415 — same directory

    return setup_link.main(link_args)


if __name__ == "__main__":
    raise SystemExit(main())
