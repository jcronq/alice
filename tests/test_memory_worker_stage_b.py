"""Tests for :mod:`alice_thinking.memory_worker.stage_b`.

Stage B is the deterministic inbox-drain routing layer. Each test
seeds a tmp-path vault (``inner/notes/`` + ``cortex-memory/``),
drops one or more notes into the inbox, runs :func:`stage_b.run`,
and asserts on the routing outcome + the post-tick state of the
inbox / vault.

The mind/vault root is the tmp_path itself — Stage B doesn't care
about absolute paths, only the relative ``inner/notes/`` /
``cortex-memory/`` / ``memory/events.jsonl`` layout.
"""

from __future__ import annotations

import datetime
import json
import pathlib

import pytest

from alice_thinking.memory_worker import stage_b


# ---------- vault fixture ----------


@pytest.fixture
def vault(tmp_path: pathlib.Path) -> pathlib.Path:
    """A tmp-path "alice-mind" with the expected directory shape."""
    (tmp_path / "inner" / "notes").mkdir(parents=True)
    (tmp_path / "cortex-memory" / "dailies").mkdir(parents=True)
    (tmp_path / "memory").mkdir(parents=True)
    return tmp_path


def _drop_note(vault: pathlib.Path, name: str, content: str) -> pathlib.Path:
    path = vault / "inner" / "notes" / name
    path.write_text(content, encoding="utf-8")
    return path


def _read_daily(vault: pathlib.Path, day: datetime.date | None = None) -> str:
    day = day or datetime.date.today()
    return (vault / "cortex-memory" / "dailies" / f"{day.isoformat()}.md").read_text(
        encoding="utf-8"
    )


def _consumed_path(vault: pathlib.Path, name: str) -> pathlib.Path:
    today = datetime.date.today().isoformat()
    return vault / "inner" / "notes" / ".consumed" / today / name


def _failed_path(vault: pathlib.Path, name: str) -> pathlib.Path:
    today = datetime.date.today().isoformat()
    return vault / "inner" / "notes" / ".failed" / today / name


# ---------- empty-inbox no-op ----------


def test_empty_inbox_is_noop(vault: pathlib.Path) -> None:
    """No notes in the inbox → report zeros, no files created."""
    report = stage_b.run(vault)
    assert report.scanned == 0
    assert report.routed_activity == 0
    assert report.routed_event == 0
    assert report.unclassified == 0
    # Daily file is NOT auto-created when there's no work — Stage
    # B only creates it on first append.
    assert not (
        vault
        / "cortex-memory"
        / "dailies"
        / f"{datetime.date.today().isoformat()}.md"
    ).exists()


# ---------- activity route ----------


def test_activity_by_tag_appends_to_daily(vault: pathlib.Path) -> None:
    """``tag: activity`` → daily entry."""
    _drop_note(
        vault,
        "2026-06-01-active-wake-notes.md",
        "---\ntag: activity\n---\n\nGenerative work — read three notes, no surface.\n",
    )
    report = stage_b.run(vault)
    assert report.routed_activity == 1
    assert report.scanned == 1

    body = _read_daily(vault)
    assert "Generative work — read three notes" in body
    assert _consumed_path(vault, "2026-06-01-active-wake-notes.md").exists()
    assert not (vault / "inner" / "notes" / "2026-06-01-active-wake-notes.md").exists()


def test_activity_by_body_hhmm_prefix_appends_verbatim(vault: pathlib.Path) -> None:
    """A body line opening ``HH:MM ...`` triggers the activity rule
    even when no tag is set, and the line is used verbatim."""
    _drop_note(
        vault,
        "00-misc-note.md",
        "---\ntag: misc\n---\n\n13:45 EDT — Drained 4 motion batches from inbox.\n",
    )
    report = stage_b.run(vault)
    assert report.routed_activity == 1
    body = _read_daily(vault)
    assert "13:45 EDT — Drained 4 motion batches from inbox." in body


# ---------- event route ----------


def test_event_meal_writes_events_jsonl_and_daily(vault: pathlib.Path) -> None:
    """``tag: meal`` → one JSONL line + one daily one-liner."""
    _drop_note(
        vault,
        "2026-06-01-breakfast.md",
        "---\ntag: meal\nmeal: breakfast\nkcal: 470\nprotein_g: 44\n---\n\nYogurt, granola, protein shake.\n",
    )
    report = stage_b.run(vault)
    assert report.routed_event == 1

    events_path = vault / "memory" / "events.jsonl"
    assert events_path.is_file()
    lines = events_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["type"] == "meal"
    assert record["subject"] == "unknown"     # the note doesn't say whose it is
    # Data block carries the frontmatter scalars we coerced.
    assert record["data"]["meal"] == "breakfast"
    assert record["data"]["kcal"] == 470
    assert record["data"]["protein_g"] == 44

    body = _read_daily(vault)
    assert "meal: " in body
    assert _consumed_path(vault, "2026-06-01-breakfast.md").exists()


def test_event_by_body_marker_routes_to_workout(vault: pathlib.Path) -> None:
    """Body opener ``workout: ...`` triggers the event rule even
    when frontmatter has no event tag."""
    _drop_note(
        vault,
        "0-workout.md",
        "---\n---\n\nworkout: upper, 52 min, bench 100x8.\n",
    )
    report = stage_b.run(vault)
    assert report.routed_event == 1
    record = json.loads(
        (vault / "memory" / "events.jsonl").read_text(encoding="utf-8").splitlines()[0]
    )
    assert record["type"] == "workout"


# ---------- concept route ----------


def test_new_concept_creates_atomic_note(vault: pathlib.Path) -> None:
    """``tag: project`` → new note under ``cortex-memory/projects/``."""
    _drop_note(
        vault,
        "alice-body.md",
        "---\ntag: project\ntitle: Alice Body\n---\n\nVoice-first, output-only face. Pi 5 + ReSpeaker + 2.1\" round LCD.\n",
    )
    report = stage_b.run(vault)
    assert report.routed_concept == 1

    target = vault / "cortex-memory" / "projects" / "alice-body.md"
    assert target.is_file()
    text = target.read_text(encoding="utf-8")
    assert "title: Alice Body" in text
    assert "access_count: 0" in text
    assert "Voice-first, output-only face." in text


def test_concept_duplicate_slug_merges_dated_section(vault: pathlib.Path) -> None:
    """Re-dropping a note with the same slug appends, doesn't overwrite.

    Retry semantics: a prior tick already consumed ``sam.md`` (so it
    sits under ``.consumed/<date>/``). The current tick sees the same
    filename in the inbox and the same slug in the vault — that's a
    crash-retry, not a genuine collision, so the existing merge
    behavior must be preserved.
    """
    target_dir = vault / "cortex-memory" / "people"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / "sam.md"
    target.write_text(
        "---\ntitle: Sam\ntags: [person]\ncreated: 2026-04-01\n---\n\n# Sam\n\nPlays chess on Tuesdays.\n",
        encoding="utf-8",
    )

    # Seed a prior consumed copy so the retry-detection check fires.
    today = datetime.date.today().isoformat()
    consumed_dir = vault / "inner" / "notes" / ".consumed" / today
    consumed_dir.mkdir(parents=True, exist_ok=True)
    (consumed_dir / "sam.md").write_text(
        "---\ntag: person\n---\n\nPrior consumed copy.\n", encoding="utf-8"
    )

    _drop_note(
        vault,
        "sam.md",
        "---\ntag: person\n---\n\nLives in Oregon. Asks about printers.\n",
    )
    report = stage_b.run(vault)
    assert report.routed_concept == 1

    text = target.read_text(encoding="utf-8")
    # Original content preserved.
    assert "Plays chess on Tuesdays." in text
    # Merge section appended with today's date.
    assert f"## Update {today}" in text
    assert "Lives in Oregon." in text


def test_concept_same_folder_genuine_collision_renames_existing(
    vault: pathlib.Path,
) -> None:
    """Different ``filename`` deriving the same slug as an existing
    note → existing renamed to ``-v2.md``, new note written as
    ``slug.md``. The two distinct sources are preserved instead of
    being silently merged (the old behavior welded them together)."""
    target_dir = vault / "cortex-memory" / "projects"
    target_dir.mkdir(parents=True, exist_ok=True)
    existing = target_dir / "alice-body.md"
    existing.write_text(
        "---\ntitle: Alice Body (original)\ntags: [project]\ncreated: 2026-04-01\n---\n\n"
        "# Alice Body (original)\n\nOriginal-source content.\n",
        encoding="utf-8",
    )
    # No matching ``.consumed/<date>/alice-body.md`` — this is a
    # genuine collision, not a retry.

    _drop_note(
        vault,
        "alice-body.md",
        "---\ntag: project\ntitle: Alice Body (new source)\n---\n\nDifferent source content.\n",
    )
    report = stage_b.run(vault)
    assert report.routed_concept == 1

    # Existing renamed to -v2.md, preserving original content.
    renamed = target_dir / "alice-body-v2.md"
    assert renamed.is_file()
    renamed_text = renamed.read_text(encoding="utf-8")
    assert "Original-source content." in renamed_text
    assert "title: Alice Body (original)" in renamed_text

    # New note occupies the bare slug.
    new = target_dir / "alice-body.md"
    assert new.is_file()
    new_text = new.read_text(encoding="utf-8")
    assert "Different source content." in new_text
    assert "title: Alice Body (new source)" in new_text
    # No silent merge: the new file does NOT carry the original body.
    assert "Original-source content." not in new_text


def test_concept_cross_folder_collision_renames_in_existing_folder(
    vault: pathlib.Path,
) -> None:
    """An existing note with the same slug in a DIFFERENT concept
    folder → that note is renamed in-place to ``-v2.md`` (NOT moved
    across folders); the new note is written as ``slug.md`` in the
    requested folder."""
    # Seed a colliding slug in ``reference/`` (existing).
    ref_dir = vault / "cortex-memory" / "reference"
    ref_dir.mkdir(parents=True, exist_ok=True)
    cross_existing = ref_dir / "shared-slug.md"
    cross_existing.write_text(
        "---\ntitle: Shared Slug (in reference)\ntags: [reference]\ncreated: 2026-04-01\n---\n\n"
        "# Shared Slug\n\nReference-folder content.\n",
        encoding="utf-8",
    )

    # Drop an inbox note that routes to ``projects/`` with the same slug.
    _drop_note(
        vault,
        "shared-slug.md",
        "---\ntag: project\ntitle: Shared Slug (in projects)\n---\n\nProjects-folder content.\n",
    )
    report = stage_b.run(vault)
    assert report.routed_concept == 1

    # Existing renamed IN ITS OWN folder (reference/), not moved.
    renamed_in_reference = ref_dir / "shared-slug-v2.md"
    assert renamed_in_reference.is_file()
    assert "Reference-folder content." in renamed_in_reference.read_text(encoding="utf-8")
    # The old slug.md in reference/ is gone (renamed away).
    assert not (ref_dir / "shared-slug.md").is_file()

    # New note written in the requested folder (projects/) at the bare slug.
    new_in_projects = vault / "cortex-memory" / "projects" / "shared-slug.md"
    assert new_in_projects.is_file()
    assert "Projects-folder content." in new_in_projects.read_text(encoding="utf-8")
    # The new file was NOT auto-renamed to -v2.
    assert not (vault / "cortex-memory" / "projects" / "shared-slug-v2.md").is_file()


def test_concept_multi_collision_picks_next_available_suffix(
    vault: pathlib.Path,
) -> None:
    """If ``slug-v2.md`` already exists, the rename picks ``slug-v3.md``.
    Same-folder genuine collision, but the v2 slot is taken from a
    prior collision round."""
    target_dir = vault / "cortex-memory" / "projects"
    target_dir.mkdir(parents=True, exist_ok=True)
    existing = target_dir / "shared.md"
    existing.write_text(
        "---\ntitle: Shared (current head)\ntags: [project]\ncreated: 2026-05-01\n---\n\n"
        "# Shared\n\nCurrent-head content.\n",
        encoding="utf-8",
    )
    # v2 already taken from a prior collision.
    (target_dir / "shared-v2.md").write_text(
        "---\ntitle: Shared (v2)\ntags: [project]\ncreated: 2026-04-15\n---\n\n"
        "# Shared\n\nPrior v2 content.\n",
        encoding="utf-8",
    )

    _drop_note(
        vault,
        "shared.md",
        "---\ntag: project\ntitle: Shared (newest)\n---\n\nNewest content.\n",
    )
    report = stage_b.run(vault)
    assert report.routed_concept == 1

    # Existing head renamed to v3 (since v2 was taken), v2 untouched.
    renamed_v3 = target_dir / "shared-v3.md"
    assert renamed_v3.is_file()
    assert "Current-head content." in renamed_v3.read_text(encoding="utf-8")

    v2_text = (target_dir / "shared-v2.md").read_text(encoding="utf-8")
    assert "Prior v2 content." in v2_text

    # Newest note holds the bare slug.
    new = target_dir / "shared.md"
    assert "Newest content." in new.read_text(encoding="utf-8")


def test_reference_candidate_routes_to_reference_folder(vault: pathlib.Path) -> None:
    """``tag: reference-candidate`` → new note under ``cortex-memory/reference/``.

    Speaking emits ``reference-candidate`` heavily; it should route to the same
    folder as the base ``reference`` tag rather than bouncing to ``.failed/``.
    """
    _drop_note(
        vault,
        "ssh-universal-password.md",
        "---\ntag: reference-candidate\ntitle: Universal SSH Password\n---\n\nBounce sshpass through aimax1 when alice container key is rejected.\n",
    )
    report = stage_b.run(vault)
    assert report.routed_concept == 1

    target = vault / "cortex-memory" / "reference" / "ssh-universal-password.md"
    assert target.is_file()
    text = target.read_text(encoding="utf-8")
    assert "title: Universal SSH Password" in text
    assert "Bounce sshpass through aimax1" in text


def test_feedback_self_routes_to_feedback_folder(vault: pathlib.Path) -> None:
    """``tag: feedback-self`` → new note under ``cortex-memory/feedback/``.

    Speaking emits ``feedback-self`` heavily; it should route to the same
    folder as the base ``feedback`` tag rather than bouncing to ``.failed/``.
    """
    _drop_note(
        vault,
        "feedback-no-walls-of-text.md",
        "---\ntag: feedback-self\ntitle: No Walls Of Text\n---\n\nSignal replies stay 1-3 sentences. Long narratives go in thinking notes.\n",
    )
    report = stage_b.run(vault)
    assert report.routed_concept == 1

    target = vault / "cortex-memory" / "feedback" / "feedback-no-walls-of-text.md"
    assert target.is_file()
    text = target.read_text(encoding="utf-8")
    assert "title: No Walls Of Text" in text
    assert "Signal replies stay 1-3 sentences." in text


# ---------- target route ----------


def _seed_target_page(
    vault: pathlib.Path,
    folder: str,
    slug: str,
    *,
    title: str | None = None,
    updated: str = "2026-04-01",
    body: str = "Original page body.",
) -> pathlib.Path:
    """Drop a well-formed existing vault page for the target route to
    merge into."""
    target_dir = vault / "cortex-memory" / folder
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{slug}.md"
    title = title or slug
    target.write_text(
        (
            "---\n"
            f"title: {title}\n"
            f"tags: [{folder.rstrip('s')}]\n"
            "created: 2026-04-01\n"
            f"updated: {updated}\n"
            "last_accessed: 2026-04-01\n"
            "access_count: 0\n"
            "---\n"
            "\n"
            f"# {title}\n"
            "\n"
            f"{body}\n"
        ),
        encoding="utf-8",
    )
    return target


def test_target_frontmatter_resolves_and_merges(vault: pathlib.Path) -> None:
    """``target:`` frontmatter + existing target → dated Update section
    appended, ``updated:`` bumped, note consumed with ``became:``
    trailer pointing at the target."""
    target = _seed_target_page(
        vault, "reference", "cozyhem-deployment", title="CozyHem Deployment"
    )
    _drop_note(
        vault,
        "2026-08-28-020141-correction.md",
        (
            "---\n"
            "tag: correction\n"
            "target: cortex-memory/reference/cozyhem-deployment.md\n"
            "---\n"
            "\n"
            "Hot-reload is NOT universal in CozyHem. "
            "Only automations/light/*.yaml hot-reloads on the ~5s cycle.\n"
        ),
    )
    report = stage_b.run(vault)
    assert report.routed_target == 1
    assert report.routed_concept == 0
    assert report.unclassified == 0

    text = target.read_text(encoding="utf-8")
    today = datetime.date.today().isoformat()
    # Dated update section appended, filename provenance recorded.
    assert (
        f"## Update {today} (from 2026-08-28-020141-correction.md)" in text
    )
    assert "Hot-reload is NOT universal" in text
    # Original content preserved.
    assert "Original page body." in text
    # updated: bumped to today.
    assert f"updated: {today}" in text
    assert "updated: 2026-04-01" not in text

    # Note consumed (not moved to .failed/), trailer appended.
    consumed = _consumed_path(vault, "2026-08-28-020141-correction.md")
    assert consumed.is_file()
    consumed_text = consumed.read_text(encoding="utf-8")
    assert "became: [[cozyhem-deployment]] (update appended)" in consumed_text
    assert "processed_at:" in consumed_text
    assert "route: memory-worker stage_b target" in consumed_text


def test_target_body_line_fallback_resolves_and_merges(
    vault: pathlib.Path,
) -> None:
    """A ``Target: <path>`` line in the first ~10 body lines is the
    fallback channel when frontmatter has no ``target:`` field."""
    target = _seed_target_page(vault, "reference", "cozyhem-deployment")
    _drop_note(
        vault,
        "2026-08-28-013210-correction.md",
        (
            "---\n"
            "tag: correction\n"
            "---\n"
            "\n"
            "Third re-file of the CozyHem hot-reload correction.\n"
            "\n"
            "Target vault page (verified exists): "
            "cortex-memory/reference/cozyhem-deployment.md\n"
            "\n"
            "Body of the correction follows here.\n"
        ),
    )
    report = stage_b.run(vault)
    assert report.routed_target == 1

    text = target.read_text(encoding="utf-8")
    today = datetime.date.today().isoformat()
    assert f"## Update {today}" in text
    assert "Third re-file of the CozyHem hot-reload correction." in text


def test_target_unresolvable_falls_through_to_unclassified(
    vault: pathlib.Path,
) -> None:
    """``target:`` names a page that doesn't exist → route returns
    None → note falls through to unclassified. Safe failure: the
    memory worker does not synthesize a new page for a
    mis-declared target."""
    _drop_note(
        vault,
        "2026-08-28-nowhere.md",
        (
            "---\n"
            "tag: correction\n"
            "target: cortex-memory/reference/does-not-exist.md\n"
            "---\n"
            "\n"
            "This correction points at a nonexistent page.\n"
        ),
    )
    report = stage_b.run(vault)
    assert report.routed_target == 0
    assert report.unclassified == 1

    # Note moved to .failed/, surface written for thinking.
    assert _failed_path(vault, "2026-08-28-nowhere.md").exists()
    surfaces = list((vault / "inner" / "surface").glob("*-stage-b-unclassified-*.md"))
    assert len(surfaces) == 1


def test_target_frontmatter_wins_over_body_line(vault: pathlib.Path) -> None:
    """When both frontmatter ``target:`` and body ``Target:`` are
    present and disagree, frontmatter wins (primary channel)."""
    fm_target = _seed_target_page(
        vault, "reference", "cozyhem-deployment", title="CozyHem Deployment"
    )
    body_target = _seed_target_page(
        vault, "reference", "other-page", title="Other Page"
    )
    _drop_note(
        vault,
        "2026-08-30-mixed.md",
        (
            "---\n"
            "tag: correction\n"
            "target: cortex-memory/reference/cozyhem-deployment.md\n"
            "---\n"
            "\n"
            "Target: cortex-memory/reference/other-page.md\n"
            "\n"
            "Content that must land on cozyhem-deployment, not other-page.\n"
        ),
    )
    report = stage_b.run(vault)
    assert report.routed_target == 1

    fm_text = fm_target.read_text(encoding="utf-8")
    assert "Content that must land on cozyhem-deployment" in fm_text

    # Body-target page was NOT touched.
    body_text = body_target.read_text(encoding="utf-8")
    assert "Content that must land on cozyhem-deployment" not in body_text
    assert "## Update" not in body_text


def test_target_correction_tag_with_target_merges(vault: pathlib.Path) -> None:
    """``tag: correction`` — previously a silently-unclassified tag —
    routes cleanly through the target rule when a resolvable target
    is declared. This is the primary incident-fix case."""
    target = _seed_target_page(vault, "reference", "cozyhem-deployment")
    _drop_note(
        vault,
        "2026-08-28-011337-correction.md",
        (
            "---\n"
            "tag: correction\n"
            "target: cortex-memory/reference/cozyhem-deployment.md\n"
            "---\n"
            "\n"
            "First-round correction body.\n"
        ),
    )
    report = stage_b.run(vault)
    assert report.routed_target == 1
    assert report.unclassified == 0

    text = target.read_text(encoding="utf-8")
    assert "First-round correction body." in text


def test_target_for_memory_worker_tag_no_target_is_unclassified(
    vault: pathlib.Path,
) -> None:
    """``tag: for-memory-worker`` without any target declaration →
    unclassified (safe failure — the tag alone doesn't authorize a
    write; the design keeps ``target absent`` as a thinking judgment
    call). Documents the deterministic outcome for the tag."""
    _drop_note(
        vault,
        "2026-08-28-012511-for-memory-worker.md",
        (
            "---\n"
            "tag: for-memory-worker\n"
            "---\n"
            "\n"
            "Some vague instructions for the memory worker with no target.\n"
        ),
    )
    report = stage_b.run(vault)
    assert report.routed_target == 0
    assert report.unclassified == 1
    assert _failed_path(
        vault, "2026-08-28-012511-for-memory-worker.md"
    ).exists()


def test_target_reference_tag_merges_instead_of_creating_duplicate(
    vault: pathlib.Path,
) -> None:
    """``tag: reference`` + resolvable target → merges into the target
    instead of creating a new timestamped ``reference/<filename>.md``.
    Verifies the target route runs BEFORE the concept route in the
    classification chain (design's key ordering decision)."""
    target = _seed_target_page(vault, "reference", "cozyhem-deployment")
    _drop_note(
        vault,
        "2026-08-30-091500-reference.md",
        (
            "---\n"
            "tag: reference\n"
            "target: cortex-memory/reference/cozyhem-deployment.md\n"
            "---\n"
            "\n"
            "Additional deployment reference content.\n"
        ),
    )
    report = stage_b.run(vault)
    assert report.routed_target == 1
    assert report.routed_concept == 0

    # Merged into the target — original page carries the update.
    text = target.read_text(encoding="utf-8")
    assert "Additional deployment reference content." in text
    # No duplicate atomic note was created under reference/.
    duplicate = vault / "cortex-memory" / "reference" / "2026-08-30-091500-reference.md"
    assert not duplicate.exists()


def test_target_write_acquires_vault_lock_exclusive(
    vault: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The target writer serializes access to the destination via
    :func:`vault_lock.acquire` in ``EXCLUSIVE`` mode, matching every
    other vault-mutating writer in ``alice_thinking`` (CLAUDE.md
    concurrency contract). Spy on the acquire call to prove the mode
    and target path."""
    target = _seed_target_page(vault, "reference", "cozyhem-deployment")
    from alice_thinking import vault_lock

    calls: list[tuple[pathlib.Path, vault_lock.LockMode]] = []
    real_acquire = vault_lock.acquire

    def spy_acquire(path, *, mode=vault_lock.LockMode.EXCLUSIVE, **kw):
        calls.append((path, mode))
        return real_acquire(path, mode=mode, **kw)

    monkeypatch.setattr(stage_b.vault_lock, "acquire", spy_acquire)

    _drop_note(
        vault,
        "2026-08-30-locked.md",
        (
            "---\n"
            "tag: correction\n"
            "target: cortex-memory/reference/cozyhem-deployment.md\n"
            "---\n"
            "\n"
            "Correction body.\n"
        ),
    )
    report = stage_b.run(vault)
    assert report.routed_target == 1

    assert len(calls) == 1
    locked_path, locked_mode = calls[0]
    assert locked_path == target
    assert locked_mode is vault_lock.LockMode.EXCLUSIVE


# ---------- conflict-candidate route ----------


def test_conflict_candidate_writes_to_conflicts(vault: pathlib.Path) -> None:
    """``tag: conflict-candidate`` → conflicts/ entry."""
    _drop_note(
        vault,
        "stale-cache-conflict.md",
        "---\ntag: conflict-candidate\ntitle: Stale cache vs realtime API\n---\n\n"
        "Vault says cache is authoritative; API returns fresher state.\n",
    )
    report = stage_b.run(vault)
    assert report.routed_conflict == 1

    today = datetime.date.today().isoformat()
    target = vault / "cortex-memory" / "conflicts" / f"{today}-stale-cache-conflict.md"
    assert target.is_file()
    text = target.read_text(encoding="utf-8")
    assert "status: open" in text
    assert "Vault says cache is authoritative" in text


# ---------- noise route ----------


def test_noise_drops_to_daily_oneliner(vault: pathlib.Path) -> None:
    """``route: noise`` → daily one-liner, no events.jsonl write."""
    _drop_note(
        vault,
        "2026-06-01-motion-batch-1.md",
        "---\nroute: noise\ntags: [motion-pipeline, lobe-observation]\n---\n\n"
        "motion-pipeline — batch of 7 motion event(s) in Master Closet.\n",
    )
    report = stage_b.run(vault)
    assert report.routed_noise == 1

    body = _read_daily(vault)
    assert "noise:" in body
    # Noise does NOT touch events.jsonl.
    assert not (vault / "memory" / "events.jsonl").exists()


# ---------- unclassified route ----------


def test_unclassified_writes_surface_and_moves_to_failed(vault: pathlib.Path) -> None:
    """No matching rule → conflict-candidate surface in ``inner/surface/``
    AND the note moves to ``.failed/`` so the surface doesn't re-emit
    on the next tick."""
    _drop_note(
        vault,
        "weird-thought.md",
        "---\ntag: musings\n---\n\nWonder if the vault should grow organically or be pruned aggressively.\n",
    )
    report = stage_b.run(vault)
    assert report.unclassified == 1

    surface_dir = vault / "inner" / "surface"
    assert surface_dir.is_dir()
    surfaces = list(surface_dir.glob("*-stage-b-unclassified-*.md"))
    assert len(surfaces) == 1
    surface_text = surfaces[0].read_text(encoding="utf-8")
    assert "type: conflict-candidate" in surface_text
    assert "source: memory-worker" in surface_text
    assert "stage: B" in surface_text
    assert "weird-thought" in surface_text

    # Note moved to .failed/, not .consumed/.
    assert _failed_path(vault, "weird-thought.md").exists()
    assert not _consumed_path(vault, "weird-thought.md").exists()


def test_no_tag_at_all_is_unclassified(vault: pathlib.Path) -> None:
    """Per the design: a note with no ``tag`` and no body markers
    is unclassified — don't infer concept routing from body text."""
    _drop_note(
        vault,
        "untagged.md",
        "Just a free-form note with no frontmatter.\n",
    )
    report = stage_b.run(vault)
    assert report.unclassified == 1


# ---------- malformed frontmatter ----------


def test_malformed_frontmatter_moves_to_failed(
    vault: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A frontmatter-parser exception moves the note to ``.failed/``
    rather than crashing the drain."""

    # Force the parser to raise so we exercise the malformed branch
    # without depending on yaml_lite's tolerance (yaml_lite is
    # intentionally permissive).
    def boom(text: str):  # noqa: ANN001
        raise ValueError("simulated parser crash")

    monkeypatch.setattr(stage_b, "split_frontmatter", boom)

    _drop_note(
        vault,
        "broken.md",
        "---\nnot: real: yaml: maybe\n---\n\nContent\n",
    )
    with caplog.at_level("WARNING"):
        report = stage_b.run(vault)

    assert report.malformed == 1
    assert _failed_path(vault, "broken.md").exists()
    assert not (vault / "inner" / "notes" / "broken.md").exists()


# ---------- mid-routing failure leaves note in inbox ----------


def test_writer_failure_leaves_note_in_inbox(
    vault: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the per-route writer raises after classification, the note
    stays in the inbox and is NOT renamed into ``.consumed/``. The
    next tick will retry."""
    _drop_note(
        vault,
        "2026-06-01-active.md",
        "---\ntag: activity\n---\n\nGenerative work, no surface.\n",
    )

    def explode(*_a, **_kw):
        raise OSError("simulated disk full")

    monkeypatch.setattr(stage_b, "_write_activity", explode)

    report = stage_b.run(vault)
    assert report.errors == 1
    assert report.routed_activity == 0
    # Note still in inbox.
    assert (vault / "inner" / "notes" / "2026-06-01-active.md").is_file()
    # Nothing in .consumed/.
    assert not _consumed_path(vault, "2026-06-01-active.md").exists()


# ---------- atomic rename idempotency ----------


def test_consume_overwrites_pre_existing_target(vault: pathlib.Path) -> None:
    """A leftover ``.consumed/<today>/<name>`` from a partial prior
    run gets overwritten by :func:`os.replace`. The newer routing
    output wins; the older consumed copy is no more authoritative."""
    today = datetime.date.today().isoformat()
    stale_consumed_dir = vault / "inner" / "notes" / ".consumed" / today
    stale_consumed_dir.mkdir(parents=True, exist_ok=True)
    (stale_consumed_dir / "2026-06-01-active.md").write_text(
        "stale leftover content\n", encoding="utf-8"
    )

    _drop_note(
        vault,
        "2026-06-01-active.md",
        "---\ntag: activity\n---\n\nFresh activity body, latest content wins.\n",
    )

    report = stage_b.run(vault)
    assert report.routed_activity == 1
    # The leftover got overwritten with the freshly-consumed copy.
    consumed = _consumed_path(vault, "2026-06-01-active.md")
    assert consumed.is_file()
    text = consumed.read_text(encoding="utf-8")
    assert "Fresh activity body" in text
    assert "stale leftover content" not in text


# ---------- daily auto-creation ----------


def test_daily_is_created_on_first_append(vault: pathlib.Path) -> None:
    """No daily exists for today → Stage B creates it on first
    write, with frontmatter matching the vault convention."""
    today = datetime.date.today().isoformat()
    daily = vault / "cortex-memory" / "dailies" / f"{today}.md"
    assert not daily.exists()

    _drop_note(
        vault,
        "0-activity.md",
        "---\ntag: activity\n---\n\n14:00 EDT — Inbox drain.\n",
    )
    report = stage_b.run(vault)
    assert report.routed_activity == 1
    assert daily.is_file()
    text = daily.read_text(encoding="utf-8")
    # Frontmatter present.
    assert text.startswith("---\n")
    assert f"title: {today}" in text
    assert "tags: [daily]" in text
    assert f"created: {today}" in text
    # Body present.
    assert f"# {today}" in text
    assert "Inbox drain." in text


# ---------- scan skips ----------


def test_scan_skips_dotfiles_and_subdirs(vault: pathlib.Path) -> None:
    """The inbox scanner ignores dotfiles, ``.consumed/``,
    ``.failed/``, non-``.md`` files, and subdirectories."""
    inbox = vault / "inner" / "notes"
    (inbox / ".gitkeep").write_text("", encoding="utf-8")
    (inbox / "not-markdown.txt").write_text("hi", encoding="utf-8")
    (inbox / "noise").mkdir()
    (inbox / "noise" / "should-be-ignored.md").write_text(
        "---\ntag: activity\n---\n\nNested.\n", encoding="utf-8"
    )

    # One legitimate inbox note alongside the noise.
    _drop_note(
        vault,
        "good.md",
        "---\ntag: activity\n---\n\nReal entry.\n",
    )

    report = stage_b.run(vault)
    assert report.scanned == 1
    assert report.routed_activity == 1


# ---------- sm-skip route ----------
#
# SM dispatcher hint notes (``kind: sm-*``) are a cue for thinking's
# wake-drain lane, NOT the memory worker. The sm-skip rule is
# first-position in the classifier chain: match on ``kind:`` string,
# return a no-op route whose dispatch leaves the note in
# ``inner/notes/`` untouched. Design:
# ``research/2026-08-31-memory-worker-sm-kind-skip-rule.md``.


def test_route_sm_skip_matches_sm_needs_study_kind() -> None:
    """``kind: sm-needs-study`` triggers the skip rule."""
    route = stage_b._route_sm_skip({"kind": "sm-needs-study"}, "any body")
    assert route is not None
    assert route.kind == "sm-skip"
    assert route.payload == {}


def test_route_sm_skip_matches_any_sm_prefix() -> None:
    """Any ``kind: sm-<anything>`` string matches — the rule covers
    future SM hint kinds the dispatcher may introduce."""
    for kind_value in ("sm-foo", "sm-bar-baz", "sm-", "sm-x"):
        route = stage_b._route_sm_skip({"kind": kind_value}, "")
        assert route is not None, f"expected match for kind={kind_value!r}"
        assert route.kind == "sm-skip"


def test_route_sm_skip_rejects_missing_kind() -> None:
    """No ``kind:`` field → ``None`` (fall-through)."""
    assert stage_b._route_sm_skip({}, "body") is None
    assert stage_b._route_sm_skip({"tag": "activity"}, "body") is None


def test_route_sm_skip_rejects_non_string_kind() -> None:
    """A non-string ``kind:`` value (list, int, None) → ``None``.
    Mirrors the other routers' isinstance-string guard; keeps the
    rule from crashing on malformed frontmatter."""
    for bad in ([None], 42, {"nested": "sm-foo"}, None, True):
        assert stage_b._route_sm_skip({"kind": bad}, "") is None


def test_route_sm_skip_rejects_non_sm_kind() -> None:
    """``kind:`` present but not starting with ``sm-`` → ``None``.
    This guarantees the rule doesn't steal non-SM dispatcher kinds."""
    for value in ("needs-study", "note", "SM-needs-study", " sm-needs-study", ""):
        assert stage_b._route_sm_skip({"kind": value}, "") is None


def test_sm_hint_note_remains_in_inbox(vault: pathlib.Path) -> None:
    """End-to-end: an SM hint note in ``inner/notes/`` is NOT
    consumed, NOT failed, no surface written, no daily appended.
    The DrainReport counter advances; nothing else does."""
    today = datetime.date.today().isoformat()
    _drop_note(
        vault,
        "sm-needs-study-issue912.md",
        (
            "---\n"
            "kind: sm-needs-study\n"
            "issue: 912\n"
            "title: Example study hint\n"
            "labels: [art:code, sm:needs_study]\n"
            "source: alice-sm-dispatcher\n"
            "---\n"
            "\n"
            "# Issue #912: Example study hint\n"
            "\n"
            "design this\n"
        ),
    )

    report = stage_b.run(vault)

    # Counters.
    assert report.scanned == 1
    assert report.skipped_sm == 1
    assert report.unclassified == 0
    assert report.routed_activity == 0
    assert report.routed_event == 0
    assert report.routed_target == 0
    assert report.routed_concept == 0
    assert report.routed_conflict == 0
    assert report.routed_noise == 0
    assert report.malformed == 0
    assert report.errors == 0

    # Note still in inbox — not moved to .consumed/ or .failed/.
    assert (vault / "inner" / "notes" / "sm-needs-study-issue912.md").is_file()
    assert not _consumed_path(vault, "sm-needs-study-issue912.md").exists()
    assert not _failed_path(vault, "sm-needs-study-issue912.md").exists()

    # No surface written.
    surface_dir = vault / "inner" / "surface"
    if surface_dir.exists():
        assert list(surface_dir.glob("*.md")) == []

    # No daily appended / created.
    daily = vault / "cortex-memory" / "dailies" / f"{today}.md"
    assert not daily.exists()

    # No events.jsonl append.
    events_jsonl = vault / "memory" / "events.jsonl"
    if events_jsonl.exists():
        assert events_jsonl.read_text(encoding="utf-8") == ""


def test_sm_skip_wins_over_routable_tag(vault: pathlib.Path) -> None:
    """Precedence: a note that carries BOTH ``kind: sm-needs-study``
    AND a routable tag (e.g. ``tag: for-thinking``) still routes to
    ``sm-skip``. First-position in the classifier chain is the
    structural guarantee against the race documented in the design."""
    _drop_note(
        vault,
        "sm-needs-study-with-for-thinking.md",
        (
            "---\n"
            "kind: sm-needs-study\n"
            "tag: for-thinking\n"
            "issue: 913\n"
            "title: Both-fields study hint\n"
            "---\n"
            "\n"
            "# Issue #913: Both-fields study hint\n"
            "\n"
            "design this too\n"
        ),
    )

    report = stage_b.run(vault)

    assert report.skipped_sm == 1
    assert report.routed_concept == 0
    assert report.unclassified == 0

    # Note still in inbox.
    assert (vault / "inner" / "notes" / "sm-needs-study-with-for-thinking.md").is_file()
    assert not _consumed_path(vault, "sm-needs-study-with-for-thinking.md").exists()
    assert not _failed_path(vault, "sm-needs-study-with-for-thinking.md").exists()

    # No for-thinking atomic note was created either.
    research_dir = vault / "cortex-memory" / "research"
    if research_dir.exists():
        assert list(research_dir.glob("*.md")) == []


def test_drain_report_skipped_sm_in_dict() -> None:
    """``DrainReport.to_dict()`` includes the ``skipped_sm`` counter
    so the heartbeat event emits it."""
    report = stage_b.DrainReport()
    d = report.to_dict()
    assert "skipped_sm" in d
    assert d["skipped_sm"] == 0


@pytest.mark.parametrize(
    "tag, folder",
    [("design-decision", "projects"), ("decision", "projects"), ("research", "research"), ("idea", "research"),
     ("observation", "research"), ("correction", "projects"), ("something-new", "projects")],
)
def test_her_own_notes_are_filed_whatever_their_tag(vault: pathlib.Path, tag: str, folder: str) -> None:
    """``append_note`` takes any tag. A note must not end in ``.failed/`` because of it."""
    _drop_note(
        vault, f"2026-12-30-174601-{tag}.md",
        f"---\ntag: {tag}\ntitle: Off by default\nnote_type: fleeting\nring: contributors\n---\n\nThinking is off by default.\n",
    )
    report = stage_b.run(vault)
    assert (report.routed_concept, report.unclassified) == (1, 0)
    text = (vault / "cortex-memory" / folder / f"2026-12-30-174601-{tag}.md").read_text(encoding="utf-8")
    assert "Thinking is off by default." in text
    assert "ring: contributors" in text


@pytest.mark.parametrize("tag, body", [("correction", "Target: no-such-page\n\nIt is on."), ("pending-verify", "Look at this.")])
def test_a_page_that_is_not_there_and_what_waits_for_somebody_still_come_back(
    vault: pathlib.Path, tag: str, body: str
) -> None:
    _drop_note(vault, "n.md", f"---\ntag: {tag}\ntitle: T\nnote_type: fleeting\n---\n\n{body}\n")
    assert stage_b.run(vault).unclassified == 1
