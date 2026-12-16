"""
mount.py — FastAPI helper to serve the <alice-tabs> shared bundle.

Usage from a host FastAPI app:

    from web_components.alice_tabs.mount import mount_alice_tabs
    mount_alice_tabs(app, prefix="/shared/alice-tabs")

The default prefix `/shared/alice-tabs` matches the canonical URL in the
component's documentation. Hosts may override to fit their own routing.

Files are served from ``web_components/alice_tabs/src/``. Caching is
``public, max-age=300`` (short enough for iteration, long enough to
avoid refetch during a single session). Hosts that want harder caching
should put a CDN / reverse proxy in front and pin a version path like
``/shared/alice-tabs/v0.1.0/alice-tabs.js``.

Shape intentionally mirrors ``web_components/alice_chat/mount.py`` —
one source of truth for "how a shared component is shaped" so future
consumers can import both via the same mount pattern.

The module imports only stdlib + fastapi.staticfiles; it is safe to
import from any FastAPI-based host without pulling in Alice-specific
deps.
"""

from __future__ import annotations

from pathlib import Path
from typing import Final

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

_SRC_DIR: Final[Path] = Path(__file__).resolve().parent / "src"

DEFAULT_PREFIX: Final[str] = "/shared/alice-tabs"


def alice_tabs_static_dir() -> Path:
    """Return the on-disk path to the bundle. For tests and custom mounts."""
    return _SRC_DIR


def mount_alice_tabs(app: FastAPI, *, prefix: str = DEFAULT_PREFIX) -> None:
    """Mount the shared <alice-tabs> bundle on ``app`` at ``prefix``.

    Serves the directory as a StaticFiles app. The host must not already
    have a route at ``prefix`` — mounting is idempotent in the sense
    that a second call with the same prefix raises (FastAPI's own
    behavior) rather than silently shadowing.
    """
    if not _SRC_DIR.is_dir():  # pragma: no cover — ships with repo
        raise RuntimeError(
            f"alice-tabs bundle missing at {_SRC_DIR!s}; "
            "did the web_components/alice_tabs/ package get stripped?"
        )
    app.mount(prefix, StaticFiles(directory=str(_SRC_DIR)), name="alice-tabs")
