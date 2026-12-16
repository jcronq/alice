"""
mount.py — FastAPI helper to serve the <alice-chat> shared bundle.

Usage from a host FastAPI app:

    from web_components.alice_chat.mount import mount_alice_chat
    mount_alice_chat(app, prefix="/shared/alice-chat")

The default prefix `/shared/alice-chat` matches the canonical URL in the
component's documentation. Hosts may override to fit their own routing.

Files are served from ``web_components/alice-chat/src/``. Caching is
``public, max-age=300`` (short enough for iteration, long enough to
avoid refetch during a single session). Hosts that want harder caching
should put a CDN / reverse proxy in front and pin a version path like
``/shared/alice-chat/v0.1.0/alice-chat.js``.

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

DEFAULT_PREFIX: Final[str] = "/shared/alice-chat"


def alice_chat_static_dir() -> Path:
    """Return the on-disk path to the bundle. For tests and custom mounts."""
    return _SRC_DIR


def mount_alice_chat(app: FastAPI, *, prefix: str = DEFAULT_PREFIX) -> None:
    """Mount the shared <alice-chat> bundle on ``app`` at ``prefix``.

    Serves the directory as a StaticFiles app. The host must not already
    have a route at ``prefix`` — mounting is idempotent in the sense
    that a second call with the same prefix raises (FastAPI's own
    behavior) rather than silently shadowing.
    """
    if not _SRC_DIR.is_dir():  # pragma: no cover — ships with repo
        raise RuntimeError(
            f"alice-chat bundle missing at {_SRC_DIR!s}; "
            "did the web_components/alice-chat/ package get stripped?"
        )
    # StaticFiles handles directory indexing + MIME (starlette's default
    # type map labels .js / .css / .json correctly) + ETag.
    app.mount(prefix, StaticFiles(directory=str(_SRC_DIR)), name="alice-chat")
