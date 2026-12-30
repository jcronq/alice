"""The file tools of a boxed turn. They never run in the harness, which can open more than the turn may: a program in the inner box opens
the file, so it is the kernel that decides, and a link put there in between leads nowhere.

``Read`` gets a copy that only the daemon and the harness can reach. The others are done here, and what came of it is their result.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import uuid
from typing import Any, Mapping, Optional

from .box import HERE, Turn

_PROGRAM = ["/usr/bin/python3", "-IB", str(HERE / "box_files.py")]
MAX_READ = 50 << 20
READS, DOES = ("Read",), ("Write", "Edit", "MultiEdit", "Grep", "Glob", "LS")
_KEYS = ("file_path", "path", "notebook_path")
#: A file the harness itself has written: the rest of a long output.
_ITS_OWN = re.compile(r"(?:tool-results/[\w.-]+|pi-bash-[\w-]+\.log)$")


class Files:
    """``moved``: folders that are somewhere else in the box: the vault is a view there, and the harness's own folder, by which Claude Code
    completes a short name before anybody is asked, is the work folder. ``sent``: files that came with their messages, and
    where their copies are."""

    def __init__(self, turn: Turn, *, moved: Mapping[str, str], sent: Mapping[str, str], harness_writes: tuple[str, ...] = (),
                 pi: bool = False, session: str = "") -> None:
        self._turn, self._moved, self._sent, self._harness_writes = turn, dict(moved), sent, harness_writes
        #: Of this session, or one that begins now: a turn of the owner's may be running beside it in another.
        self._session = session
        self._there_before = {str(f) for d in harness_writes for f in pathlib.Path(d).rglob("*") if _ITS_OWN.search(str(f))}
        self._sessions_before = {f.name for d in harness_writes for f in pathlib.Path(d).glob("*") if f.is_dir()}
        self._n, self._pi = 0, pi

    def _path(self, raw: Any) -> str:
        """As it is called in the box. Decides nothing: whatever comes out, the box opens it or not."""
        if not isinstance(raw, str) or not raw.strip():
            return str(self._turn.work)
        raw = raw.strip().removeprefix("file://")
        if raw in self._sent:
            return self._sent[raw]
        raw = str(self._turn.place.home) + raw[1:] if raw == "~" or raw.startswith("~/") else os.path.normpath(os.path.join(self._turn.work, raw))
        for old, new in self._moved.items():
            if (raw == old or raw.startswith(old + "/")) and not raw.startswith(f"{old}/.claude/"):
                return new + raw[len(old):]
        return raw

    def _from_the_harness(self, path: str) -> Optional[pathlib.Path]:
        """The rest of a long output of this very turn. Nothing in the box can write in those folders."""
        if not _ITS_OWN.search(path) or path in self._there_before or os.path.islink(path) or not os.path.isfile(path):
            return None
        if "/tool-results/" in path:
            of = path.split("/tool-results/")[0].rsplit("/", 1)[-1]
            if of != self._session if self._session else of in self._sessions_before:
                return None
        real = os.path.realpath(path)
        return pathlib.Path(real) if any(real.startswith(os.path.realpath(d) + "/") for d in self._harness_writes) else None

    async def _in_box(self, what: str, stdin: bytes = b"", **given: Any) -> tuple[bool, bytes]:
        code, out, err = await self._turn.run(*_PROGRAM, json.dumps({"do": what, **given}), stdin=stdin, most=MAX_READ + 1)
        return code == 0, out if code == 0 else (err.strip().rsplit("\n", 1)[-1] or f"it ended with {code}").encode()

    async def read(self, given: dict[str, Any]) -> tuple[Optional[dict[str, Any]], str]:
        """The input for the harness's own ``Read``, or why there is nothing to read."""
        path = self._path(next((given[k] for k in _KEYS if given.get(k)), None))
        if (own := self._from_the_harness(path)) is not None:
            data = own.read_bytes()[:MAX_READ + 1]
        else:
            ok, data = await self._in_box("read", path=path, most=MAX_READ)
            if not ok:
                return None, f"{path}: {data.decode('utf-8', 'replace')}"
        self._n += 1
        copy = self._turn.place.seen / self._turn.folder.name / f"{self._n}-{uuid.uuid4().hex[:6]}" / (os.path.basename(path)[:100] or "file")
        copy.parent.mkdir(parents=True, mode=0o700)
        copy.write_bytes(data)
        return {**given, **{k: str(copy) for k in _KEYS if k in given}, "file_path": str(copy)}, ""

    async def do(self, tool: str, given: dict[str, Any]) -> tuple[bool, str]:
        path = self._path(next((given[k] for k in _KEYS if given.get(k)), None))
        if tool == "Write":
            ok, out = await self._in_box("write", str(given.get("content") or "").encode(), path=path)
        elif tool in ("Edit", "MultiEdit"):
            edits = given.get("edits") if isinstance(given.get("edits"), list) else [given]
            pairs = [[str(e.get("old_string", e.get("oldText")) or ""), str(e.get("new_string", e.get("newText")) or ""), bool(e.get("replace_all"))]
                     for e in edits if isinstance(e, dict)]
            ok, out = await self._in_box("edit", json.dumps(pairs).encode(), path=path)
        else:
            if self._pi and tool == "Grep":
                given = {"output_mode": "content", **given}
            what = {"Grep": "grep", "Glob": "glob", "LS": "list"}[tool]
            ok, out = await self._in_box(what, path=path, **{k: v for k, v in given.items() if k not in _KEYS and isinstance(v, (str, int, bool, float))})
        return ok, out.decode("utf-8", "replace")

    def over(self) -> None:
        shutil.rmtree(self._turn.place.seen / self._turn.folder.name, ignore_errors=True)


__all__ = ["DOES", "Files", "MAX_READ", "READS"]
