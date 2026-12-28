"""Go on in one harness with a conversation begun in another.

A reader per harness turns its stored session into one neutral
:class:`~kernels.session_import.conversation.Conversation`, a writer per
harness stores one as a new session of its own. To support another harness, add
a reader to :data:`READERS` and, if conversations should go there, a writer to
:data:`WRITERS`.

========================  =====  =====
harness                   from   to
========================  =====  =====
Claude Code / Agent SDK   yes    yes
pi                        yes    yes
Hermes Agent              yes    no: only its own gateway may write its database, and the
                                 import that offers drops tool calls and results
Codex                     yes    no kernel here runs it
Hermes chat endpoint      stores no sessions
========================  =====  =====

The kernels call :func:`resume_in` with the id they are to resume. By hand:
``bin/session-import``.

A move always makes a new session; no existing one is changed. ``links`` records
the moves, so whichever id is given, the conversation goes on from its newest
state, and going back adds only what is new to a copy of the older session. If
two copies both went on, the one with the later message is taken, the other
stays where it is, and ``session_diverged`` is emitted.

Which sessions an id may name is limited to the working directory of the run
(:meth:`Reader.find`), the same limit the harnesses have. Events and results
carry ids, counts and error types, never text.
"""

from __future__ import annotations

import json
import os
import pathlib
from collections import Counter
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Optional, Union

from .claude_code import ClaudeCodeReader
from .claude_code_writer import ClaudeCodeWriter
from .codex import CodexReader
from .conversation import (
    Conversation,
    Message,
    SessionImportError,
    keep_newest,
    shorten_text,
    steps,
)
from .hermes_agent import HermesAgentReader
from .links import Key, Links, key, locked
from .pi_store import PiStore, session_dir
from .source import Draft, Reader, Source, Writer

__all__ = [
    "READERS",
    "WRITERS",
    "ImportResult",
    "SessionImportError",
    "can_resume",
    "import_path",
    "import_session",
    "resume_in",
    "session_dir",
]

READERS: dict[str, Reader] = {
    r.harness: r for r in (ClaudeCodeReader(), PiStore(), HermesAgentReader(), CodexReader())
}
WRITERS: dict[str, Writer] = {w.harness: w for w in (ClaudeCodeWriter(), PiStore())}

_NAMES = {"claude-code": "Claude Code", "codex": "Codex", "hermes-agent": "Hermes Agent", "pi": "pi"}

Directory = Optional[Union[os.PathLike[str], str]]


@dataclass(frozen=True)
class ImportResult:
    harness: str
    session_id: str  # to resume in ``harness``
    status: str  # "copied", or "current": there was nothing to copy
    source_harness: str = ""
    source_session_id: str = ""
    # The older session whose entries the copy starts with, if there is one
    continues: str = ""
    messages: int = 0  # written, not counting that session's own
    left_out: dict[str, int] = field(default_factory=dict)
    # Other copies that also went on: "<harness>:<id>"
    diverged: list[str] = field(default_factory=list)


def can_resume(harness: str, session_id: str, cwd: Directory) -> bool:
    """Is there such a session for this directory, here or to be brought over?"""
    try:
        return _find_any(session_id, _directory(cwd), harness) is not None
    except Exception:  # noqa: BLE001 — a question, asked at startup
        return False


def resume_in(
    harness: str,
    session_id: str,
    *,
    cwd: Directory,
    model: str,
    emit: Callable[..., Any],
) -> Optional[str]:
    """The id to resume in ``harness`` for ``session_id``: the same one, or that
    of a copy. None when there is nothing to go on with (or it failed, with an
    event); the caller then does what it does with an unknown id. Never raises."""
    try:
        result = import_session(session_id, to=harness, cwd=cwd, model=model)
    except Exception as exc:  # noqa: BLE001 — a turn must not fail over this
        emit(
            "session_import_failed",
            session_id=session_id,
            target_harness=harness,
            error=type(exc).__name__,
            # Only our own words: other messages can quote the session.
            reason=str(exc) if isinstance(exc, SessionImportError) else "",
        )
        return None
    if result is None:
        return None
    if result.diverged:
        emit(
            "session_diverged",
            session_id=session_id,
            continued=f"{result.source_harness}:{result.source_session_id}",
            kept=result.diverged,
        )
    if result.status == "copied":
        emit(
            "session_imported",
            session_id=result.session_id,
            target_harness=harness,
            source_harness=result.source_harness,
            source_session_id=result.source_session_id,
            continues=result.continues,
            messages=result.messages,
            left_out=result.left_out,
        )
    return result.session_id


def import_session(
    session_id: str, *, to: str, cwd: Directory, model: str = ""
) -> Optional[ImportResult]:
    """Import by id. None when no harness has the session for ``cwd``."""
    where = _directory(cwd)
    links = Links(session_dir())
    start = _find_any(session_id, where, to)
    if start is None:
        # Gone from its store, but maybe a copy is left.
        named = next((k for k in ((h, session_id) for h in READERS) if links.known(k)), None)
        if named is None:
            return None
    else:
        named = key(start)
        if start.harness == to and _is_newest(links, named, where):
            return ImportResult(to, session_id, "current", to, session_id)
    with locked(session_dir()):
        return _move(Links(session_dir()), named, to, where, model)


def import_path(
    path: Union[os.PathLike[str], str],
    *,
    to: str,
    session_id: str = "",
    cwd: Directory = None,
    model: str = "",
) -> ImportResult:
    """Import a file somebody named. It goes on in its own working directory
    unless ``cwd`` says otherwise. The move is not recorded: the file need not
    be where its harness keeps sessions."""
    path = pathlib.Path(path)
    for reader in READERS.values():
        source = reader.at_path(path, session_id)
        if source is not None:
            conv = reader.read(source)
            where = _directory(cwd) if cwd else conv.cwd
            return _copy(conv, source, _writer(to), where, model, after=None)[1]
    raise SessionImportError("not a session file of a harness we know")


def _writer(harness: str) -> Writer:
    if harness not in WRITERS:
        raise SessionImportError(f"conversations cannot be moved to {_NAMES.get(harness, harness)}")
    return WRITERS[harness]


def _directory(cwd: Directory) -> str:
    return os.path.abspath(cwd) if cwd else os.getcwd()


def _find_any(session_id: str, cwd: str, first: str) -> Optional[Source]:
    for reader in sorted(READERS.values(), key=lambda r: r.harness != first):
        source = reader.find(session_id, cwd)
        if source is not None:
            return source
    return None


def _find(node: Key, cwd: str) -> Optional[Source]:
    return READERS[node[0]].find(node[1], cwd) if node[0] in READERS else None


def _is_newest(links: Links, node: Key, cwd: str) -> bool:
    """The quick answer, given before every turn: no session is read."""
    family = links.family(node)
    if len(family) == 1:
        return True
    if node not in links.newest(node):
        return False
    others = ((_find(n, cwd), n) for n in family if n != node)
    return all(s is None or s.fingerprint == links.known(n) for s, n in others)


def _move(links: Links, named: Key, to: str, cwd: str, model: str) -> ImportResult:
    stored = {n: s for n in links.family(named) if (s := _find(n, cwd)) is not None}
    if not stored:
        raise SessionImportError("the session and all its copies are gone")
    # The copies that went on since they were last accounted for.
    ahead: dict[Key, int] = {}
    for node, source in stored.items():
        known = links.known(node)
        if known is None or known == source.fingerprint:
            continue
        conv, fresh = _since(source, known)
        if fresh:
            ahead[node] = max(m.at for m in fresh)
        elif node not in links.newest(named):
            links.add_seen(source, newest=False)
    diverged: list[str] = []
    if ahead:
        winner = max(ahead, key=lambda n: ahead[n])
        for node in ahead:
            if node != winner:
                diverged.append(":".join(node))
                links.add_seen(stored[node], newest=False)
    else:
        alike = [n for n in links.newest(named) if n in stored] or [named]
        winner = next((n for n in alike if n[0] == to), alike[-1])
        if winner not in stored:
            raise SessionImportError("the newest copy of this session is gone")
    source = stored[winner]
    if winner[0] == to:
        if ahead and links.newest(winner) != (winner,):
            links.add_seen(source, newest=True)
        return ImportResult(to, winner[1], "current", *winner, diverged=diverged)

    writer = _writer(to)
    conv, after = READERS[winner[0]].read(source), None
    if winner in links.made_from:
        # Going back: put what is new behind the session it came from.
        parent, parent_state, own_state = links.made_from[winner]
        if parent[0] == to and parent in stored:
            _, fresh = _since(source, own_state)
            if len(fresh) < len(conv.messages) or not fresh:
                after = replace(stored[parent], fingerprint=parent_state)
                conv = replace(conv, messages=fresh, summary="", summary_id="")
    copy, result = _copy(conv, source, writer, cwd, model, after)
    links.add_copy(copy, source)
    return replace(result, diverged=diverged)


def _since(source: Source, state: str) -> tuple[Conversation, list[Message]]:
    """The session now, and its messages that are newer than ``state``. All of
    them, if a compaction has replaced what was there."""
    reader = READERS[source.harness]
    now, then = reader.read(source), reader.read(replace(source, fingerprint=state))
    if not then.messages:
        return now, now.messages
    last = then.messages[-1].id
    place = next((i for i, m in enumerate(now.messages) if m.id == last), -1)
    return now, now.messages[place + 1 :]


def _copy(
    conv: Conversation, source: Source, writer: Writer, cwd: str, model: str, after: Optional[Source]
) -> tuple[Source, ImportResult]:
    left_out: Counter[str] = Counter(conv.left_out)
    window = _context_window(writer.harness, model)
    # Half the window: the rest is for the system prompt, tools, the turn itself
    # and the error of a rough count. pi compacts at window - 16k.
    budget = max(window // 4, min(window // 2, window - 32_000))
    summary = conv.summary.strip()
    if len(summary) > budget * 2:  # more than half of it
        summary = shorten_text(summary, budget * 2)
        left_out["shortened_summaries"] += 1
    all_steps = steps(conv.messages, left_out)
    kept = keep_newest(all_steps, budget - len(summary) // 4, left_out)
    missing = sum(map(len, all_steps)) - sum(map(len, kept))
    if missing:
        # So the model knows that its memory has a gap.
        note = (
            f"[This conversation was carried over from {_NAMES[conv.harness]}. {missing} older messages"
            f"{' after this summary' if summary else ''} did not fit and were left out.]"
        )
        summary = f"{summary}\n\n{note}" if summary else note
    copy = writer.write(Draft(conv.harness, cwd, summary, kept, after))
    return copy, ImportResult(
        harness=writer.harness,
        session_id=copy.session_id,
        status="copied",
        source_harness=source.harness,
        source_session_id=source.session_id,
        continues=after.session_id if after else "",
        messages=sum(map(len, kept)),
        left_out={k: v for k, v in sorted(left_out.items()) if v},
    )


def _context_window(harness: str, model: str) -> int:
    if harness == "claude-code":
        return 200_000  # also for models that take more: a move should not cost a fortune
    # What pi's model registry says about ``provider/model``.
    provider, _, name = model.partition("/")
    home = os.environ.get("PI_CODING_AGENT_DIR")
    path = (pathlib.Path(home) if home else pathlib.Path.home() / ".pi" / "agent") / "models.json"
    try:
        for entry in json.loads(path.read_text())["providers"][provider]["models"]:
            if entry["id"] == name:
                return int(entry["contextWindow"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return 128_000  # pi's own assumption when it isn't told
