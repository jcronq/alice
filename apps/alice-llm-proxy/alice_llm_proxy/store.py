"""SQLite request log.

Two files on purpose:
  meta.db   — one row per request, METADATA ONLY (ids, times, token
              counts, slot, status). The console / metadata APIs read only
              this file.
  bodies.db — full request + response bodies, read only by the
              authenticated /requests/<id> viewer.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

META_COLUMNS = (
    "request_id",
    "endpoint",
    "client_ip",
    "client_name",
    "alias",
    "backend",
    "backend_port",
    "slot",
    "affinity",
    "stream",
    "start_ts",
    "dispatch_ts",
    "first_token_ts",
    "end_ts",
    "prompt_tokens",
    "completion_tokens",
    "cached_tokens",
    "status",
    "http_status",
    "error",
    "request_bytes",
    "response_bytes",
)

_META_SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    request_id TEXT PRIMARY KEY,
    endpoint TEXT,
    client_ip TEXT,
    client_name TEXT,
    alias TEXT,
    backend TEXT,
    backend_port INTEGER,
    slot INTEGER,
    affinity TEXT,
    stream INTEGER,
    start_ts REAL NOT NULL,
    dispatch_ts REAL,
    first_token_ts REAL,
    end_ts REAL,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    cached_tokens INTEGER,
    status TEXT NOT NULL,
    http_status INTEGER,
    error TEXT,
    request_bytes INTEGER,
    response_bytes INTEGER
);
CREATE INDEX IF NOT EXISTS requests_start ON requests(start_ts);
"""

_BODY_SCHEMA = """
CREATE TABLE IF NOT EXISTS bodies (
    request_id TEXT PRIMARY KEY,
    created_ts REAL NOT NULL,
    request_body BLOB,
    response_body BLOB,
    response_is_stream INTEGER
);
CREATE INDEX IF NOT EXISTS bodies_created ON bodies(created_ts);
"""


def _connect(path: Path, schema: str) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(schema)
    return conn


class Store:
    def __init__(self, data_dir: Path):
        data_dir = Path(data_dir)
        data_dir.mkdir(parents=True, exist_ok=True)
        try:
            data_dir.chmod(0o700)
        except OSError:
            pass
        self._meta = _connect(data_dir / "meta.db", _META_SCHEMA)
        self._bodies = _connect(data_dir / "bodies.db", _BODY_SCHEMA)
        for f in ("meta.db", "bodies.db"):
            try:
                (data_dir / f).chmod(0o600)
            except OSError:
                pass
        self._lock = threading.Lock()
        self._block = threading.Lock()

    # ---- metadata ----
    def insert(self, row: dict[str, Any]) -> None:
        cols = [c for c in META_COLUMNS if c in row]
        sql = f"INSERT INTO requests ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})"
        with self._lock:
            self._meta.execute(sql, [row[c] for c in cols])

    def update(self, request_id: str, **fields: Any) -> None:
        cols = [c for c in fields if c in META_COLUMNS and c != "request_id"]
        if not cols:
            return
        sql = (
            f"UPDATE requests SET {','.join(f'{c}=?' for c in cols)} WHERE request_id=?"
        )
        with self._lock:
            self._meta.execute(sql, [fields[c] for c in cols] + [request_id])

    def get(self, request_id: str) -> dict[str, Any] | None:
        with self._lock:
            cur = self._meta.execute(
                f"SELECT {','.join(META_COLUMNS)} FROM requests WHERE request_id=?",
                (request_id,),
            )
            r = cur.fetchone()
        return dict(zip(META_COLUMNS, r)) if r else None

    def recent(
        self, limit: int = 50, since: float | None = None
    ) -> list[dict[str, Any]]:
        q = f"SELECT {','.join(META_COLUMNS)} FROM requests"
        args: list[Any] = []
        if since is not None:
            q += " WHERE start_ts >= ?"
            args.append(since)
        q += " ORDER BY start_ts DESC LIMIT ?"
        args.append(int(limit))
        with self._lock:
            rows = self._meta.execute(q, args).fetchall()
        return [dict(zip(META_COLUMNS, r)) for r in rows]

    def mark_orphans(self) -> int:
        """Rows left in_flight by a crash/restart → 'interrupted'."""
        with self._lock:
            cur = self._meta.execute(
                "UPDATE requests SET status='interrupted', end_ts=COALESCE(end_ts, ?) WHERE status IN ('in_flight','queued')",
                (time.time(),),
            )
            return cur.rowcount

    # ---- bodies (viewer only) ----
    def put_request_body(self, request_id: str, body: bytes) -> None:
        with self._block:
            self._bodies.execute(
                "INSERT OR REPLACE INTO bodies (request_id, created_ts, request_body) VALUES (?,?,?)",
                (request_id, time.time(), body),
            )

    def put_response_body(self, request_id: str, body: bytes, is_stream: bool) -> None:
        with self._block:
            self._bodies.execute(
                "UPDATE bodies SET response_body=?, response_is_stream=? WHERE request_id=?",
                (body, 1 if is_stream else 0, request_id),
            )

    def get_bodies(self, request_id: str) -> dict[str, Any] | None:
        with self._block:
            r = self._bodies.execute(
                "SELECT request_body, response_body, response_is_stream FROM bodies WHERE request_id=?",
                (request_id,),
            ).fetchone()
        if not r:
            return None
        return {
            "request_body": r[0],
            "response_body": r[1],
            "response_is_stream": bool(r[2]),
        }

    # ---- retention ----
    def prune(self, bodies_days: float, metadata_days: float) -> None:
        now = time.time()
        with self._block:
            self._bodies.execute(
                "DELETE FROM bodies WHERE created_ts < ?", (now - bodies_days * 86400,)
            )
        with self._lock:
            self._meta.execute(
                "DELETE FROM requests WHERE start_ts < ?",
                (now - metadata_days * 86400,),
            )
