"""The repository's own commands (``status-chat``, ``task``, …) on ``PATH``.

Prompts tell her to run them by name. The owner's folder of tools
(``~/alice-tools/bin``) comes first, so a command of the owner's own replaces
ours; but it is theirs, and may hold none of ours or be empty.
"""

from __future__ import annotations

import os
import pathlib
from typing import MutableMapping

BIN = pathlib.Path(__file__).resolve().parents[3] / "bin"
OWNERS = "/alice-tools/bin"


def add_to_path(env: MutableMapping[str, str] = os.environ, folder: pathlib.Path = BIN) -> None:
    """Put ``folder`` on ``PATH``, right after the owner's tools."""
    parts = [p for p in env.get("PATH", os.defpath).split(os.pathsep) if p]
    if not folder.is_dir() or str(folder) in parts:
        return
    after = next((i + 1 for i, p in enumerate(parts) if p.rstrip("/").endswith(OWNERS)), 0)
    parts.insert(after, str(folder))
    env["PATH"] = os.pathsep.join(parts)
