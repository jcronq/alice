#!/usr/bin/env python3
"""Mint a one-time passkey setup link for a console person (first passkey,
or recovery after losing a phone). Run on the console host as its user.

    setup_link.py jason                      # print the link
    setup_link.py katie --append ~/.alice-secrets/console-setup-links.txt

The link (https://console.jcronq.com/setup#<token>) works once, only
on the home network over https, until it expires (default 72 h, max 7 d).
``--break-glass`` makes it for https://console-home.jcronq.com instead (the
internet-outage address; its passkey only works there).
Opening it enrolls a passkey for that person on that device and signs
them in. ``--revoke`` drops every unused link for the person.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend import principals as pr  # noqa: E402
from backend import security as sec  # noqa: E402
from backend import setup_links as sl  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("id", help="principal id (principals.yaml), e.g. jason / katie")
    ap.add_argument("--hours", type=float, default=72.0)
    ap.add_argument("--append", help="also append 'id  expires  url' to this file (created 600)")
    ap.add_argument("--revoke", action="store_true", help="drop the person's unused links instead")
    ap.add_argument("--break-glass", action="store_true", help=f"link for {sec.BREAK_GLASS_URL} (outage address)")
    ap.add_argument(
        "--auth",
        default=os.environ.get("ALICE_CONSOLE_AUTH", str(Path.home() / ".config/alice-console/auth.json")),
    )
    args = ap.parse_args(argv)
    auth_file = Path(args.auth)
    ps = pr.REGISTRY.load(auth_file)
    p = ps.get(args.id)
    if p is None:
        print(f"refuse: no principal {args.id!r} (have: {', '.join(sorted(ps))})", file=sys.stderr)
        return 2
    if not pr.auth_path(auth_file, p).is_file():
        print(f"refuse: {args.id} has no account file (add_principal.py first)", file=sys.stderr)
        return 2
    if args.revoke:
        print(f"revoked {sl.revoke_for(auth_file, p.id)} unused link(s) for {p.id}")
        return 0
    if not 0 < args.hours <= sl.HOME_TTL_MAX_S / 3600:
        print("refuse: --hours must be in (0, 168]", file=sys.stderr)
        return 2
    rp_id = sec.HOME_RP_ID if args.break_glass else sec.TUNNEL_RP_ID
    token = sl.mint(auth_file, p.id, rp_id, args.hours * 3600, "cli", via="home")
    url = sl.url_for(rp_id, token)
    from datetime import datetime, timedelta, timezone  # noqa: PLC0415

    exp = (datetime.now(timezone.utc) + timedelta(hours=args.hours)).isoformat(timespec="minutes")
    if args.append:
        out = Path(args.append).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as fh:
            fh.write(f"{p.id}  expires {exp}  {url}\n")
        os.chmod(out, 0o600)
        print(f"{p.id}: link appended to {out} (expires {exp}; home Wi-Fi only, one use)")
    else:
        print(f"{p.id}  expires {exp}  (home Wi-Fi only, one use)\n{url}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
