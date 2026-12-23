"""The live "what is Alice doing" line on the status site.

Speaking writes ``inner/state/activity.json`` next to ``workers.json``;
``web_components/alice_chat/activity_view.py`` decides what a viewer may see.
That module is loaded by path, like ``history_ops``: this container only has
``src/*`` on ``sys.path``.

The status site has one shared key and no sign-in, so its own chat page only
ever gets the generic line. ``GET /api/activity?view=full`` hands the detailed
one to a server that knows who is looking (CozyHem).
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

from status_site.sources import bg_workers

_VIEW: Any = None


def view_module(bundle_dir: Path | None) -> Any:
    """``activity_view``, or ``None`` when the bundle isn't there."""
    global _VIEW
    if _VIEW is None and bundle_dir is not None:
        path = bundle_dir.parent / "activity_view.py"
        spec = importlib.util.spec_from_file_location("alice_chat_activity_view", path)
        if spec is None or spec.loader is None or not path.is_file():
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _VIEW = mod
    return _VIEW


def file_path() -> Path:
    return bg_workers.default_path().with_name("activity.json")
