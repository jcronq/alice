"""Search the vault on request: what the ``search_notes`` tool runs.

Same index and ranking as the automatic lookup (:mod:`.cue_runner`), but with
words Alice chose, so nothing from the conversation is mixed in. This module
doesn't decide whether there may be a search; :mod:`alice_speaking.tools.search_notes`
does, before it calls in here. Which notes may be shown, ``sight`` says (:mod:`.readers`).

The second folder of notes (:mod:`indexer.folders`: she studies her own memory there) is searched
when she asks for it, or when the first has nothing. The automatic lookup never goes there.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import os
import pathlib
import sqlite3
import time
from dataclasses import dataclass, replace
from typing import Any, Optional

from indexer import folders

from . import cue_runner
from .readers import Sight, closed

log = logging.getLogger(__name__)

#: With the search phrases of an earlier evaluation, 5 results found a useful
#: note for 67% of messages, 3 for 59% and 8 for 70%.
DEFAULT_LIMIT = 5
MAX_LIMIT = 8
_LINES_PER_NOTE = 2
#: Extra candidates, in case some notes were deleted since the index was built.
_SPARE = 4
_TIMEOUT_S = 2.0
#: Say so when the index is older than this. It is normally rebuilt within
#: minutes of a change.
_STALE_AFTER = datetime.timedelta(hours=24)


@dataclass(frozen=True)
class NoteHit:
    slug: str
    title: str
    path: pathlib.Path
    created: str
    updated: str
    lines: list[str]


@dataclass(frozen=True)
class SearchResult:
    #: ``found``, ``nothing`` (searched, no note fits), ``no_words`` (nothing
    #: to search for) or ``unavailable`` (the search didn't run).
    outcome: str
    hits: tuple[NoteHit, ...] = ()
    #: When the index was built, if that was long ago.
    stale_since: str = ""
    #: That some notes may not be shown to whoever reads the answer, for her.
    left_out: str = ""
    #: The hits are from the second folder.
    self_study: bool = False


def index_path(cfg: dict[str, Any], mind_dir: pathlib.Path) -> pathlib.Path:
    raw = cfg.get("db_path") or ""
    return pathlib.Path(raw) if raw else mind_dir / "inner" / "state" / "cortex-index.db"


def _locate(vault: pathlib.Path, rel_paths: list[str]) -> dict[str, pathlib.Path]:
    """Where each indexed note is now. Notes move between folders after the
    index was built; one whose file name is gone altogether is left out."""
    found = {p: vault / p for p in rel_paths if (vault / p).is_file()}
    missing = {os.path.basename(p): p for p in rel_paths if p not in found}
    if missing:
        for folder, dirs, files in os.walk(vault):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for name in missing.keys() & set(files):
                found.setdefault(missing[name], pathlib.Path(folder) / name)
    return found


def _stale_since(conn: sqlite3.Connection) -> str:
    try:
        built = str(conn.execute("SELECT built_at FROM meta").fetchone()[0])
        when = datetime.datetime.fromisoformat(built.replace(" UTC", "").replace("Z", ""))
        if when.tzinfo is None:
            when = when.replace(tzinfo=datetime.timezone.utc)
    except (sqlite3.Error, TypeError, ValueError):
        return ""
    old = datetime.datetime.now(datetime.timezone.utc) - when > _STALE_AFTER
    return when.date().isoformat() if old else ""


def _run(
    words: list[str], cfg: dict[str, Any], limit: int, db: pathlib.Path, vault: pathlib.Path, sight: Sight
) -> SearchResult:
    # ``min_score`` is meant for a whole message. Every word adds to a score, so
    # two or three well chosen ones can't reach it and it has to shrink with them.
    share = min(1.0, len(words) / cue_runner.FULL_SCORE_WORDS)
    candidates = cue_runner._search(
        db,
        words,
        [],
        limit=limit + _SPARE,
        line_cap=_LINES_PER_NOTE,
        min_score=share * float(cfg.get("min_score", cue_runner.MIN_SCORE)),
        sight=sight,
        vault=vault,
    )
    now = _locate(vault, [c.path for c in candidates])
    # One that has moved to another folder was judged by the index: once more, by what it says now.
    candidates = [c for c in candidates if c.path in now and (now[c.path] == vault / c.path or sight.file(now[c.path]))][:limit]
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        hits = []
        for c in candidates:
            row = conn.execute(
                "SELECT created, updated FROM notes WHERE slug = ?", (c.slug,)
            ).fetchone() or ("", "")
            created, updated = (str(d or "")[:10] for d in row)
            lines = [" ".join(line["text"].split()) for line in c.matched_lines]
            hits.append(NoteHit(c.slug, c.title, now[c.path], created, updated, lines))
        stale = _stale_since(conn)
    finally:
        conn.close()
    return SearchResult("found" if hits else "nothing", tuple(hits), stale, sight.left_out())


def _look(
    words: list[str], cfg: dict[str, Any], limit: int, mind_dir: pathlib.Path, sight: Sight, self_study: bool
) -> SearchResult:
    db, vault = index_path(cfg, mind_dir), mind_dir / folders.MAIN
    second, second_db = folders.second_of(vault), folders.second_index(db)
    there = second is not None and second_db.is_file()
    if not (self_study and there):
        first = _run(words, cfg, limit, db, vault, sight)
        if first.hits or not there:
            return first
    found = _run(words, cfg, limit, second_db, second, sight)
    return replace(found, self_study=True) if found.hits or self_study else first


async def search_notes(
    query: str,
    cfg: dict[str, Any],
    *,
    mind_dir: pathlib.Path,
    limit: Optional[int] = None,
    sight: Optional[Sight] = None,
    self_study: bool = False,
) -> SearchResult:
    """Search for ``query``. ``cfg`` is ``speaking.cue_runner``. ``self_study``: only in the second folder;
    without it that one is searched if the first has nothing. Never raises."""
    start = time.monotonic()
    words = cue_runner._tokenize_query(query)[: cue_runner._MAX_QUERY_WORDS]
    limit = DEFAULT_LIMIT if limit is None else max(1, min(MAX_LIMIT, limit))
    if not words:
        result = SearchResult("no_words")
    else:
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(_look, words, cfg, limit, mind_dir, sight or closed(), self_study),
                timeout=_TIMEOUT_S,
            )
        except Exception as exc:  # noqa: BLE001 — no index, a locked or broken one
            log.warning("search_notes failed: %s", type(exc).__name__)
            result = SearchResult("unavailable")
    if cfg.get("observability", True):
        # Counts and note names only, never the words searched for.
        await cue_runner._log_cue_event(
            {
                "schema_version": 2,
                "ts": time.time(),
                "event": "search_notes",
                "outcome": result.outcome,
                "query_tokens": len(words),
                "latency_ms": int((time.monotonic() - start) * 1000),
                "candidates": [{"slug": h.slug} for h in result.hits],
                "self_study": result.self_study,
            }
        )
    return result


__all__ = ["DEFAULT_LIMIT", "MAX_LIMIT", "NoteHit", "SearchResult", "index_path", "search_notes"]
