"""Private per-turn files for content a child CLI must read from disk.

Turn content (prompts, persona / system-prompt fragments, user messages)
must never ride in a child process's argv or environment: ``ps`` and
``/proc/<pid>/cmdline`` expose argv to anyone who can list processes,
``/proc/<pid>/environ`` exposes env to the same user. Prefer stdin; when
a CLI only takes a file (``pi --append-system-prompt <path>``,
``claude --append-system-prompt-file <path>``), write it here.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
from typing import Iterator, Optional

__all__ = ["PrivatePromptDir", "private_prompt_dir"]


_PROMPT_DIR_PREFIX = "alice-turn-"


class PrivatePromptDir:
    """Per-turn private home for content a child CLI must read from a file.

    ``tempfile.mkdtemp`` creates the dir 0700; files inside are created
    ``O_EXCL`` with mode 0600, so only the daemon user can read them.
    :meth:`cleanup` is idempotent — callers may drop the files as soon
    as the child has read them, and again from the ``finally``.
    """

    def __init__(self) -> None:
        self.path: Optional[str] = None

    def write(self, name: str, text: str) -> str:
        if self.path is None:
            self.path = tempfile.mkdtemp(prefix=_PROMPT_DIR_PREFIX)
        dest = os.path.join(self.path, name)
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        return dest

    def cleanup(self) -> None:
        if self.path is not None:
            shutil.rmtree(self.path, ignore_errors=True)
            self.path = None


@contextlib.contextmanager
def private_prompt_dir() -> Iterator[PrivatePromptDir]:
    d = PrivatePromptDir()
    try:
        yield d
    finally:
        d.cleanup()
