"""Search the vault by meaning, to go with the word search in :mod:`.cue_runner`.

The vectors are made by ``indexer.vectors``; this side keeps them in memory
and compares each message with them. It is optional and never waited for:
:func:`search` answers within :data:`BUDGET_S` or gives ``None``, and the
lookup then uses word search alone. That covers a missing install, a missing
or old index, a model that is still loading, and a busy machine.
"""

from __future__ import annotations

import asyncio
import logging
import pathlib
import sqlite3
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Optional

from indexer import vectors
from indexer.build_index import _parse_built_at

log = logging.getLogger(__name__)

#: Longest a reply may wait for this. It normally takes about 20 ms;
#: the first message after an update takes about 100 ms more.
BUDGET_S = 0.25
#: Vectors this far behind the word index mean the updates have stopped.
MAX_LAG_S = 86_400
#: Wait this long before loading again after a failure.
_RETRY_S = 600
#: Notes returned per search.
LIMIT = 30
_QUERY_CHARS = 2000


@dataclass(frozen=True)
class Hit:
    """A note close in meaning to the message."""

    path: str
    #: How far this note's similarity stands out from the whole vault's, in
    #: standard deviations. Unlike the raw similarity, this doesn't depend on
    #: the model's scale.
    strength: float
    #: Which of the note's passages matched.
    passage: int


class SemanticIndex:
    """The model and vectors for one word index. One thread does all work."""

    def __init__(self, db_path: pathlib.Path) -> None:
        self._db = db_path
        self._home = vectors.semantic_dir(db_path)
        self._worker = ThreadPoolExecutor(1, thread_name_prefix="cue-semantic")
        self._running: Optional[Future] = None
        self._embedder: Any = None
        self._synced_at: Optional[float] = None
        self._paths: list[str] = []
        self._parts: dict[str, Any] = {}
        self._starts: Any = None
        self._matrix: Any = None
        self._retry_at = 0.0

    async def search(self, text: str) -> tuple[Optional[list[Hit]], str]:
        """``(hits, "ok")``, or ``(None, why not)``. Never raises."""
        if self._running is not None and not self._running.done():
            return None, "busy"
        if time.monotonic() < self._retry_at:
            return None, "unavailable"
        try:
            self._running = self._worker.submit(self._search, text)
            # A late search is left to finish: the first one loads the model,
            # and the next message benefits.
            return await asyncio.wait_for(
                asyncio.shield(asyncio.wrap_future(self._running)), BUDGET_S
            )
        except asyncio.TimeoutError:
            return None, "slow"
        except Exception:  # noqa: BLE001
            log.debug("meaning search failed", exc_info=True)
            return None, "error"

    # Everything below runs in the worker thread.

    def _search(self, text: str) -> tuple[Optional[list[Hit]], str]:
        try:
            if not self._refresh():
                return None, "stale"
            return self._nearest(self._embedder.query(text[:_QUERY_CHARS])), "ok"
        except Exception as exc:  # noqa: BLE001 - not set up, or damaged files
            self._retry_at = time.monotonic() + _RETRY_S
            self._embedder = self._matrix = self._synced_at = None
            self._parts = {}
            log.warning("meaning search is unavailable: %r", exc)
            return None, "unavailable"

    def _refresh(self) -> bool:
        """Load what changed since last time. False when it is too old."""
        path = self._home / "vectors.db"
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1)
        try:
            conn.execute("BEGIN")  # one consistent view
            version, built_at, synced_at = conn.execute(
                "SELECT version, index_built_at, synced_at FROM meta"
            ).fetchone()
            if version != vectors.VERSION:
                return False
            if self._lag(built_at) > MAX_LAG_S:
                return False
            if self._embedder is None:
                self._embedder = vectors.Embedder(self._home)
            if synced_at != self._synced_at:
                self._load(conn)
                self._synced_at = synced_at
            return True
        finally:
            conn.close()

    def _lag(self, vectors_from: str) -> float:
        index = sqlite3.connect(f"file:{self._db}?mode=ro", uri=True, timeout=1)
        try:
            built = _parse_built_at(
                index.execute("SELECT built_at FROM meta").fetchone()[0]
            )
        finally:
            index.close()
        covered = _parse_built_at(vectors_from)
        if built is None or covered is None:
            return float("inf")
        return built - covered

    def _load(self, conn: sqlite3.Connection) -> None:
        """Bring the matrix up to date, reading only notes that changed.

        This runs while a message waits, usually after a few edits, so it
        must not read everything again each time.
        """
        import numpy as np  # Embedder has put it on the path

        wanted = conn.execute("SELECT path, key FROM notes").fetchall()
        parts = {key: self._parts[key] for _, key in wanted if key in self._parts}
        missing = [key for key in {key for _, key in wanted} if key not in parts]
        for i in range(0, len(missing), 500):
            some = missing[i : i + 500]
            marks = ",".join("?" * len(some))
            for key, data in conn.execute(
                f"SELECT key, data FROM vectors WHERE key IN ({marks})", some
            ):
                part = np.frombuffer(data, np.float16).reshape(-1, vectors.DIM)
                parts[key] = part.astype(np.float32)
        wanted = [(path, key) for path, key in wanted if key in parts]
        sizes = [len(parts[key]) for _, key in wanted]
        ends = np.cumsum(sizes, dtype=np.int64)
        self._paths = [path for path, _ in wanted]
        self._starts = ends - sizes
        self._matrix = (
            np.concatenate([parts[key] for _, key in wanted]) if wanted else None
        )
        # Views, so the vectors are held only once.
        self._parts = {
            key: self._matrix[start:end]
            for (_, key), start, end in zip(wanted, self._starts, ends)
        }

    def _nearest(self, query: Any) -> list[Hit]:
        import numpy as np

        if len(self._paths) < 2:
            return []
        similarity = self._matrix @ query
        # A note is as close as its closest passage.
        best = np.maximum.reduceat(similarity, self._starts)
        strength = (best - best.mean()) / (best.std() or 1.0)
        ends = np.append(self._starts[1:], len(similarity))
        return [
            Hit(
                self._paths[i],
                float(strength[i]),
                int(np.argmax(similarity[self._starts[i] : ends[i]])),
            )
            for i in np.argsort(-best)[:LIMIT]
        ]


_indexes: dict[pathlib.Path, SemanticIndex] = {}


async def search(db_path: pathlib.Path, text: str) -> tuple[Optional[list[Hit]], str]:
    """Notes closest in meaning to ``text``, best first, and a status word."""
    index = _indexes.get(db_path)
    if index is None:
        index = _indexes[db_path] = SemanticIndex(db_path)
    return await index.search(text)
