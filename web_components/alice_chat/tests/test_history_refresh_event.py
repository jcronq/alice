"""``historyRefreshEvent``: which stream events make <alice-chat> refetch
its history. Other dashboard sections' updates must not (each one was a
full-history GET per open console, every SSE tick)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

CASES = {
    "snapshot": ({"type": "snapshot"}, True),
    "chat_section": ({"type": "section.update", "name": "page:chat"}, True),
    "other_section": ({"type": "section.update", "name": "tracked_tasks"}, False),
    "unnamed_section": ({"type": "section.update"}, False),
    "legacy_section_chat": ({"section": "chat"}, True),
    "legacy_page_chat": ({"page": "chat"}, True),
    "draft": ({"type": "chat.draft"}, False),
    "null": (None, False),
}


def test_history_refresh_event(tmp_path):
    script = tmp_path / "t.mjs"
    script.write_text(
        f"import {{historyRefreshEvent}} from {json.dumps((SRC / 'chat-helpers.js').as_uri())};\n"
        f"const cases = {json.dumps({k: v[0] for k, v in CASES.items()})};\n"
        "const out = {};\n"
        "for (const [k, p] of Object.entries(cases)) out[k] = historyRefreshEvent(p);\n"
        "console.log(JSON.stringify(out));\n"
    )
    proc = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    got = json.loads(proc.stdout)
    assert got == {k: v[1] for k, v in CASES.items()}
