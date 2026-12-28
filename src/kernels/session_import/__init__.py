"""Go on under pi with a conversation begun on another harness.

Each source harness has a reader that turns its stored session into one neutral
:class:`~kernels.session_import.conversation.Conversation`; ``pi_writer`` turns
that into a pi session. To support another harness, write a reader (see
:class:`~kernels.session_import.source.Reader`) and add it to :data:`READERS`.

:class:`kernels.pi.PiKernel` calls :func:`import_for_resume` when it is to
resume an id pi has no session for. By hand: ``bin/pi-import-session``.

The source is only ever read. Which sessions an id may name is limited to the
working directory of the run (:meth:`Reader.find`), the same limit the source
harness has. Events and results carry ids, counts and error types, never text.
"""

from __future__ import annotations

import json
import os
import pathlib
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from . import pi_writer
from .claude_code import ClaudeCodeReader
from .codex import CodexReader
from .conversation import SessionImportError
from .hermes_agent import HermesAgentReader
from .source import Reader, Source, same_dir

__all__ = [
    "READERS",
    "ImportResult",
    "SessionImportError",
    "can_import",
    "import_for_resume",
    "import_path",
    "import_session",
]

READERS: tuple[Reader, ...] = (ClaudeCodeReader(), HermesAgentReader(), CodexReader())

# pi's own assumption for a model whose size it isn't told.
_DEFAULT_CONTEXT = 128_000


@dataclass(frozen=True)
class ImportResult:
    pi_session_id: str
    harness: str
    source_session_id: str
    # "new"; "current" (nothing to do); "rewritten", "continued" or "kept"
    # when the source had changed (see pi_writer)
    status: str
    messages: int = 0
    left_out: dict[str, int] = field(default_factory=dict)


def _find(session_id: str, cwd: str) -> Optional[tuple[Reader, Source]]:
    for reader in READERS:
        source = reader.find(session_id, cwd)
        if source is not None:
            return reader, source
    return None


def can_import(session_id: str, cwd: Optional[os.PathLike[str] | str]) -> bool:
    """Does another harness have this session, for this working directory?"""
    try:
        return _find(session_id, _directory(cwd)) is not None
    except Exception:  # noqa: BLE001 — a question, asked at startup
        return False


def import_session(
    session_id: str,
    *,
    cwd: Optional[os.PathLike[str] | str],
    session_dir: os.PathLike[str] | str,
    model: str = "",
) -> Optional[ImportResult]:
    """Import by id. None when no harness has the session for ``cwd``."""
    where = _directory(cwd)
    found = _find(session_id, where)
    if found is None:
        return _earlier_import(session_id, where, pathlib.Path(session_dir))
    return _import(*found, cwd=where, session_dir=session_dir, model=model)


def import_path(
    path: os.PathLike[str] | str,
    *,
    session_id: str = "",
    cwd: Optional[os.PathLike[str] | str] = None,
    session_dir: os.PathLike[str] | str,
    model: str = "",
) -> ImportResult:
    """Import a file somebody named. It goes on in its own working directory
    unless ``cwd`` says otherwise."""
    path = pathlib.Path(path)
    for reader in READERS:
        source = reader.at_path(path, session_id)
        if source is not None:
            return _import(
                reader, source, cwd=_directory(cwd) if cwd else "", session_dir=session_dir, model=model
            )
    raise SessionImportError("not a session file of a harness we know")


def import_for_resume(
    session_id: str,
    *,
    cwd: Optional[os.PathLike[str] | str],
    session_dir: os.PathLike[str] | str,
    model: str,
    emit: Callable[..., Any],
) -> Optional[str]:
    """The pi session id to resume instead of ``session_id``, or None: then
    the caller starts fresh, as it did before there were imports. Never raises."""
    try:
        result = import_session(session_id, cwd=cwd, session_dir=session_dir, model=model)
    except Exception as exc:  # noqa: BLE001 — a turn must not fail over this
        emit(
            "pi_session_import_failed",
            session_id=session_id,
            error=type(exc).__name__,
            # Only our own words: other messages can quote the session.
            reason=str(exc) if isinstance(exc, SessionImportError) else "",
        )
        return None
    if result is None:
        return None
    emit(
        "pi_session_imported",
        session_id=result.pi_session_id,
        source_harness=result.harness,
        source_session_id=result.source_session_id,
        status=result.status,
        messages=result.messages,
        left_out=result.left_out,
    )
    return result.pi_session_id


def _directory(cwd: Optional[os.PathLike[str] | str]) -> str:
    return os.path.abspath(cwd) if cwd else os.getcwd()


def _earlier_import(session_id: str, cwd: str, session_dir: pathlib.Path) -> Optional[ImportResult]:
    """The source is gone, but it was imported before."""
    for reader in READERS:
        pi_id = pi_writer.pi_session_id(reader.harness, session_id)
        path = pi_writer.session_file(session_dir, pi_id)
        if path and same_dir(str(pi_writer.imported_header(path).get("cwd") or ""), cwd):
            return ImportResult(pi_id, reader.harness, session_id, "current")
    return None


def _import(
    reader: Reader, source: Source, *, cwd: str, session_dir: os.PathLike[str] | str, model: str
) -> ImportResult:
    directory = pathlib.Path(session_dir)
    directory.mkdir(parents=True, exist_ok=True)
    pi_id = pi_writer.pi_session_id(source.harness, source.session_id)
    with pi_writer.locked(directory):
        path = pi_writer.session_file(directory, pi_id)
        if path is not None and pi_writer.is_current(path, source):
            return ImportResult(pi_id, source.harness, source.session_id, "current")
        conv = reader.read(source)
        window = _context_window(model)
        # Half the window: the rest is for the system prompt, tools, the turn
        # itself and the error of a rough count. pi compacts at window - 16k.
        budget = max(window // 4, min(window // 2, window - 32_000))
        status, messages = pi_writer.write(conv, source, directory, cwd or conv.cwd, budget)
    left_out = {k: v for k, v in sorted(conv.left_out.items()) if v}
    return ImportResult(pi_id, source.harness, source.session_id, status, messages, left_out)


def _context_window(model: str) -> int:
    """What pi's model registry says about ``provider/model``."""
    provider, _, name = model.partition("/")
    home = os.environ.get("PI_CODING_AGENT_DIR")
    path = (pathlib.Path(home) if home else pathlib.Path.home() / ".pi" / "agent") / "models.json"
    try:
        for entry in json.loads(path.read_text())["providers"][provider]["models"]:
            if entry["id"] == name:
                return int(entry["contextWindow"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return _DEFAULT_CONTEXT
