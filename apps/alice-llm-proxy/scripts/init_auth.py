#!/usr/bin/env python3
"""Create the viewer login (same scrypt + signed-cookie pattern as
alice-console's init_auth.py).

Writes:
  ~/.config/alice-llm-proxy/auth.json      — scrypt hash + session key (0600)
  ~/.alice-secrets/alice-llm-proxy.yaml    — username + plaintext password (0600)

Never prints the password. Refuses to overwrite without --force.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from alice_llm_proxy.auth import make_auth_doc  # noqa: E402


def _write_0600(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    path.chmod(0o600)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--auth",
        default=os.environ.get("ALICE_LLM_PROXY_AUTH")
        or str(Path.home() / ".config/alice-llm-proxy/auth.json"),
    )
    ap.add_argument(
        "--secret", default=str(Path.home() / ".alice-secrets/alice-llm-proxy.yaml")
    )
    ap.add_argument("--username", default="jason")
    ap.add_argument("--url", default="http://10.20.30.177:4100/requests")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    auth, secret = Path(a.auth), Path(a.secret)
    if (auth.exists() or secret.exists()) and not a.force:
        print(f"refuse: {auth} or {secret} exists (use --force)", file=sys.stderr)
        return 2
    password = secrets.token_urlsafe(18)
    _write_0600(auth, json.dumps(make_auth_doc(a.username, password), indent=2) + "\n")
    _write_0600(
        secret,
        "# alice-llm-proxy request viewer login\n"
        f"url: {a.url}\nusername: {a.username}\npassword: {password}\n",
    )
    print(f"auth file : {auth}\ncredentials: {secret} (0600)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
