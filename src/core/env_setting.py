"""One setting from the environment, or else from ``alice.env``.

Compose doesn't hand every line of ``alice.env`` to the container, and a changed line gets there only
when the container is made anew. So look into the file too. Standard library only.
"""
from __future__ import annotations

import os
import pathlib


def env_setting(name: str, default: str = "") -> str:
    """The environment wins, also when it says "" on purpose."""
    if name in os.environ:
        return os.environ[name].strip()
    path = pathlib.Path(os.environ.get("ALICE_CONFIG") or "~/.config/alice/alice.env").expanduser()
    found = default
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            key, eq, value = line.strip().removeprefix("export ").partition("=")
            if eq and key.strip() == name:
                found = value.strip().strip("\"'")
    except (OSError, UnicodeDecodeError):
        pass
    return found
