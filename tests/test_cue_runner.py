"""Tests for the speaking-side cue runner (vault lookup)."""

from __future__ import annotations

import datetime
import json
import pathlib
import sqlite3
import time
from typing import Any

import pytest

from alice_speaking.retrieval import cue_runner
from alice_speaking.retrieval.cue_runner import (
    _bump_access,
    _build_fts_match,
    _Candidate,
    _format_packet,
    _tokenize_query,
    build_cue_context,
    build_cue_packet,
)


# ---------------------------------------------------------------------------
# _tokenize_query


def test_tokenize_drops_stopwords_and_short_tokens():
    assert _tokenize_query("what is the latest on cozyhem?") == ["latest", "cozyhem"]


def test_tokenize_dedupes_preserving_order():
    assert _tokenize_query("cozyhem cozyhem fitness cozyhem") == ["cozyhem", "fitness"]


def test_tokenize_empty_when_only_stopwords():
    # All words below are in the stopword list; result must be empty.
    assert _tokenize_query("the of to and") == []


# ---------------------------------------------------------------------------
# _build_fts_match


def test_build_fts_match_quotes_and_ors():
    assert _build_fts_match(["foo", "bar"]) == '"foo" OR "bar"'


def test_build_fts_match_strips_inner_quotes():
    assert _build_fts_match(['foo"x']) == '"foox"'


# ---------------------------------------------------------------------------
# Packet formatter


def _candidate(
    slug: str, *, title: str | None = None, lines=None, why=""
) -> _Candidate:
    return _Candidate(
        slug=slug,
        title=title or slug,
        path=f"{slug}.md",
        score=1.0,
        matched_lines=lines or [{"n": 1, "text": "matched line"}],
        why_relevant=why,
    )


def test_format_packet_renders_titles_and_lines():
    out = _format_packet(
        [
            _candidate(
                "foo",
                title="Foo Title",
                lines=[
                    {"n": 5, "text": "first match"},
                    {"n": 12, "text": "second match"},
                ],
            ),
            _candidate("bar", title="Bar Title"),
        ],
        packet_token_ceiling=1000,
    )
    assert "[VAULT CONTEXT" in out
    assert "1. **Foo Title** (`foo`)" in out
    assert "> L5: first match" in out
    assert "> L12: second match" in out
    assert "2. **Bar Title** (`bar`)" in out
    assert "[End vault context]" in out


def test_format_packet_includes_why_relevant_when_set():
    out = _format_packet(
        [_candidate("foo", why="direct hit on the keyword")],
        packet_token_ceiling=1000,
    )
    assert "_Why relevant: direct hit on the keyword_" in out


def test_format_packet_empty_returns_empty_string():
    assert _format_packet([], packet_token_ceiling=1000) == ""


def test_format_packet_token_ceiling_caps_entries():
    big_lines = [{"n": i, "text": "x" * 200} for i in range(1, 6)]
    cands = [
        _candidate(f"slug-{i}", title=f"Title {i}", lines=big_lines) for i in range(10)
    ]
    out = _format_packet(cands, packet_token_ceiling=200)
    # ceiling=200 tokens -> 800 char budget; first entry alone fits but
    # later ones must be truncated.
    assert "1. **Title 0**" in out
    assert "9. **Title 9**" not in out


# ---------------------------------------------------------------------------
# DB-backed integration: build_cue_packet


def _seed_db(db_path: pathlib.Path, notes: list[dict[str, Any]]) -> None:
    """Create a tiny cortex-index.db-shaped DB with the given notes."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE notes (
                rowid INTEGER PRIMARY KEY,
                slug TEXT NOT NULL UNIQUE,
                path TEXT NOT NULL,
                folder TEXT NOT NULL,
                title TEXT,
                note_type TEXT,
                status TEXT,
                tags_json TEXT,
                aliases_json TEXT,
                created TEXT,
                updated TEXT,
                body TEXT
            );
            CREATE VIRTUAL TABLE notes_fts USING fts5(
                title, body,
                content='notes',
                content_rowid='rowid',
                tokenize='porter unicode61'
            );
            CREATE TRIGGER notes_ai AFTER INSERT ON notes BEGIN
                INSERT INTO notes_fts(rowid, title, body)
                VALUES (new.rowid, new.title, new.body);
            END;
            """
        )
        for idx, n in enumerate(notes, start=1):
            conn.execute(
                """
                INSERT INTO notes(rowid, slug, path, folder, title, note_type,
                                  status, tags_json, aliases_json, created,
                                  updated, body)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    idx,
                    n["slug"],
                    n.get("path", f"{n['slug']}.md"),
                    n.get("folder", ""),
                    n["title"],
                    n.get("note_type", ""),
                    n.get("status", ""),
                    json.dumps(n.get("tags", [])),
                    json.dumps(n.get("aliases", [])),
                    n.get("created", ""),
                    n.get("updated", ""),
                    n["body"],
                ),
            )
        conn.commit()
    finally:
        conn.close()


def _seed_vault(vault_root: pathlib.Path, notes: list[dict[str, Any]]) -> None:
    for n in notes:
        rel = n.get("path", f"{n['slug']}.md")
        f = vault_root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        fm_lines = ["---"]
        fm_lines.append(f"title: {n['title']}")
        if n.get("note_type"):
            fm_lines.append(f"note_type: {n['note_type']}")
        fm_lines.append("---")
        f.write_text("\n".join(fm_lines) + "\n" + n["body"] + "\n")




@pytest.fixture
def search(tmp_path: pathlib.Path):
    """``search(notes, query, **cfg)`` -> slugs found, best first."""

    async def _run(notes, query, *, kw=None, **cfg):
        db, vault = tmp_path / "cortex-index.db", tmp_path / "vault"
        if not db.exists():
            _seed_db(db, notes)
            _seed_vault(vault, notes)
        cue = await build_cue_context(
            query,
            # BM25 scores are tiny in a three-note vault.
            {"enabled": True, "timeout_ms": 5000, "min_score": 0, **cfg},
            db_path=db,
            vault_root=vault,
            **(kw or {}),
        )
        return [c["slug"] for c in cue.candidates]

    return _run


NOTES = [
    {"slug": "heat-pump", "title": "Barn heat pump", "body": "The barn heat pump."},
    {"slug": "lights", "title": "Kitchen lights", "body": "The kitchen lights dim."},
    {"slug": "garden", "title": "Garden plan", "body": "Tomatoes in the garden."},
]


@pytest.mark.asyncio
async def test_packet_has_the_matching_note_and_its_passage(tmp_path):
    db = tmp_path / "cortex-index.db"
    _seed_db(db, NOTES)
    packet = await build_cue_packet(
        "is the heat pump on?",
        {"enabled": True, "min_score": 0},
        db_path=db,
        vault_root=tmp_path,
    )
    assert "[VAULT CONTEXT" in packet
    assert "`heat-pump`" in packet and "> L1: The barn heat pump." in packet
    assert "`garden`" not in packet


@pytest.mark.asyncio
async def test_context_slugs_are_left_out(search):
    kw = {"context_slugs": ["heat-pump"]}
    assert await search(NOTES, "heat pump in the kitchen", kw=kw) == ["lights"]


@pytest.mark.asyncio
async def test_too_few_words_returns_nothing(search):
    assert await search(NOTES, "the of to") == []
    assert await search(NOTES, "Thanks garden", top_n=1) == ["garden"]
    assert await search(NOTES, "garden") == []
    assert await search(NOTES, "garden", kw={"min_words": 1}) == ["garden"]


@pytest.mark.asyncio
async def test_weak_matches_are_left_out(search):
    query = "heat pump in the kitchen"
    assert await search(NOTES, query) == ["heat-pump", "lights"]
    assert await search(NOTES, query, min_score=50) == []


@pytest.mark.asyncio
async def test_long_message_needs_a_stronger_match(search):
    short = "garden " + " ".join(f"chatter{i}" for i in range(7))
    long = short + " " + " ".join(f"chatter{i}" for i in range(7, 40))
    # Words no note has add nothing, so both messages score the same.
    floor = {"min_score": 0.5}
    assert await search(NOTES, short, **floor) == ["garden"]
    assert await search(NOTES, long, **floor) == []
    # 0 means no minimum, at any length (/recall relies on it).
    assert await search(NOTES, long, min_score=0) == ["garden"]


@pytest.mark.asyncio
async def test_short_question_is_answered_when_a_note_has_every_word(search):
    # Two words can't reach a high score, however good the match.
    assert await search(NOTES, "kitchen light?", min_score=50) == ["lights"]


@pytest.mark.asyncio
async def test_previous_reply_only_reorders_what_the_message_matches(search):
    notes = [
        {"slug": "a", "title": "Timer", "body": "restart the timer"},
        {"slug": "b", "title": "Pump", "body": "restart the pump"},
    ]
    query = "please restart that"
    for topic, first in (("timer", "a"), ("pump", "b")):
        kw = {"context": f"The {topic} stopped again."}
        assert (await search(notes, query, kw=kw))[0] == first
        assert await search(notes, "haha lovely", kw=kw) == []


@pytest.mark.asyncio
async def test_archived_copy_ranks_below_the_current_note(search):
    body = "heat pump settings"
    notes = [
        {"slug": "old", "path": "archive/old.md", "title": "Settings", "body": body},
        {"slug": "new", "path": "reference/new.md", "title": "Settings", "body": body},
        *NOTES,
    ]
    found = await search(notes, "heat pump settings")
    assert found.index("new") < found.index("old")


@pytest.mark.asyncio
async def test_popularity_does_not_change_the_order(search, tmp_path):
    before = await search(NOTES, "kitchen heat pump lights")
    conn = sqlite3.connect(tmp_path / "cortex-index.db")
    conn.execute("CREATE TABLE note_metrics (slug TEXT PRIMARY KEY, access_count INT)")
    conn.execute("INSERT INTO note_metrics VALUES (?, 5000)", (before[-1],))
    conn.commit()
    conn.close()
    assert await search(NOTES, "kitchen heat pump lights") == before


@pytest.mark.asyncio
async def test_slow_search_gives_up_with_an_empty_packet(search, monkeypatch):
    monkeypatch.setattr(cue_runner, "_search", lambda *a, **k: time.sleep(0.3))
    assert await search(NOTES, "heat pump", timeout_ms=20) == []


@pytest.mark.asyncio
async def test_broken_index_gives_an_empty_packet(tmp_path):
    db = tmp_path / "cortex-index.db"
    db.write_text("not a database")
    cue = await build_cue_context("heat pump", {"enabled": True}, db_path=db)
    assert cue.text == "" and cue.candidates == []


@pytest.mark.asyncio
async def test_build_cue_packet_disabled_returns_empty(tmp_path: pathlib.Path):
    cfg = {"enabled": False}
    packet = await build_cue_packet("anything", cfg, db_path=tmp_path / "missing.db")
    assert packet == ""


@pytest.mark.asyncio
async def test_build_cue_packet_missing_db_returns_empty(tmp_path: pathlib.Path):
    cfg = {"enabled": True}
    packet = await build_cue_packet(
        "cozyhem", cfg, db_path=tmp_path / "does-not-exist.db"
    )
    assert packet == ""










# ---------------------------------------------------------------------------
# Phase 2 reranker integration (mocked — no API calls)






@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_reranker_only_runs_when_enabled(search, monkeypatch, enabled):
    async def reverse(query, candidates, cfg):
        return list(reversed(candidates))

    plain = await search(NOTES, "kitchen heat pump lights")
    monkeypatch.setattr(cue_runner, "_call_reranker", reverse)
    found = await search(
        NOTES, "kitchen heat pump lights", reranker={"enabled": enabled, "model": "m"}
    )
    assert found == (plain[::-1] if enabled else plain)


def test_apply_rerank_drops_hallucinated_slugs():
    cands = [
        _candidate("real-1"),
        _candidate("real-2"),
    ]
    text = json.dumps(
        [
            {"slug": "made-up", "score": 0.9, "why_relevant": "lies"},
            {"slug": "real-2", "score": 0.8, "why_relevant": "good"},
        ]
    )
    out = cue_runner._apply_rerank(text, cands)
    slugs = [c.slug for c in out]
    assert slugs[0] == "real-2"
    assert "made-up" not in slugs
    # The dropped real-1 still gets appended for fallback.
    assert "real-1" in slugs


def test_apply_rerank_malformed_returns_input():
    cands = [_candidate("a")]
    out = cue_runner._apply_rerank("not json at all", cands)
    assert out is cands


# ---------------------------------------------------------------------------
# access_count bump


@pytest.mark.asyncio
async def test_bump_access_increments_count_and_writes_today(
    tmp_path: pathlib.Path,
):
    note = tmp_path / "n.md"
    note.write_text(
        "---\ntitle: N\nlast_accessed: 2020-01-01\naccess_count: 4\n---\nbody\n"
    )
    await _bump_access(tmp_path, "n.md")
    after = note.read_text()
    assert "access_count: 5" in after
    # last_accessed was rewritten to today; the old date is gone.
    assert "2020-01-01" not in after
    assert "body" in after


@pytest.mark.asyncio
async def test_bump_access_appends_fields_when_missing(tmp_path: pathlib.Path):
    note = tmp_path / "n.md"
    note.write_text("---\ntitle: N\n---\nbody\n")
    await _bump_access(tmp_path, "n.md")
    after = note.read_text()
    assert "access_count: 1" in after
    assert "last_accessed:" in after


@pytest.mark.asyncio
async def test_bump_access_no_frontmatter_is_noop(tmp_path: pathlib.Path):
    note = tmp_path / "n.md"
    note.write_text("just a body\n")
    await _bump_access(tmp_path, "n.md")
    assert note.read_text() == "just a body\n"


@pytest.mark.asyncio
async def test_bump_access_missing_file_is_noop(tmp_path: pathlib.Path):
    # Should not raise.
    await _bump_access(tmp_path, "does-not-exist.md")


# ---------------------------------------------------------------------------
# access_count DB write path
#
# The cue runner's bump must update BOTH the markdown frontmatter and
# the note_metrics row keyed by slug. Without the DB write the SQL
# access_count goes stale — see
# cortex-memory/research/2026-05-11-retrieval-data-pipeline-critical.md.


def _make_metrics_db(path: pathlib.Path, slugs: list[str]) -> None:
    """Create a minimal cortex-index-shaped DB with a seeded
    ``note_metrics`` table. Only the columns the bump touches are
    declared — keeps the fixture self-contained without dragging in
    the full indexer schema. The bump uses INSERT ... ON CONFLICT, so
    a pre-existing row exercises the UPDATE branch and a missing slug
    exercises the INSERT branch."""
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            """
            CREATE TABLE note_metrics (
                slug TEXT PRIMARY KEY,
                access_count INTEGER NOT NULL DEFAULT 0,
                last_queried TEXT,
                speaking_accessed_at TEXT
            )
            """
        )
        for slug in slugs:
            conn.execute(
                "INSERT INTO note_metrics(slug, access_count) VALUES(?, 0)",
                (slug,),
            )
        conn.commit()
    finally:
        conn.close()


def _read_db_count(db: pathlib.Path, slug: str) -> int | None:
    conn = sqlite3.connect(str(db))
    try:
        row = conn.execute(
            "SELECT access_count FROM note_metrics WHERE slug = ?", (slug,)
        ).fetchone()
    finally:
        conn.close()
    return None if row is None else int(row[0])


@pytest.mark.asyncio
async def test_bump_access_updates_db_when_db_path_given(tmp_path: pathlib.Path):
    """The bump must increment note_metrics.access_count alongside the
    frontmatter when ``db_path`` is supplied."""
    vault = tmp_path / "vault"
    vault.mkdir()
    note = vault / "n.md"
    note.write_text("---\ntitle: N\naccess_count: 4\n---\nbody\n")
    db = tmp_path / "cortex-index.db"
    _make_metrics_db(db, ["n"])

    await _bump_access(vault, "n.md", db_path=db, slug="n")

    assert "access_count: 5" in note.read_text()
    assert _read_db_count(db, "n") == 1  # was 0, now +1


@pytest.mark.asyncio
async def test_bump_access_db_upserts_missing_row(tmp_path: pathlib.Path):
    """If the DB has no row for the slug (defensive — the indexer
    should always seed one), the bump inserts a fresh row at 1 rather
    than silently swallowing the write."""
    vault = tmp_path / "vault"
    vault.mkdir()
    note = vault / "fresh.md"
    note.write_text("---\ntitle: Fresh\naccess_count: 0\n---\nbody\n")
    db = tmp_path / "cortex-index.db"
    _make_metrics_db(db, [])  # empty table — no row for "fresh"

    await _bump_access(vault, "fresh.md", db_path=db, slug="fresh")

    assert _read_db_count(db, "fresh") == 1


@pytest.mark.asyncio
async def test_bump_access_skips_db_when_db_path_none(tmp_path: pathlib.Path):
    """The legacy call shape (no db_path) must continue to update only
    the frontmatter — no DB connection attempted."""
    note = tmp_path / "n.md"
    note.write_text("---\ntitle: N\naccess_count: 2\n---\nbody\n")
    # No DB exists; if the bump tried to open one it would error.
    await _bump_access(tmp_path, "n.md")
    assert "access_count: 3" in note.read_text()


@pytest.mark.asyncio
async def test_bump_access_db_write_failure_does_not_block_frontmatter(
    tmp_path: pathlib.Path,
):
    """If the DB path is invalid (e.g. pointing at a non-DB file), the
    frontmatter bump must still succeed. Persistence to either store
    is recoverable from the other."""
    vault = tmp_path / "vault"
    vault.mkdir()
    note = vault / "n.md"
    note.write_text("---\ntitle: N\naccess_count: 1\n---\nbody\n")
    bogus_db = tmp_path / "not-a-db.txt"
    bogus_db.write_text("definitely not sqlite")

    # Should not raise; should still update frontmatter.
    await _bump_access(vault, "n.md", db_path=bogus_db, slug="n")
    assert "access_count: 2" in note.read_text()


@pytest.mark.asyncio
async def test_bump_access_appends_speaking_accessed_at_to_frontmatter(
    tmp_path: pathlib.Path,
):
    """The bump must mirror ``speaking_accessed_at`` into frontmatter so
    an index rebuild — which reseeds ``note_metrics`` from frontmatter —
    doesn't wipe the column back to NULL. Missing key → append; the
    value must parse as an ISO datetime with second precision."""
    note = tmp_path / "n.md"
    note.write_text("---\ntitle: N\naccess_count: 0\n---\nbody\n")

    await _bump_access(tmp_path, "n.md")

    text = note.read_text()
    # Extract the value the writer set. Regex mirrors the module-level one.
    import re

    m = re.search(r"^speaking_accessed_at:\s*(\S+)\s*$", text, re.MULTILINE)
    assert m is not None, f"speaking_accessed_at missing from frontmatter: {text!r}"
    # Round-trip the value through fromisoformat — proves the writer
    # emitted a real ISO timestamp with second precision.
    parsed = datetime.datetime.fromisoformat(m.group(1))
    # Second precision means no microseconds component.
    assert parsed.microsecond == 0, (
        f"expected second-precision timestamp, got microsecond={parsed.microsecond}"
    )


@pytest.mark.asyncio
async def test_bump_access_updates_existing_speaking_accessed_at(
    tmp_path: pathlib.Path,
):
    """When ``speaking_accessed_at`` is already present in frontmatter,
    the bump must replace it in place (not append a duplicate line)."""
    note = tmp_path / "n.md"
    note.write_text(
        "---\ntitle: N\naccess_count: 0\n"
        "speaking_accessed_at: 2020-01-01T00:00:00\n---\nbody\n"
    )

    await _bump_access(tmp_path, "n.md")

    text = note.read_text()
    # Exactly one speaking_accessed_at line — no duplicate appended.
    lines = [
        ln for ln in text.splitlines() if ln.startswith("speaking_accessed_at:")
    ]
    assert len(lines) == 1, f"expected 1 speaking_accessed_at line, got {lines}"
    # Old value replaced.
    assert "2020-01-01T00:00:00" not in lines[0]


# ---------------------------------------------------------------------------
# last_queried writer (task-0538)
#
# The column existed in the schema but no code path wrote to it — the
# indexer seeded NULL and the cue runner never touched it, leaving 5,971
# rows with the literal "None" string. These tests cover the writer that
# closes the schema-ghost: `_do_bump` mirrors last_queried into
# frontmatter (parallel to speaking_accessed_at) and `_do_db_bump`
# populates the DB column via INSERT ... ON CONFLICT.


@pytest.mark.asyncio
async def test_bump_access_appends_last_queried_to_frontmatter(
    tmp_path: pathlib.Path,
):
    """Missing key -> append. The value must parse as an ISO datetime with
    second precision, matching the speaking_accessed_at contract."""
    note = tmp_path / "n.md"
    note.write_text("---\ntitle: N\naccess_count: 0\n---\nbody\n")

    await _bump_access(tmp_path, "n.md")

    text = note.read_text()
    import re

    m = re.search(r"^last_queried:\s*(\S+)\s*$", text, re.MULTILINE)
    assert m is not None, f"last_queried missing from frontmatter: {text!r}"
    parsed = datetime.datetime.fromisoformat(m.group(1))
    assert parsed.microsecond == 0, (
        f"expected second-precision timestamp, got microsecond={parsed.microsecond}"
    )


@pytest.mark.asyncio
async def test_bump_access_updates_existing_last_queried(
    tmp_path: pathlib.Path,
):
    """When last_queried is already present, the bump must replace it in
    place (not append a duplicate line)."""
    note = tmp_path / "n.md"
    note.write_text(
        "---\ntitle: N\naccess_count: 0\n"
        "last_queried: 2020-01-01T00:00:00\n---\nbody\n"
    )

    await _bump_access(tmp_path, "n.md")

    text = note.read_text()
    lines = [ln for ln in text.splitlines() if ln.startswith("last_queried:")]
    assert len(lines) == 1, f"expected 1 last_queried line, got {lines}"
    assert "2020-01-01T00:00:00" not in lines[0]


@pytest.mark.asyncio
async def test_bump_access_last_queried_and_speaking_accessed_at_share_timestamp(
    tmp_path: pathlib.Path,
):
    """Both frontmatter mirrors must use the same ``now_ts`` so downstream
    consumers comparing the two columns don't see spurious sub-second
    skew. Regression guard for the shared-variable refactor."""
    note = tmp_path / "n.md"
    note.write_text("---\ntitle: N\naccess_count: 0\n---\nbody\n")

    await _bump_access(tmp_path, "n.md")

    text = note.read_text()
    import re

    sa = re.search(r"^speaking_accessed_at:\s*(\S+)\s*$", text, re.MULTILINE)
    lq = re.search(r"^last_queried:\s*(\S+)\s*$", text, re.MULTILINE)
    assert sa is not None and lq is not None
    assert sa.group(1) == lq.group(1), (
        f"expected identical timestamps, got speaking_accessed_at={sa.group(1)!r} "
        f"last_queried={lq.group(1)!r}"
    )


def _read_db_last_queried(db: pathlib.Path, slug: str) -> str | None:
    conn = sqlite3.connect(str(db))
    try:
        row = conn.execute(
            "SELECT last_queried FROM note_metrics WHERE slug = ?", (slug,)
        ).fetchone()
    finally:
        conn.close()
    return None if row is None else row[0]


@pytest.mark.asyncio
async def test_bump_access_writes_last_queried_to_db_on_update(
    tmp_path: pathlib.Path,
):
    """When the row already exists (indexer seeded NULL), the UPDATE
    branch of the upsert must populate last_queried with a real
    ``datetime('now')`` value -- replacing the seeded NULL."""
    vault = tmp_path / "vault"
    vault.mkdir()
    note = vault / "n.md"
    note.write_text("---\ntitle: N\naccess_count: 0\n---\nbody\n")
    db = tmp_path / "cortex-index.db"
    _make_metrics_db(db, ["n"])
    # Pre-condition: seeded row has NULL last_queried.
    assert _read_db_last_queried(db, "n") is None

    await _bump_access(vault, "n.md", db_path=db, slug="n")

    lq = _read_db_last_queried(db, "n")
    assert lq is not None and lq != "", f"last_queried not populated: {lq!r}"
    # Value must be parseable as an ISO datetime (sqlite's datetime('now')
    # emits `YYYY-MM-DD HH:MM:SS`).
    datetime.datetime.strptime(lq, "%Y-%m-%d %H:%M:%S")


@pytest.mark.asyncio
async def test_bump_access_writes_last_queried_to_db_on_insert(
    tmp_path: pathlib.Path,
):
    """When there's no seeded row (defensive branch), the INSERT must
    include a populated last_queried value, not NULL."""
    vault = tmp_path / "vault"
    vault.mkdir()
    note = vault / "fresh.md"
    note.write_text("---\ntitle: Fresh\naccess_count: 0\n---\nbody\n")
    db = tmp_path / "cortex-index.db"
    _make_metrics_db(db, [])  # empty table — INSERT branch

    await _bump_access(vault, "fresh.md", db_path=db, slug="fresh")

    lq = _read_db_last_queried(db, "fresh")
    assert lq is not None and lq != "", f"last_queried not populated: {lq!r}"
    datetime.datetime.strptime(lq, "%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# Per-turn observability log (_log_cue_event)


@pytest.mark.asyncio
async def test_log_cue_event_appends_valid_jsonl(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``_log_cue_event`` must append exactly one JSON line matching
    the schema described in
    ``cortex-memory/research/2026-07-21-cue-runner-observability-design.md``.
    Follow-up calls must append (not overwrite), and non-serialisable
    or unwritable event/paths must NOT propagate exceptions to the
    caller (the turn loop must never break on a failed log write).
    """
    events_path = tmp_path / "state" / "cue-runner-events.jsonl"
    monkeypatch.setattr(cue_runner, "_CUE_EVENT_PATH", events_path)

    event = {
        "schema_version": 1,
        "ts": 1_721_580_000.0,
        "event": "cue_runner_match",
        "query_tokens": 5,
        "top_n": 3,
        "packet_tokens_est": 450,
        "latency_ms": 23,
        "candidates": [
            {
                "slug": "note-a",
                "score": 1.23,
            }
        ],
    }
    await cue_runner._log_cue_event(event)

    assert events_path.exists(), "expected the JSONL file to be created"
    lines = events_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1, f"expected exactly one line, got {len(lines)}"
    round_tripped = json.loads(lines[0])
    assert round_tripped == event

    # Second call — must append, not overwrite.
    empty_event = {
        "schema_version": 1,
        "ts": 1_721_580_001.0,
        "event": "cue_runner_empty",
        "reason": "too_few_words",
        "query_tokens": 0,
    }
    await cue_runner._log_cue_event(empty_event)
    lines = events_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert json.loads(lines[1]) == empty_event

    # Non-serialisable payload must be swallowed (no line written, no raise).
    await cue_runner._log_cue_event({"not-serialisable": object()})
    lines = events_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2, "non-serialisable event must NOT append a line"

    # Unwritable path (parent is a file, not a directory) must also be
    # swallowed. Simulate by pointing at a nested path under an existing
    # regular file.
    a_file = tmp_path / "not-a-dir"
    a_file.write_text("x", encoding="utf-8")
    monkeypatch.setattr(
        cue_runner, "_CUE_EVENT_PATH", a_file / "sub" / "events.jsonl"
    )
    await cue_runner._log_cue_event({"any": 1})  # must NOT raise
