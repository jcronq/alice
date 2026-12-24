#!/usr/bin/env python3
"""Index of what the vault's notes mean, for the pre-reply lookup.

``build_index.py`` indexes the words of each note. This keeps a second,
optional index next to it: each note is cut into passages, and a small
language model turns every passage into a list of numbers, so that passages
about the same thing end up close together. The lookup compares the message
with them (``alice_speaking.retrieval.semantic``).

Everything runs on this machine's CPU. The only network use is ``--setup``,
which downloads the Python packages and the model; nothing is ever sent.

Files, all under ``semantic/`` next to ``cortex-index.db``:

  lib/        numpy, onnxruntime and tokenizers. Kept here so the image
              doesn't need them; deleting the folder undoes the setup.
  model/      the model and its tokenizer, checked against known hashes.
  vectors.db  the vectors. Derived from cortex-index.db, never from or to the
              vault, so it can be deleted and rebuilt at any time.

A note is only processed again when its title or text changed, so a normal
update takes seconds. ``build_index.py`` runs one after each rebuild when
``speaking.cue_runner.semantic`` is on.

Usage:
    python3 vectors.py --setup    # once: install, then index every note
    python3 vectors.py            # bring the index up to date
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import importlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Iterator

try:
    from .prose import is_noise
except ImportError:  # run as a script, like build_index.py
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from prose import is_noise  # type: ignore[no-redef]


DEFAULT_DB = Path.home() / "alice-mind" / "inner" / "state" / "cortex-index.db"

#: bge-small-en-v1.5 (MIT licence), 8-bit, 34 MB. Pinned to a revision.
_MODEL_URL = (
    "https://huggingface.co/Xenova/bge-small-en-v1.5/resolve/"
    "ea104dacec62c0de699686887e3f920caeb4f3e3/"
)
_MODEL_FILES = {
    "model.onnx": (
        "onnx/model_quantized.onnx",
        "6c9c6101a956d62dfb5e7190c538226c0c5bb9cb27b651234b6df063ee7dbfe4",
    ),
    "tokenizer.json": (
        "tokenizer.json",
        "d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66",
    ),
}
_PACKAGES = ("numpy>=1.26,<3", "onnxruntime>=1.20,<2", "tokenizers>=0.20,<1")
DIM = 384
_MAX_TOKENS = 384
#: The model was trained with this in front of questions (not passages).
_QUERY_PREFIX = "Represent this sentence for searching relevant passages: "

_PASSAGE_CHARS = 900
#: Long notes are cut off here, to bound the size of the index.
_MAX_PASSAGES = 12
#: Most notes to process after one rebuild (a minute or two), so that a big
#: change can't hold up the next one.
_MAX_PER_REBUILD = 500
#: Notes between commits.
_SAVE_EVERY = 50
#: Changes when the model or the way notes are cut up changes, so that old
#: vectors are thrown away.
VERSION = f"bge-small-en-v1.5-q8/{_PASSAGE_CHARS}/{_MAX_PASSAGES}/1"

_LINK_RE = re.compile(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (version TEXT, index_built_at TEXT, synced_at REAL);
CREATE TABLE IF NOT EXISTS notes (path TEXT PRIMARY KEY, key TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS vectors (key TEXT PRIMARY KEY, data BLOB NOT NULL);
"""


def semantic_dir(db_path: Path) -> Path:
    """Where everything for the index at ``db_path`` lives."""
    return db_path.parent / "semantic"


# ---------------------------------------------------------------------------
# Cutting notes into passages


def passages(title: str, body: str) -> list[tuple[int, int, str]]:
    """``(first line, last line, text)`` for each passage of a note.

    Lines are 1-indexed in ``body``. A note with no prose gives one passage
    that is just its title, on line 0.
    """
    out: list[tuple[int, int, str]] = []
    text, first, last = "", 0, 0

    def flush() -> None:
        nonlocal text
        if text:
            out.append((first, last, f"{title}\n{text}"))
        text = ""

    for n, raw in enumerate(body.split("\n"), start=1):
        if len(out) >= _MAX_PASSAGES:
            break
        if is_noise(raw):
            continue
        line = _LINK_RE.sub(r"\1", raw.strip())
        if line.startswith("#") and len(text) > _PASSAGE_CHARS // 2:
            flush()
        while len(line) > _PASSAGE_CHARS:
            cut = line.rfind(" ", 0, _PASSAGE_CHARS)
            cut = cut if cut > _PASSAGE_CHARS // 2 else _PASSAGE_CHARS
            flush()
            text, first, last = line[:cut], n, n
            flush()
            line = line[cut:].strip()
        if len(text) + len(line) > _PASSAGE_CHARS:
            flush()
        if not text:
            first = n
        text, last = f"{text}\n{line}".strip(), n
    flush()
    return out[:_MAX_PASSAGES] or [(0, 0, title)]


def _note_key(title: str, body: str) -> str:
    return hashlib.sha256(f"{title}\0{body}".encode()).hexdigest()


# ---------------------------------------------------------------------------
# The model


def _load(name: str, home: Path) -> Any:
    """Import a package, looking in ``lib/`` after the normal places."""
    lib = str(home / "lib")
    if lib not in sys.path:
        sys.path.append(lib)
        importlib.invalidate_caches()
    # numpy starts a thread per core unless told otherwise before it loads.
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "2")
    return importlib.import_module(name)


class Embedder:
    """Turns text into unit-length vectors. Raises if setup hasn't run."""

    def __init__(self, home: Path, threads: int = 2) -> None:
        self._np = _load("numpy", home)
        ort = _load("onnxruntime", home)
        tokenizers = _load("tokenizers", home)
        options = ort.SessionOptions()
        options.intra_op_num_threads = threads
        options.inter_op_num_threads = 1
        # Don't burn CPU between calls.
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        self._session = ort.InferenceSession(
            str(home / "model" / "model.onnx"),
            options,
            providers=["CPUExecutionProvider"],
        )
        self._tokenizer = tokenizers.Tokenizer.from_file(
            str(home / "model" / "tokenizer.json")
        )
        self._tokenizer.enable_truncation(_MAX_TOKENS)
        self._tokenizer.enable_padding()

    def passages(self, texts: list[str]) -> Any:
        np = self._np
        encoded = self._tokenizer.encode_batch(texts)
        ids = np.array([e.ids for e in encoded], np.int64)
        hidden = self._session.run(
            None,
            {
                "input_ids": ids,
                "attention_mask": np.array(
                    [e.attention_mask for e in encoded], np.int64
                ),
                "token_type_ids": np.zeros_like(ids),
            },
        )[0][:, 0]
        return hidden / np.linalg.norm(hidden, axis=1, keepdims=True)

    def query(self, text: str) -> Any:
        return self.passages([_QUERY_PREFIX + text])[0]


# ---------------------------------------------------------------------------
# Keeping the vectors up to date


@contextlib.contextmanager
def _only_one(home: Path) -> Iterator[bool]:
    """Yield True, or False when another update is already running."""
    with open(home / "update.lock", "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def sync(
    db_path: Path,
    *,
    threads: int = 2,
    limit: int | None = None,
    progress: bool = False,
) -> dict[str, Any]:
    """Bring ``vectors.db`` in line with the word index at ``db_path``.

    Finished work is saved as it goes, so an interrupted run continues where
    it stopped. Readers keep seeing the previous state until the end.
    ``limit`` stops after that many notes; the rest are found by words alone
    until a later run gets to them.
    """
    home = semantic_dir(db_path)
    started = time.time()
    with _only_one(home) as mine:
        if not mine:
            return {"skipped": "another update is running"}
        index = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        out = sqlite3.connect(home / "vectors.db", timeout=10)
        try:
            built_at = index.execute("SELECT built_at FROM meta").fetchone()[0]
            keys: dict[str, str] = {}
            rowids: dict[str, int] = {}
            for rowid, path, title, body in index.execute(
                "SELECT rowid, path, title, body FROM notes"
            ):
                keys[path] = _note_key(title or "", body or "")
                rowids[keys[path]] = rowid

            out.executescript(_SCHEMA)
            version = out.execute("SELECT version FROM meta").fetchone()
            if version != (VERSION,):
                with out:
                    for table in ("meta", "notes", "vectors"):
                        out.execute(f"DELETE FROM {table}")
                    out.execute("INSERT INTO meta VALUES (?, '', 0)", (VERSION,))
            have = {k for (k,) in out.execute("SELECT key FROM vectors")}
            todo = [k for k in rowids if k not in have][:limit]
            embedder = Embedder(home, threads) if todo else None
            for done, key in enumerate(todo, start=1):
                assert embedder is not None
                title, body = index.execute(
                    "SELECT title, body FROM notes WHERE rowid = ?", (rowids[key],)
                ).fetchone()
                texts = [text for _, _, text in passages(title or "", body or "")]
                data = embedder.passages(texts).astype("float16").tobytes()
                out.execute("INSERT OR REPLACE INTO vectors VALUES (?, ?)", (key, data))
                if done % _SAVE_EVERY == 0:
                    out.commit()
                    if progress and done % 500 == 0:
                        print(f"{done} of {len(todo)} notes", flush=True)
            out.commit()

            with out:
                out.execute("DELETE FROM notes")
                out.executemany("INSERT INTO notes VALUES (?, ?)", keys.items())
                out.execute(
                    "DELETE FROM vectors WHERE key NOT IN (SELECT key FROM notes)"
                )
                out.execute(
                    "UPDATE meta SET index_built_at = ?, synced_at = ?",
                    (built_at, time.time()),
                )
        finally:
            out.close()
            index.close()
    return {
        "notes": len(keys),
        "embedded": len(todo),
        "elapsed_seconds": round(time.time() - started, 1),
    }


def switched_on(vault: Path) -> bool:
    """The ``speaking.cue_runner.semantic`` setting of the mind around ``vault``."""
    try:
        config = json.loads(
            (vault.parent / "config" / "alice.config.json").read_text(encoding="utf-8")
        )
        return config["speaking"]["cue_runner"]["semantic"] is True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def sync_after_rebuild(vault: Path, db_path: Path) -> None:
    """Called by ``build_index.py``. Never fails the rebuild."""
    if not switched_on(vault):
        return
    try:
        print(
            json.dumps({"semantic": sync(db_path, limit=_MAX_PER_REBUILD)}),
            file=sys.stderr,
        )
    except Exception as exc:  # noqa: BLE001 - the word index must not depend on this
        print(f"meaning index not updated: {exc!r}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Setup


def install(home: Path) -> None:
    """Download the packages and the model into ``home``."""
    home.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            sys.executable, "-m", "pip", "install", "--quiet", "--upgrade",
            "--only-binary=:all:", "--no-deps", "--target", str(home / "lib"),
            *_PACKAGES,
        ],
        check=True,
    )  # fmt: skip
    (home / "model").mkdir(exist_ok=True)
    for name, (remote, sha256) in _MODEL_FILES.items():
        target = home / "model" / name
        if (
            target.exists()
            and hashlib.sha256(target.read_bytes()).hexdigest() == sha256
        ):
            continue
        with urllib.request.urlopen(_MODEL_URL + remote, timeout=120) as response:
            data = response.read()
        if hashlib.sha256(data).hexdigest() != sha256:
            raise SystemExit(f"{name}: the download is not the expected file")
        partial = target.with_suffix(".part")
        partial.write_bytes(data)
        os.replace(partial, target)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="the word index")
    parser.add_argument(
        "--setup", action="store_true", help="download what it needs first"
    )
    parser.add_argument("--threads", type=int, default=4, help="CPU threads to use")
    args = parser.parse_args(argv)
    if not args.db.exists():
        raise SystemExit(f"no index at {args.db}; run build_index.py first")
    if args.setup:
        install(semantic_dir(args.db))
    print(json.dumps(sync(args.db, threads=args.threads, progress=True)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
