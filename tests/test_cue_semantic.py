"""Searching the vault by meaning: the index, the merge, and every way it
can be missing. A tiny fake model stands in for the real one, so nothing is
downloaded. All notes and messages are invented.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import sqlite3
import subprocess
import sys
import threading
import time

import pytest

np = pytest.importorskip("numpy")

from alice_speaking.retrieval import cue_runner, semantic  # noqa: E402
from alice_speaking.retrieval.cue_runner import build_cue_context  # noqa: E402
from indexer import build_index, vectors  # noqa: E402

#: Words the fake model thinks mean the same thing.
_SAME = {"car": "vehicle", "automobile": "vehicle", "garage": "mechanic"}


class FakeEmbedder:
    """Each word is a direction; synonyms share one."""

    embedded: list[str] = []
    words: dict[str, int] = {}

    def __init__(self, home, threads=2):
        pass

    def passages(self, texts):
        self.embedded.extend(texts)
        out = np.zeros((len(texts), vectors.DIM), np.float32)
        for row, text in zip(out, texts):
            for word in text.lower().replace("?", " ").split():
                word = _SAME.get(word, word)
                row[self.words.setdefault(word, len(self.words))] += 1
        return out / np.maximum(np.linalg.norm(out, axis=1, keepdims=True), 1e-9)

    def query(self, text):
        return self.passages([text])[0]


class Vault:
    def __init__(self, root: pathlib.Path) -> None:
        self.notes = root / "mind" / "cortex-memory"
        self.db = root / "mind" / "inner" / "state" / "cortex-index.db"
        self.notes.mkdir(parents=True)
        # Enough unrelated notes for one to stand out from.
        for i in range(60):
            self.write(f"reference/filler-{i}.md", f"Filler {i}", f"topic{i} detail{i}")

    def write(self, path: str, title: str, body: str) -> None:
        target = self.notes / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"---\ntitle: {title}\n---\n{body}\n")

    def setting(self, value) -> None:
        config = self.notes.parent / "config" / "alice.config.json"
        config.parent.mkdir(exist_ok=True)
        config.write_text(json.dumps({"speaking": {"cue_runner": {"semantic": value}}}))

    def index(self) -> None:
        build_index.build(self.notes, self.db)

    def sync(self) -> int:
        """Rebuild both indexes; returns how many notes were embedded."""
        self.index()
        vectors.semantic_dir(self.db).mkdir(exist_ok=True)
        return vectors.sync(self.db)["embedded"]

    def find(self, message: str, **cfg):
        async def go():
            return await build_cue_context(
                message,
                {
                    "enabled": True,
                    "semantic": True,
                    "timeout_ms": 5000,
                    "observability": True,
                    **cfg,
                },
                db_path=self.db,
                vault_root=self.notes,
            )

        return asyncio.run(go())

    def slugs(self, message: str, **cfg) -> list[str]:
        return [c["slug"] for c in self.find(message, **cfg).candidates]


@pytest.fixture
def vault(tmp_path, monkeypatch):
    monkeypatch.setattr(vectors, "Embedder", FakeEmbedder)
    monkeypatch.setattr(FakeEmbedder, "embedded", [])
    monkeypatch.setattr(FakeEmbedder, "words", {})
    monkeypatch.setattr(semantic, "_indexes", {})
    monkeypatch.setattr(semantic, "BUDGET_S", 5)
    v = Vault(tmp_path)
    v.write("reference/car.md", "Automobile", "Automobile mechanic visit")
    return v


def last_event() -> dict:
    return json.loads(cue_runner._CUE_EVENT_PATH.read_text().splitlines()[-1])


# --- finding and staying quiet


def test_finds_a_note_that_shares_no_word_with_the_message(vault):
    vault.sync()
    assert vault.slugs("car garage", semantic=False) == []
    assert vault.slugs("car garage") == ["car"]
    assert last_event()["meaning"] == "ok"


def test_shows_the_passage_that_matched(vault):
    filler = "\n".join(f"unrelated sentence number {i} " * 6 for i in range(6))
    body = f"{filler}\n# Automobile\nAutomobile mechanic"
    vault.write("reference/car.md", "Log", body)
    vault.sync()
    (note,) = vault.find("car garage").candidates
    # Line numbers count from the top of the note's text, as for word matches.
    assert note["matched_lines"][-1] == {"n": 8, "text": "Automobile mechanic"}


def test_says_nothing_when_no_note_stands_out(vault):
    vault.sync()
    assert vault.slugs("lovely weather today") == []


def test_word_matches_are_kept_and_not_repeated(vault):
    vault.write("reference/car2.md", "Car", "car garage bill")
    vault.sync()
    assert sorted(vault.slugs("car garage")) == ["car", "car2"]


def test_long_message_needs_a_stronger_word_match(vault, monkeypatch):
    vault.sync()
    monkeypatch.setattr(cue_runner, "MIN_STRENGTH", 99)  # words only
    message = "topic1 " + " ".join(f"chatter{i}" for i in range(30))
    floor = {"min_score": 1}
    assert vault.slugs(message, semantic=False, **floor) == ["filler-1"]
    assert vault.slugs(message, **floor) == []


def test_left_out_notes_stay_out(vault):
    vault.sync()

    async def go():
        return await build_cue_context(
            "car garage",
            {"enabled": True, "semantic": True, "timeout_ms": 5000},
            db_path=vault.db,
            vault_root=vault.notes,
            context_slugs=["car"],
        )

    assert asyncio.run(go()).candidates == []


# --- following the vault


def test_only_new_and_edited_notes_are_embedded(vault):
    assert vault.sync() == 61
    assert vault.sync() == 0
    vault.write("reference/boat.md", "Boat", "sail repair")
    vault.write("reference/car.md", "Automobile", "Automobile mechanic visit in May")
    assert vault.sync() == 2


def test_moved_note_is_found_without_embedding_it_again(vault):
    vault.sync()
    assert vault.slugs("car garage") == ["car"]
    (vault.notes / "archive").mkdir()
    (vault.notes / "reference/car.md").rename(vault.notes / "archive/car.md")
    assert vault.sync() == 0
    found = vault.find("car garage")
    assert [c["slug"] for c in found.candidates] == ["car"]


def test_deleted_note_disappears_before_and_after_the_update(vault):
    vault.sync()
    assert vault.slugs("car garage") == ["car"]
    (vault.notes / "reference/car.md").unlink()
    vault.index()  # the word index knows, the vectors don't yet
    assert vault.slugs("car garage") == []
    vault.sync()
    assert vault.slugs("car garage") == []
    conn = sqlite3.connect(vectors.semantic_dir(vault.db) / "vectors.db")
    assert conn.execute("SELECT count(*) FROM vectors").fetchone() == (60,)
    conn.close()


def test_new_note_is_picked_up_by_a_running_daemon(vault):
    vault.sync()
    assert vault.slugs("boat sails") == []
    _SAME["sails"] = "sail"
    vault.write("reference/sloop.md", "Boat", "boat sail")
    vault.sync()
    assert vault.slugs("boat sails") == ["sloop"]


def test_interrupted_update_continues_where_it_stopped(vault, monkeypatch):
    vault.index()
    home = vectors.semantic_dir(vault.db)
    home.mkdir()
    real, calls = FakeEmbedder.passages, []

    def dies(self, texts):
        calls.append(1)
        if len(calls) > 25:
            raise RuntimeError("killed")
        return real(self, texts)

    monkeypatch.setattr(vectors, "_SAVE_EVERY", 10)
    monkeypatch.setattr(FakeEmbedder, "passages", dies)
    with pytest.raises(RuntimeError):
        vectors.sync(vault.db)
    monkeypatch.setattr(FakeEmbedder, "passages", real)
    assert vectors.sync(vault.db)["embedded"] == 61 - 20


def test_big_change_is_spread_over_several_rebuilds(vault):
    vault.index()
    vectors.semantic_dir(vault.db).mkdir()
    assert [vectors.sync(vault.db, limit=40)["embedded"] for _ in range(3)] == [
        40,
        21,
        0,
    ]
    assert vault.slugs("car garage") == ["car"]


def test_two_updates_at_once(vault):
    vault.sync()
    with vectors._only_one(vectors.semantic_dir(vault.db)):
        assert "skipped" in vectors.sync(vault.db)


def test_updates_never_write_to_the_vault(vault):
    def state():
        return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in vault.notes.rglob("*")
                if p.is_file()}  # fmt: skip

    before = state()
    vault.sync()
    assert state() == before


def test_a_different_model_starts_over(vault, monkeypatch):
    vault.sync()
    monkeypatch.setattr(vectors, "VERSION", "other")
    assert vault.slugs("car garage") == []
    assert last_event()["meaning"] == "stale"
    assert vault.sync() == 61


# --- the rebuild hook and the setting


@pytest.mark.parametrize(
    "setting, updated", [(True, True), (False, False), ("yes", False)]
)
def test_rebuild_updates_the_vectors_only_when_switched_on(vault, setting, updated):
    vault.sync()
    vault.write("reference/boat.md", "Boat", "sail repair")
    vault.setting(setting)
    FakeEmbedder.embedded.clear()
    args = ["--vault", str(vault.notes), "--db", str(vault.db), "--quiet"]
    build_index.vectors.Embedder = FakeEmbedder  # build_index imports it flat
    assert build_index.main(args) == 0
    assert bool(FakeEmbedder.embedded) is updated


def test_rebuild_survives_when_setup_never_ran(vault, capsys):
    vault.setting(True)
    args = ["--vault", str(vault.notes), "--db", str(vault.db), "--quiet"]
    assert build_index.main(args) == 0
    assert "not updated" in capsys.readouterr().err
    assert vault.db.exists()


def test_off_by_default(vault):
    from alice_speaking.infra.config import SPEAKING_DEFAULTS

    assert SPEAKING_DEFAULTS["cue_runner"]["semantic"] is False
    vault.sync()
    FakeEmbedder.embedded.clear()
    cfg = {"enabled": True, "timeout_ms": 5000}
    asyncio.run(build_cue_context("car garage", cfg, db_path=vault.db))
    assert FakeEmbedder.embedded == [] and semantic._indexes == {}


# --- falling back to word search


def found_by_words(vault) -> bool:
    return vault.slugs("automobile mechanic") == ["car"]


def test_never_set_up(vault):
    vault.index()
    assert found_by_words(vault)
    assert last_event()["meaning"] == "unavailable"


def test_model_does_not_load(vault, monkeypatch):
    vault.sync()

    def broken(*a, **k):
        raise ImportError("no onnxruntime")

    monkeypatch.setattr(vectors, "Embedder", broken)
    assert found_by_words(vault)
    assert last_event()["meaning"] == "unavailable"
    # It doesn't try again on every message.
    monkeypatch.setattr(vectors, "Embedder", FakeEmbedder)
    assert found_by_words(vault)
    assert last_event()["meaning"] == "unavailable"


def test_damaged_vectors(vault):
    vault.sync()
    (vectors.semantic_dir(vault.db) / "vectors.db").write_text("not a database")
    assert found_by_words(vault)
    assert last_event()["meaning"] == "unavailable"


def test_vectors_that_stopped_updating(vault):
    vault.sync()
    conn = sqlite3.connect(vectors.semantic_dir(vault.db) / "vectors.db")
    conn.execute("UPDATE meta SET index_built_at = '2020-01-01 00:00:00 UTC'")
    conn.commit()
    conn.close()
    assert found_by_words(vault)
    assert last_event()["meaning"] == "stale"


def test_slow_model_does_not_hold_up_the_reply(vault, monkeypatch):
    vault.sync()
    release = threading.Event()
    real = FakeEmbedder.query

    def stuck(self, text):
        release.wait(10)
        return real(self, text)

    monkeypatch.setattr(FakeEmbedder, "query", stuck)
    monkeypatch.setattr(semantic, "BUDGET_S", 0.05)

    async def go():
        cfg = {"enabled": True, "semantic": True, "timeout_ms": 5000}
        out = []
        for _ in range(2):
            start = time.monotonic()
            cue = await build_cue_context(
                "automobile mechanic", cfg, db_path=vault.db, vault_root=vault.notes
            )
            out.append(([c["slug"] for c in cue.candidates], time.monotonic() - start))
            out.append(last_event()["meaning"])
        release.set()
        return out

    (first, took), why, (second, took2), why2 = asyncio.run(go())
    assert first == second == ["car"]
    assert (why, why2) == ("slow", "busy")
    assert took < 1 and took2 < 1


def test_vectors_module_runs_as_a_script_without_its_packages(tmp_path):
    """``build_index.py`` imports it under the system Python."""
    out = subprocess.run(
        [sys.executable, "-S", vectors.__file__, "--db", str(tmp_path / "none.db")],
        capture_output=True,
        text=True,
    )
    assert "run build_index.py first" in out.stderr


def test_passages_cover_the_note_and_carry_its_title():
    body = "\n".join(
        ["# Head", *(f"sentence {i} " * 20 for i in range(12)), "x" * 2000]
    )
    parts = vectors.passages("Title", body)
    assert all(text.startswith("Title\n") for _, _, text in parts)
    assert all(
        len(text) <= len("Title\n") + vectors._PASSAGE_CHARS for _, _, text in parts
    )
    assert parts[0][0] == 1 and all(a <= b for a, b, _ in parts)
    assert vectors.passages("Title", "") == [(0, 0, "Title")]
    assert len(vectors.passages("Title", body * 20)) == vectors._MAX_PASSAGES
