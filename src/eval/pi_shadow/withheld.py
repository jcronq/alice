"""What the shadow may never open, by name. Standard library only:
:mod:`.shell_box` loads it by path."""

from __future__ import annotations

import re

# Also Claude Code's own sessions: the real answer to this turn is in there.
_PRIVATE = re.compile(
    r"/(?:\.alice-secrets|\.ssh|\.gnupg|\.claude/projects|\.codex|\.pi|private[^/]*)(?:/|$)"
    r"|/[^/]*(?:credential|secret|token|password)[^/]*(?<!\.md)(?<!\.py)$"
    r"|/[^/]*(?:\.env|\.pem|[._-]key)(?:\.[^/.]*)?$",
    re.I,
)
_NOT_FILES = ("/proc", "/sys", "/dev", "/run")


def within(full: str, places: "tuple[str, ...] | list[str]") -> bool:
    return any(full == p or full.startswith(f"{p.rstrip('/')}/") for p in places)


def withheld(full: str) -> bool:
    """``full`` is absolute, and its links have been followed."""
    return within(full, _NOT_FILES) or bool(_PRIVATE.search(full))
