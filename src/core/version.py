"""The version of Alice that is running. The ``VERSION`` file at the top of
the repo is the one source of truth; ``bin/alice-release`` changes it."""

from __future__ import annotations

from pathlib import Path


def version() -> str:
    """E.g. ``0.43.0``, or ``unknown`` when run outside a checkout."""
    try:
        return (Path(__file__).resolve().parents[2] / "VERSION").read_text().strip()
    except OSError:
        return "unknown"
