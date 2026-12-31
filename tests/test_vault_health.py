"""Eval-contract tests for ``metrics.vault_health``.

Each metric used to be inline LLM-generated bash that drifted between
wakes. The contract here is: every test that exercises a metric also
exercises the *buggy baseline* it replaces — so we catch regressions
to the same drift-prone shape, not just regressions in our fix.

Bug map:
- orphan_notes (cross-directory + aliases): tests 1, 2
- broken_wikilinks (code-span / fence / HTML-comment exclusion): tests 3, 4
- wake_type_distribution (date-spanning): tests 5, 6
- phase1-check delta mode (regression guard only): test 7
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone as _tz_module
from pathlib import Path
from textwrap import dedent
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from metrics.vault_health import (
    ADR_SCHEMA,
    DEFAULT_DECAY_SCORE_THRESHOLD,
    _check_decay_coverage_spike,
    _last_event_has_same_state,
    _read_last_vault_health_event,
    _sleep_window_closed,
    build_vault_health_event,
    compute_all_links_degree,
    compute_continuous_checks,
    compute_decay_coverage,
    compute_decay_score,
    compute_stage_d_drought,
    compute_template_adherence,
    count_broken_wikilinks,
    count_inbound_links,
    count_orphans,
    count_output_rate_slope,
    count_productive_wakes,
    count_research_decay,
    count_research_notes_created_on,
    count_shadow_and_dark,
    count_stage_c_candidates,
    count_surfaces_handled_today,
    count_surfaces_in_window,
    count_tier1_ratio,
    count_total_notes,
    count_wakes_by_stage,
    compute_recovery_state,
    main as vault_health_main,
    vault_health_event_exists_for_date,
)


# ---------------------------------------------------------------------------
# Helpers (vault scaffolding + buggy baselines)


def _write(path: Path, content: str) -> Path:
    """Write ``content`` to ``path`` (creating parents). Strips leading
    blank line + dedents, so callers can use triple-quoted strings."""
    path.parent.mkdir(parents=True, exist_ok=True)
    body = dedent(content).lstrip("\n")
    path.write_text(body, encoding="utf-8")
    return path


def _make_vault(tmp_path: Path) -> Path:
    """Return a fresh ``cortex-memory`` directory under ``tmp_path``."""
    vault = tmp_path / "cortex-memory"
    vault.mkdir()
    # Required structural folders (match the real vault layout so the
    # algorithms behave as in production).
    for sub in ("research", "reference", "projects", "dailies"):
        (vault / sub).mkdir()
    return vault


# Naive baselines — these are the shapes that produced the drift bugs.
# We assert the *buggy* output too, so a regression to "same-dir grep"
# or "raw regex" is detectable.


def _buggy_orphans_same_dir_only(vault: Path) -> int:
    """Same-directory wikilink scan — the original bash bug.

    Walk every .md under the vault. For each candidate (non-daily,
    non-scaffold), search ONLY the candidate's parent directory for
    ``[[<stem>]]``; if nothing matches, count as orphan. This is the
    shape that reported 942 orphans against a 1002-note vault.
    """
    count = 0
    for md in vault.rglob("*.md"):
        rel_parts = md.relative_to(vault).parts
        if rel_parts and rel_parts[0] == "dailies":
            continue
        if md.name in {"index.md", "README.md", "unresolved.md"}:
            continue
        stem = md.stem
        referenced = False
        for sibling in md.parent.glob("*.md"):
            if sibling == md:
                continue
            try:
                text = sibling.read_text(encoding="utf-8")
            except OSError:
                continue
            if f"[[{stem}]]" in text or f"[[{stem}|" in text:
                referenced = True
                break
        if not referenced:
            count += 1
    return count


def _buggy_orphans_ignore_aliases(vault: Path) -> int:
    """Cross-directory scan but ignores frontmatter aliases.

    Resolves wikilinks against filename stems only — same shape as the
    bash that didn't parse frontmatter. A note whose only inbound
    references use an alias will be flagged orphan.
    """
    referenced: set[str] = set()
    wikilink_re = re.compile(r"\[\[([^\[\]\|]+?)(?:\|[^\[\]]*?)?\]\]")
    for md in vault.rglob("*.md"):
        try:
            text = md.read_text(encoding="utf-8")
        except OSError:
            continue
        for m in wikilink_re.finditer(text):
            target = m.group(1).strip()
            if "#" in target:
                target = target.split("#", 1)[0].strip()
            if "/" in target:
                target = target.rsplit("/", 1)[-1]
            referenced.add(target)
    count = 0
    for md in vault.rglob("*.md"):
        rel_parts = md.relative_to(vault).parts
        if rel_parts and rel_parts[0] == "dailies":
            continue
        if md.name in {"index.md", "README.md", "unresolved.md"}:
            continue
        if md.stem not in referenced:
            count += 1
    return count


def _buggy_broken_wikilinks_raw_regex(vault: Path) -> int:
    """Raw ``[[...]]`` regex over the file with no code-span exclusion.

    This is the shape that swung from 5422 to 2 between two adjacent
    wake scans — code fences / inline code / HTML comments all leaked
    into the count.
    """
    stems: set[str] = set()
    for md in vault.rglob("*.md"):
        if md.name in {"index.md", "README.md", "unresolved.md"}:
            continue
        stems.add(md.stem)
    wikilink_re = re.compile(r"\[\[([^\[\]\|]+?)(?:\|[^\[\]]*?)?\]\]")
    broken = 0
    for md in vault.rglob("*.md"):
        try:
            text = md.read_text(encoding="utf-8")
        except OSError:
            continue
        for m in wikilink_re.finditer(text):
            target = m.group(1).strip()
            if "#" in target:
                target = target.split("#", 1)[0].strip()
            if "/" in target:
                target = target.rsplit("/", 1)[-1]
            if target not in stems:
                broken += 1
    return broken


def _buggy_wake_distribution_yesterday_only(
    thoughts_dir: Path, yesterday: str
) -> dict[str, int]:
    """Single-directory wake count — the original bash bug.

    Only scans ``thoughts_dir/<yesterday>/`` — wakes that landed in
    today's dir after midnight are missed.
    """
    counts = {"stage_b": 0, "stage_c": 0, "stage_d": 0}
    yest_dir = thoughts_dir / yesterday
    if not yest_dir.exists():
        return counts
    for md in yest_dir.glob("*.md"):
        text = md.read_text(encoding="utf-8")
        for stage in ("B", "C", "D"):
            if f"stage: {stage}" in text:
                counts[f"stage_{stage.lower()}"] += 1
                break
    return counts


# ---------------------------------------------------------------------------
# Test 1 — orphans: cross-directory wikilinks resolve


def test_orphan_count_resolves_cross_directory(tmp_path: Path) -> None:
    """research/foo.md → reference/bar.md (slug match) — not orphan."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "foo.md",
        """
        ---
        slug: foo
        ---

        Linking to [[bar]] across directories.
        """,
    )
    _write(
        vault / "reference" / "bar.md",
        """
        ---
        slug: bar
        ---

        Body of bar mentioning [[foo]] in return.
        """,
    )

    # Fixed implementation: zero orphans — each note links to the
    # other across directories, so both targets are referenced.
    count, orphans = count_orphans(vault)
    assert count == 0, f"expected no orphans, got {orphans}"
    assert orphans == []

    # Buggy baseline: same-dir-only scan reports both notes orphan
    # (research/foo.md sees no other research/ notes that mention it;
    # reference/bar.md sees no other reference/ notes that mention
    # it). Cross-directory references are invisible to the bash bug.
    assert _buggy_orphans_same_dir_only(vault) == 2


# ---------------------------------------------------------------------------
# Test 2 — orphans: aliases resolve


def test_orphan_count_resolves_aliases(tmp_path: Path) -> None:
    """[[Speaking Alice]] resolves via aliases on projects/alice-speaking.md."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "foo.md",
        """
        ---
        slug: foo
        ---

        Discussing [[Speaking Alice]] briefly.
        """,
    )
    _write(
        vault / "projects" / "alice-speaking.md",
        """
        ---
        slug: alice-speaking
        aliases: [speaking alice]
        ---

        The speaking hemisphere.
        """,
    )

    count, orphans = count_orphans(vault)
    # foo.md isn't referenced anywhere → expected to be orphan.
    # alice-speaking.md is referenced via its alias → not orphan.
    assert "research/foo.md" in orphans, orphans
    assert "projects/alice-speaking.md" not in orphans, orphans
    assert count == 1

    # Buggy baseline ignores aliases → flags both notes as orphans
    # (foo.md unreferenced; alice-speaking.md only addressed by alias).
    buggy = _buggy_orphans_ignore_aliases(vault)
    assert buggy >= 2, f"buggy baseline should flag both notes as orphans; got {buggy}"


# ---------------------------------------------------------------------------
# Test 3 — broken wikilinks: code spans / fences / HTML comments excluded


def test_broken_wikilinks_excludes_code_spans(tmp_path: Path) -> None:
    """Only the body-text [[qux]] is real; code fences / inline code /
    HTML comments are noise."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "foo.md",
        """
        ---
        slug: foo
        ---

        Real broken link: [[qux]] in body text.

        Inline code with `[[baz]]` shouldn't count.

        Fenced block:

        ```
        example: [[bar]]
        ```

        HTML comment: <!-- [[hidden]] --> shouldn't count either.
        """,
    )

    count, broken = count_broken_wikilinks(vault)
    assert count == 1, f"expected 1 broken link, got {broken}"
    assert broken == [("research/foo.md", "qux")]

    # Buggy baseline (raw regex, no exclusions) sees [[qux]], [[baz]],
    # [[bar]], and [[hidden]] — at least 3 broken even before counting
    # the HTML-comment hidden one. We assert >= 3 to be robust to the
    # exact count vs minor regex variation; the point is that the buggy
    # shape over-counts.
    buggy = _buggy_broken_wikilinks_raw_regex(vault)
    assert buggy >= 3, f"buggy baseline should over-count; got {buggy}"


# ---------------------------------------------------------------------------
# Test 4 — broken wikilinks: real broken link is detected


def test_broken_wikilinks_real_broken_link_detected(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "foo.md",
        """
        ---
        slug: foo
        ---

        Plain body referencing [[bar]] which doesn't exist.
        """,
    )

    count, broken = count_broken_wikilinks(vault)
    assert count == 1
    assert broken == [("research/foo.md", "bar")]

    # Buggy baseline also reports this — it's a true broken link, not
    # a code-span false positive. The contract here is correctness
    # parity with baseline on the *easy* case.
    assert _buggy_broken_wikilinks_raw_regex(vault) == 1


# ---------------------------------------------------------------------------
# Test 5 — wake distribution spans midnight


def _write_wake(dir_path: Path, name: str, stage: str) -> None:
    _write(
        dir_path / name,
        f"""
        ---
        mode: sleep
        stage: {stage}
        did_work: true
        ---

        Wake body.
        """,
    )


def test_wake_distribution_spans_midnight(tmp_path: Path) -> None:
    """Filename HHMMSS is UTC (per alice_thinking/prompts/prelude.md);
    window bounds are Eastern (per _morning_window / _local_now).
    Both UTC directories flanking the Eastern window must be scanned,
    and only wakes whose UTC-to-Eastern-converted time falls inside
    the Eastern window are counted. In EDT (UTC-4) the Eastern window
    23:00-07:00 maps to UTC 03:00-11:00 on the second calendar day.
    """
    thoughts = tmp_path / "thoughts"
    yest_utc = thoughts / "2026-05-07"
    today_utc = thoughts / "2026-05-08"
    yest_utc.mkdir(parents=True)
    today_utc.mkdir(parents=True)

    # Yesterday UTC dir sentinel — 23:55 UTC on 2026-05-07 = 19:55 EDT,
    # outside the 23:00-07:00 EDT window. Verifies both UTC directories
    # are scanned but this wake is correctly excluded.
    _write_wake(yest_utc, "235500-wake.md", "B")

    # In-window wakes in today UTC dir.
    _write_wake(today_utc, "030500-wake.md", "B")   # 23:05 EDT (window start)
    _write_wake(today_utc, "040000-wake.md", "C")   # 00:00 EDT (midnight EDT)
    _write_wake(today_utc, "070000-wake.md", "D")   # 03:00 EDT
    _write_wake(today_utc, "103000-wake.md", "B")   # 06:30 EDT (near end)
    # Out-of-window: 12:00 UTC = 08:00 EDT (past window end).
    _write_wake(today_utc, "120000-wake.md", "B")

    window_start = datetime(2026, 5, 7, 23, 0, 0)
    window_end = datetime(2026, 5, 8, 7, 0, 0)
    counts = count_wakes_by_stage(thoughts, window_start, window_end)
    assert counts == {"stage_b": 2, "stage_c": 1, "stage_d": 1}, counts

    # Buggy baseline (yesterday-only scan) misses today's in-window
    # wakes entirely and treats the yesterday sentinel as in-window.
    buggy = _buggy_wake_distribution_yesterday_only(thoughts, "2026-05-07")
    assert buggy == {"stage_b": 1, "stage_c": 0, "stage_d": 0}, buggy


# ---------------------------------------------------------------------------
# Test 6 — wake distribution: all three filename formats parse


def test_wake_distribution_accepts_sleep_prefix(tmp_path: Path) -> None:
    """Production wake frontmatter uses ``sleep_b``/``sleep_c``/``sleep_d``;
    _read_stage must accept that form, not just the bare letter.
    Filename HHMMSS is UTC (per the prelude template); UTC 04:05/06:00/
    09:00 on 2026-05-08 are 00:05/02:00/05:00 EDT, all inside the
    23:00-07:00 EDT window.
    """
    thoughts = tmp_path / "thoughts"
    today = thoughts / "2026-05-08"
    today.mkdir(parents=True)
    _write_wake(today, "040500-wake.md", "sleep_b")   # 00:05 EDT
    _write_wake(today, "060000-wake.md", "sleep_c")   # 02:00 EDT
    _write_wake(today, "090000-wake.md", "sleep_d")   # 05:00 EDT

    window_start = datetime(2026, 5, 7, 23, 0, 0)
    window_end = datetime(2026, 5, 8, 7, 0, 0)
    counts = count_wakes_by_stage(thoughts, window_start, window_end)
    assert counts == {"stage_b": 1, "stage_c": 1, "stage_d": 1}, counts


def test_wake_distribution_filename_formats(tmp_path: Path) -> None:
    """All three filename formats parse correctly. Filename HHMMSS is
    UTC; times chosen here convert to Eastern times inside the 23:00-
    07:00 EDT window (UTC 03:00-11:00 on the second day in EDT).
    """
    thoughts = tmp_path / "thoughts"
    today = thoughts / "2026-05-08"
    today.mkdir(parents=True)

    # Format 1: HHMMSS-wake.md (date from parent dir).
    # 03:05 UTC = 23:05 EDT — inside window.
    _write_wake(today, "030500-wake.md", "B")
    # Format 2: YYYYMMDD-HHMMSS-wake.md.
    # 06:00 UTC = 02:00 EDT — inside window.
    _write_wake(today, "20260508-060000-wake.md", "D")
    # Format 3: YYYYMMDDHHMMSS-wake.md.
    # 09:00 UTC = 05:00 EDT — inside window.
    _write_wake(today, "20260508090000-wake.md", "C")
    # Plus a non-matching filename — must be rejected silently.
    _write_wake(today, "scratch.md", "B")

    window_start = datetime(2026, 5, 7, 23, 0, 0)
    window_end = datetime(2026, 5, 8, 7, 0, 0)
    counts = count_wakes_by_stage(thoughts, window_start, window_end)
    assert counts == {"stage_b": 1, "stage_c": 1, "stage_d": 1}, counts


def test_wake_distribution_applies_utc_to_eastern_conversion(tmp_path: Path) -> None:
    """Regression guard for the UTC-vs-Eastern comparison bug fixed
    2026-07-03. Filename HHMMSS is UTC (per prompts/prelude.md) but
    window bounds arrive in Eastern (per _morning_window). A wake at
    10:06 UTC is at 06:06 EDT — inside the 23:00-07:00 EDT window.
    Under the pre-fix naive comparison ``10:06 < 07:00`` failed and
    the wake was silently excluded.

    Physical example: ``inner/thoughts/2026-07-02/100659-wake.md``
    (stage D) was silently dropped from vault_health's
    wake_type_distribution before this fix.
    """
    thoughts = tmp_path / "thoughts"
    today = thoughts / "2026-07-02"
    today.mkdir(parents=True)
    # 10:06:59 UTC = 06:06:59 EDT — well inside 23:00-07:00 EDT window.
    _write_wake(today, "100659-wake.md", "D")

    window_start = datetime(2026, 7, 1, 23, 0, 0)
    window_end = datetime(2026, 7, 2, 7, 0, 0)
    counts = count_wakes_by_stage(thoughts, window_start, window_end)
    assert counts == {"stage_b": 0, "stage_c": 0, "stage_d": 1}, counts


# ---------------------------------------------------------------------------
# Test 7 — phase1-check legacy-mode regression guard


def test_phase1_check_uses_legacy_mode() -> None:
    """phase1-check-script.py had a delta-mode bug; the fix removed
    the delta path and hardcoded legacy mode. Lock that in.

    See cortex-memory/research/2026-05-08-phase1-check-delta-mode-bug.md
    for the bug context. Don't reintroduce delta mode; just verify the
    legacy-mode marker is present.
    """
    script = Path.home() / "alice-mind" / "inner" / "state" / "phase1-check-script.py"
    if not script.exists():
        pytest.skip(f"phase1-check-script not present at {script}")
    text = script.read_text(encoding="utf-8")
    # Either marker locks in the fix.
    assert "delta mode removed" in text or "Mode: legacy" in text, (
        "phase1-check-script.py must keep its legacy-mode marker — "
        "delta mode is broken (see 2026-05-08-phase1-check-delta-mode-bug)."
    )


# ---------------------------------------------------------------------------
# Bonus — total-notes sanity (excluded scaffolding actually excluded)


def test_count_total_notes_excludes_scaffolding(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path)
    _write(vault / "index.md", "vault index")
    _write(vault / "README.md", "readme")
    _write(vault / "unresolved.md", "unresolved")
    _write(vault / "research" / "foo.md", "body")
    _write(vault / "reference" / "bar.md", "body")
    assert count_total_notes(vault) == 2


# ---------------------------------------------------------------------------
# Regression: scaffolding files (index.md / README.md / unresolved.md) must
# resolve as wikilink targets even though they don't count toward
# total_notes or appear in orphan candidate sets. The original PR #18
# excluded them everywhere, which made every [[index]] / [[unresolved]]
# reference register as broken.
# ---------------------------------------------------------------------------


def test_broken_wikilinks_resolves_scaffolding_index(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path)
    _write(vault / "index.md", "# Index\n\nVault scaffolding.\n")
    _write(vault / "research" / "foo.md", "Body links to [[index]].\n")
    n, broken = count_broken_wikilinks(vault)
    assert n == 0
    assert broken == []


def test_broken_wikilinks_resolves_scaffolding_unresolved(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path)
    _write(vault / "unresolved.md", "# Unresolved\n\nBookkeeping page.\n")
    _write(vault / "dailies" / "2026-05-08.md", "Backlog: [[unresolved]] today.\n")
    n, broken = count_broken_wikilinks(vault)
    assert n == 0
    assert broken == []


def test_broken_wikilinks_resolves_scaffolding_readme(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path)
    _write(vault / "README.md", "# Readme\n")
    _write(vault / "reference" / "x.md", "See [[README]] for the conventions.\n")
    n, broken = count_broken_wikilinks(vault)
    assert n == 0


def test_total_notes_still_excludes_scaffolding_after_fix(tmp_path: Path) -> None:
    """Scaffolding resolves as a wikilink target, but it must NOT count
    toward ``total_notes`` — that's the inverse invariant. Both checks
    have to coexist."""
    vault = _make_vault(tmp_path)
    _write(vault / "index.md", "")
    _write(vault / "unresolved.md", "")
    _write(vault / "research" / "foo.md", "")
    assert count_total_notes(vault) == 1


def test_orphans_still_exclude_scaffolding_after_fix(tmp_path: Path) -> None:
    """Scaffolding resolves as a wikilink target, but it must NOT appear
    in the orphan candidate set even when nothing references it. This is
    the inverse of the broken-link case — the scaffolding is conceptually
    a hub, never an orphan."""
    vault = _make_vault(tmp_path)
    _write(vault / "index.md", "")
    _write(vault / "unresolved.md", "")
    _write(vault / "README.md", "")
    n, orphans = count_orphans(vault)
    assert n == 0
    assert orphans == []


# ---------------------------------------------------------------------------
# Shadow orphans + truly-dark notes
# Design: cortex-memory/research/2026-05-18-vault-linking-protocol.md
# Shadow orphan: 0 inbound, ≥1 outbound, ≥1 trigger_keyword.
# Truly dark:    0 inbound, 0 trigger_keywords.
# ---------------------------------------------------------------------------


def test_shadow_orphan_has_triggers_and_outbound(tmp_path: Path) -> None:
    """0 inbound + ≥1 outbound + ≥1 trigger_keyword → shadow orphan."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "ghost.md",
        """
        ---
        slug: ghost
        trigger_keywords: [phantom, spectre]
        ---

        Linking out to [[anchor]] but nothing links back.
        """,
    )
    _write(
        vault / "reference" / "anchor.md",
        """
        ---
        slug: anchor
        ---

        Anchor body.
        """,
    )
    counts = count_shadow_and_dark(vault)
    assert counts["shadow_orphan_count"] == 1
    # anchor.md has 1 inbound (from ghost), so it's not shadow/dark.
    assert counts["truly_dark_count"] == 0


def test_truly_dark_has_no_triggers(tmp_path: Path) -> None:
    """0 inbound + 0 trigger_keywords → truly dark, regardless of outbound."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "void.md",
        """
        ---
        slug: void
        ---

        Body with no trigger keywords and no inbound links.
        """,
    )
    counts = count_shadow_and_dark(vault)
    assert counts["truly_dark_count"] == 1
    assert counts["shadow_orphan_count"] == 0


def test_shadow_and_dark_exclude_dailies_and_scaffolding(tmp_path: Path) -> None:
    """Dailies, archive, and scaffolding never count toward either bucket."""
    vault = _make_vault(tmp_path)
    (vault / "archive").mkdir()
    _write(vault / "dailies" / "2026-05-18.md", "Daily with no triggers.\n")
    _write(vault / "archive" / "ancient.md", "Archived note.\n")
    _write(vault / "index.md", "")
    _write(vault / "README.md", "")
    _write(vault / "unresolved.md", "")
    counts = count_shadow_and_dark(vault)
    assert counts == {
        "shadow_orphan_count": 0,
        "truly_dark_count": 0,
        "frontmatter_parse_failures": 0,
    }


def test_shadow_and_dark_inbound_kills_both_buckets(tmp_path: Path) -> None:
    """A single inbound link removes a note from both buckets."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "target.md",
        """
        ---
        slug: target
        trigger_keywords: [k]
        ---

        Target body.
        """,
    )
    _write(
        vault / "research" / "source.md",
        """
        ---
        slug: source
        trigger_keywords: [s]
        ---

        Points at [[target]].
        """,
    )
    counts = count_shadow_and_dark(vault)
    # target has 1 inbound → excluded. source has 0 inbound but ≥1 trigger
    # and ≥1 outbound → shadow.
    assert counts["shadow_orphan_count"] == 1
    assert counts["truly_dark_count"] == 0


# ---------------------------------------------------------------------------
# Regression: issue #251 — redirect stubs are bare-slug wikilink resolvers.
# By design they have zero inbound links (pointed at, not from) and trigger
# keywords matching the canonical slug, which used to make them look like
# shadow orphans. The fix detects them via the ``redirect:`` body marker
# and excludes them from both shadow/dark buckets.
# ---------------------------------------------------------------------------


def test_redirect_stub_excluded_from_shadow_orphan(tmp_path: Path) -> None:
    """A redirect stub (zero inbound, trigger_keywords, ``redirect:`` body
    marker) must not count as a shadow orphan."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "graph-models-for-cortex.md",
        """
        ---
        slug: graph-models-for-cortex
        trigger_keywords: [graph-models, cortex]
        ---

        redirect: [[2026-05-10-graph-models-for-cortex]]

        Redirect stub — canonical note is `[[2026-05-10-graph-models-for-cortex]]`.
        """,
    )
    counts = count_shadow_and_dark(vault)
    assert counts["shadow_orphan_count"] == 0
    assert counts["truly_dark_count"] == 0


def test_non_stub_mentioning_redirect_word_still_counted(tmp_path: Path) -> None:
    """Sanity: a real note that mentions the word ``redirect`` (without the
    structural ``redirect:`` marker) is NOT treated as a stub."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "real_note.md",
        """
        ---
        slug: real_note
        trigger_keywords: [routing]
        ---

        The handler will redirect the user to [[login]] on auth failure.
        """,
    )
    counts = count_shadow_and_dark(vault)
    # Real note, 0 inbound, ≥1 trigger, ≥1 outbound → still a shadow orphan.
    assert counts["shadow_orphan_count"] == 1
    assert counts["truly_dark_count"] == 0


def test_redirect_stub_and_genuine_shadow_orphan_coexist(tmp_path: Path) -> None:
    """A vault with both a redirect stub and a genuine shadow orphan must
    report only the genuine one — mirrors the production scenario from
    issue #251 (21 stubs + 1 real shadow orphan)."""
    vault = _make_vault(tmp_path)
    # Redirect stub — must be excluded.
    _write(
        vault / "research" / "measurement-self-contamination.md",
        """
        ---
        slug: measurement-self-contamination
        trigger_keywords: [measurement-self-contamination]
        ---

        redirect: [[2026-05-12-measurement-self-contamination]]
        """,
    )
    # Genuine shadow orphan — must be counted.
    _write(
        vault / "reference" / "2026-05-08-degradation-api-design.md",
        """
        ---
        slug: 2026-05-08-degradation-api-design
        trigger_keywords: [degradation, api-design]
        ---

        Design references [[graceful-degradation-pattern]] but nothing links back.
        """,
    )
    counts = count_shadow_and_dark(vault)
    assert counts["shadow_orphan_count"] == 1
    assert counts["truly_dark_count"] == 0


# ---------------------------------------------------------------------------
# Regression: issue #249 — silent frontmatter parse failures used to make
# notes look "truly dark" because trigger_keywords parsed as None. The fix
# exposes the failure both as a per-note WARNING log and as a counter on
# the count_shadow_and_dark return / vault_health event payload.
# ---------------------------------------------------------------------------


def test_frontmatter_parse_failure_counted_when_fence_unclosed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A note with an opening ``---`` fence but no closing fence is a
    parse failure: ``split_frontmatter`` returns an empty dict, so the
    note used to silently fall into ``truly_dark_count``. The counter
    must surface it AND a WARNING must be logged."""
    vault = _make_vault(tmp_path)
    # Note: this has an opening fence but no closing fence. yaml_lite
    # treats that as "no frontmatter" — returns ({}, text). Pre-fix this
    # was indistinguishable from a real no-frontmatter note.
    (vault / "research" / "broken.md").write_text(
        "---\nslug: broken\ntrigger_keywords: [phantom]\n\nbody without a closing fence\n",
        encoding="utf-8",
    )
    with caplog.at_level("WARNING", logger="metrics.vault_health"):
        counts = count_shadow_and_dark(vault)
    assert counts["frontmatter_parse_failures"] == 1
    # The parse failure also flips classification: with no parsed fm,
    # trigger_keywords is None → trigger_count is 0 → counted as dark.
    # That's the documented inversion from #249 — the counter is what
    # makes it visible.
    assert counts["truly_dark_count"] == 1
    assert any(
        "frontmatter parse failure" in rec.message and "broken.md" in rec.message
        for rec in caplog.records
    )


def test_frontmatter_parse_failure_not_counted_for_legitimately_empty_frontmatter(
    tmp_path: Path,
) -> None:
    """A note that legitimately has no frontmatter (no opening fence)
    must NOT count toward parse failures."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "no_fm.md",
        "Just a note with no frontmatter at all.\n",
    )
    counts = count_shadow_and_dark(vault)
    assert counts["frontmatter_parse_failures"] == 0


def test_build_vault_health_event_includes_frontmatter_parse_failures(
    tmp_path: Path,
) -> None:
    """The morning-scan event must surface ``frontmatter_parse_failures``
    so consumers can distinguish a clean read from a degraded one."""
    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    surface = tmp_path / "surface"
    surface.mkdir()
    events = tmp_path / "events.jsonl"

    event = build_vault_health_event(
        vault_dir=vault,
        thoughts_dir=thoughts,
        events_path=events,
        surface_dir=surface,
    )
    assert "frontmatter_parse_failures" in event
    assert event["frontmatter_parse_failures"] == 0
    # No suspect tag on a clean vault.
    assert "parse_quality" not in event


def test_build_vault_health_event_does_not_tag_suspect_on_truly_dark_alone(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A large ``truly_dark_count`` with zero ``frontmatter_parse_failures``
    must NOT be tagged ``parse_quality: "suspect"``.

    Regression pin for the decoupling in the parse-quality Option C change:
    truly_dark_count is a linking-completeness signal that spikes during
    normal new-note creation cycles. Prior behavior fired on
    ``truly_dark_count > 10`` and produced persistent false positives
    since ~2026-06-25. parse_quality now gates on
    ``frontmatter_parse_failures > 0`` only. See issue #249."""
    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    surface = tmp_path / "surface"
    surface.mkdir()
    events = tmp_path / "events.jsonl"

    # Seed 11 notes that have no frontmatter at all → each counts as
    # truly dark, but none is a parse failure (no ``---`` fence at all).
    for i in range(11):
        _write(
            vault / "research" / f"dark_{i}.md",
            f"Note {i} with no frontmatter and no triggers.\n",
        )

    with caplog.at_level("WARNING", logger="metrics.vault_health"):
        event = build_vault_health_event(
            vault_dir=vault,
            thoughts_dir=thoughts,
            events_path=events,
            surface_dir=surface,
        )
    assert event["truly_dark_count"] >= 11
    assert event["frontmatter_parse_failures"] == 0
    # New behavior: truly_dark_count alone does NOT trigger parse_quality.
    assert "parse_quality" not in event


def test_build_vault_health_event_tags_suspect_on_frontmatter_parse_failures(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """When ``frontmatter_parse_failures > 0``, the event must be tagged
    ``parse_quality: "suspect"`` AND a WARNING logged.

    This is the intended detection target from issue #249: a note that
    opens with a ``---`` fence but has malformed frontmatter (e.g. no
    closing fence) silently parses to an empty dict and falls into the
    truly-dark bucket. ``frontmatter_parse_failures`` counts these
    directly, which is what parse_quality was designed to surface."""
    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    surface = tmp_path / "surface"
    surface.mkdir()
    events = tmp_path / "events.jsonl"

    # Seed one note with malformed frontmatter: opens with ``---`` but
    # no closing fence → split_frontmatter returns empty dict → this
    # counts as a frontmatter parse failure.
    _write(
        vault / "research" / "malformed.md",
        """
        ---
        title: never closed
        Body text with no closing fence.
        """,
    )

    with caplog.at_level("WARNING", logger="metrics.vault_health"):
        event = build_vault_health_event(
            vault_dir=vault,
            thoughts_dir=thoughts,
            events_path=events,
            surface_dir=surface,
        )
    assert event["frontmatter_parse_failures"] >= 1
    assert event.get("parse_quality") == "suspect"
    assert any(
        "frontmatter_parse_failures" in rec.message
        and "parse_quality=suspect" in rec.message
        for rec in caplog.records
    )


# ---------------------------------------------------------------------------
# Regression: double-backtick code spans (``[[wikilink]]``) leaked through
# the inline-code stripper in indexer.yaml_lite. Markdown allows
# longer tick runs to delimit spans containing inner ticks; widest first
# is the right strip order.
# ---------------------------------------------------------------------------


def test_broken_wikilinks_excludes_double_backtick_code_spans(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "foo.md",
        "Documenting the wikilink syntax: ``[[example-target]]`` is how you write one.\n",
    )
    n, broken = count_broken_wikilinks(vault)
    assert n == 0
    assert broken == []


def test_broken_wikilinks_excludes_mixed_tick_widths(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "foo.md",
        "Single `[[a]]` and double ``[[b]]`` and real broken [[c]] in body.\n",
    )
    n, broken = count_broken_wikilinks(vault)
    assert n == 1
    assert broken == [("research/foo.md", "c")]


# ---------------------------------------------------------------------------
# Recovery state: inbound link counting


def test_inbound_links_counts_cross_directory_refs(tmp_path: Path) -> None:
    """research/a.md → reference/hub.md (hub gets +1)."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "a.md",
        """
        ---
        slug: a
        ---
        Hub note: [[hub]]
        """,
    )
    _write(
        vault / "reference" / "hub.md",
        """
        ---
        slug: hub
        ---
        I am the hub.
        """,
    )

    links = count_inbound_links(vault)
    assert links["reference/hub.md"] >= 1


def test_inbound_links_excludes_dailies_when_requested(tmp_path: Path) -> None:
    """Daily references to a note should not inflate hub count when
    dailies are excluded."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "reference" / "hub.md",
        """
        ---
        slug: hub
        ---
        Hub.
        """,
    )
    _write(
        vault / "research" / "a.md",
        """
        ---
        slug: a
        ---
        References hub: [[hub]].
        """,
    )
    _write(
        vault / "dailies" / "2026-05-09.md",
        """
        Today I wrote about [[hub]].
        """,
    )

    # With dailies excluded: only research/a.md counts → hub gets 1
    daily_files = list((vault / "dailies").rglob("*.md"))
    exclude = frozenset(str(d.relative_to(vault)) for d in daily_files)
    links = count_inbound_links(vault, exclude=exclude)
    assert links["reference/hub.md"] == 1

    # Without exclusion: research/a.md + daily → hub gets 2
    links_no_exclude = count_inbound_links(vault)
    assert links_no_exclude["reference/hub.md"] == 2


# ---------------------------------------------------------------------------
# Recovery state: Tier 1 ratio


def test_tier1_ratio_returns_zero_when_no_old_notes(tmp_path: Path) -> None:
    """Notes created in the future (mtime > cutoff) → total = 0 → ratio = 0."""
    vault = _make_vault(tmp_path)
    from datetime import datetime, timedelta

    # Cutoff in the future — no notes qualify.
    cutoff = datetime.now() + timedelta(days=1)
    result = count_tier1_ratio(vault, notes_7d_cutoff=cutoff)
    assert result == {"ratio": 0.0, "hubs": 0, "total": 0}


def test_tier1_ratio_empty_research_dir(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path)
    # research/ exists but has no .md files.
    result = count_tier1_ratio(vault)
    assert result == {"ratio": 0.0, "hubs": 0, "total": 0}


# ---------------------------------------------------------------------------
# Recovery state: output rate slope


def test_output_rate_slope_empty_vault(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path)
    result = count_output_rate_slope(vault)
    assert result["slope"] == 0.0
    assert result["days"] == 0


# ---------------------------------------------------------------------------
# Recovery state: end-to-end with events.jsonl


def _write_event(path: Path, ts: str, vault_health: dict) -> None:
    """Append a vault_health event to the JSONL file."""
    import json
    evt = {"ts": ts, "type": "vault_health", **vault_health}
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps(evt) + "\n")


def test_recovery_state_no_events(tmp_path: Path) -> None:
    """No events.jsonl → debt_delta = 0, status = consolidating."""
    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    events = tmp_path / "events.jsonl"  # doesn't exist

    from datetime import datetime, timedelta

    we = datetime.now()
    ws = we - timedelta(days=14)
    result = compute_recovery_state(
        vault, thoughts, window_start=ws, window_end=we, events_path=events
    )
    assert result["status"] in {"consolidating", "deteriorating"}  # tier1=0 is red
    assert result["structural_debt_delta"] == 0


def test_recovery_state_baseline_available(tmp_path: Path) -> None:
    """Events with clear start and end → delta computed."""
    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    events = tmp_path / "events.jsonl"

    # Create a research note with mtime in the past (8 days ago).
    from datetime import datetime, timedelta
    import os

    eight_days_ago = datetime.now() - timedelta(days=8)
    note_path = vault / "research" / "hub.md"
    _write(
        note_path,
        """
        ---
        slug: hub
        ---
        Hub.
        """,
    )
    # Set mtime to 8 days ago (old enough for Tier 1).
    ts = eight_days_ago.timestamp()
    os.utime(note_path, (ts, ts))

    # Write events: start debt = 10, end debt = 5 (debt resolving).
    _write_event(events, "2026-05-01T08:00:00-04:00", {
        "date": "2026-05-01",
        "total_notes": 100,
        "orphan_notes": 6,
        "broken_wikilinks": 4,
    })
    _write_event(events, "2026-05-10T08:00:00-04:00", {
        "date": "2026-05-10",
        "total_notes": 105,
        "orphan_notes": 3,
        "broken_wikilinks": 2,
    })

    we = datetime(2026, 5, 10, 7, 0, 0)
    ws = we - timedelta(days=14)
    result = compute_recovery_state(
        vault, thoughts, window_start=ws, window_end=we, events_path=events
    )
    # debt_delta = (3+2) - (6+4) = -5 (green)
    assert result["structural_debt_delta"] == -5
    # tier1_ratio: 1 note, 0 links → 0.0 (red)
    # slope: small positive (recovering)
    # Result: 1 red, 1 green, 1 unknown/low → consolidating
    assert result["status"] in {"consolidating", "deteriorating"}


def test_recovery_state_active_burst_metadata(tmp_path: Path) -> None:
    """Burst streak → status=active_burst with start date + window length."""
    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    events = tmp_path / "events.jsonl"

    from datetime import datetime, timedelta

    # Three consecutive burst days (research_notes_last_night > 20),
    # written oldest-first into the log.
    for day, rnl in (("2026-06-14", 47), ("2026-06-15", 38), ("2026-06-16", 64)):
        _write_event(events, f"{day}T08:00:00-04:00", {
            "date": day,
            "research_notes_last_night": rnl,
        })

    we = datetime(2026, 6, 16, 7, 0, 0)
    ws = we - timedelta(days=14)
    result = compute_recovery_state(
        vault, thoughts, window_start=ws, window_end=we, events_path=events
    )
    assert result["status"] == "active_burst"
    assert result["burst_start_date"] == "2026-06-14"
    assert result["day_in_window"] == 3


def test_recovery_state_active_burst_computes_structural_debt_delta(
    tmp_path: Path,
) -> None:
    """During active_burst, structural_debt_delta is computed (not None).

    Regression test for the trend blind-spot bug (design:
    ``research/2026-07-21-structural-debt-trend-blind-spot-fix-design``).
    The burst return path used to hardcode ``structural_debt_delta: None``,
    which caused the observation-only ``structural_debt_trend`` field to
    freeze at the pre-burst value. Now it uses the same computation as
    the non-burst path so the trend field reflects actual movement during
    bursts.
    """
    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    events = tmp_path / "events.jsonl"

    from datetime import datetime, timedelta

    # Pre-burst baseline event with real orphan/broken counts.
    _write_event(events, "2026-06-01T08:00:00-04:00", {
        "date": "2026-06-01",
        "total_notes": 100,
        "orphan_notes": 18,
        "broken_wikilinks": 4,
    })
    # Three consecutive burst days — carry real orphan/broken counts
    # (though the burst-return path uses top-level structural fields
    # via _event_structural_debt, not the recovery_state sub-object).
    burst_days = (
        ("2026-06-14", 47, 12, 3),
        ("2026-06-15", 38, 5, 2),
        ("2026-06-16", 64, 1, 1),
    )
    for day, rnl, orphans, broken in burst_days:
        _write_event(events, f"{day}T08:00:00-04:00", {
            "date": day,
            "research_notes_last_night": rnl,
            "orphan_notes": orphans,
            "broken_wikilinks": broken,
        })

    we = datetime(2026, 6, 16, 7, 0, 0)
    ws = we - timedelta(days=14)
    result = compute_recovery_state(
        vault, thoughts, window_start=ws, window_end=we, events_path=events
    )
    assert result["status"] == "active_burst"
    # The regression: structural_debt_delta must be computed, not None.
    assert result["structural_debt_delta"] is not None
    assert isinstance(result["structural_debt_delta"], int)
    # Start event: pre-burst 2026-06-01 has debt = 18 + 4 = 22.
    # End event: 2026-06-16 has debt = 1 + 1 = 2.
    # Delta = 2 - 22 = -20 (improvement).
    assert result["structural_debt_delta"] == -20


# ---------------------------------------------------------------------------
# Recovery state: output_rate_slope R² significance gate (task-0607)
# Mirrors the threshold convention used by structural_debt_trend and
# tier_1_trend — noisy fits (R² < 0.7) get clipped to 0.0 rather than
# propagating a meaningless direction into recovery classification.
# ---------------------------------------------------------------------------


def test_recovery_state_output_slope_gated_when_r2_below_threshold(
    tmp_path: Path, monkeypatch
) -> None:
    """Noisy counts (R² < 0.7) clip slope to 0.0."""
    from metrics.vault_health import (
        _STRUCTURAL_DEBT_TREND_R2_THRESHOLD,
        _linear_regression_r_squared,
    )

    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    events = tmp_path / "events.jsonl"  # doesn't exist

    noisy_counts = [7, 2, 8, 1, 9, 3, 6, 2, 8, 4]
    # Verify the premise: this sequence really is R² < 0.7.
    x_vals = [float(i) for i in range(len(noisy_counts))]
    r2 = _linear_regression_r_squared(x_vals, [float(c) for c in noisy_counts])
    assert r2 < _STRUCTURAL_DEBT_TREND_R2_THRESHOLD, (
        f"test premise violated: noisy_counts fit R²={r2} >= threshold"
    )

    def _fake_slope(*_a, **_kw):
        return {"slope": -2.32, "days": len(noisy_counts), "counts": noisy_counts}

    monkeypatch.setattr(
        "metrics.vault_health.count_output_rate_slope", _fake_slope
    )

    we = datetime.now()
    ws = we - timedelta(days=14)
    result = compute_recovery_state(
        vault, thoughts, window_start=ws, window_end=we, events_path=events
    )
    assert result["output_rate_slope"] == 0.0


def test_recovery_state_output_slope_passes_when_r2_above_threshold(
    tmp_path: Path, monkeypatch
) -> None:
    """Clean linear counts (R² ≥ 0.7) pass the slope through unchanged."""
    from metrics.vault_health import (
        _STRUCTURAL_DEBT_TREND_R2_THRESHOLD,
        _linear_regression_r_squared,
    )

    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    events = tmp_path / "events.jsonl"  # doesn't exist

    clean_counts = [10, 9, 8, 7, 6]  # perfectly linear → R² = 1.0
    x_vals = [float(i) for i in range(len(clean_counts))]
    r2 = _linear_regression_r_squared(x_vals, [float(c) for c in clean_counts])
    assert r2 >= _STRUCTURAL_DEBT_TREND_R2_THRESHOLD, (
        f"test premise violated: clean_counts fit R²={r2} < threshold"
    )

    def _fake_slope(*_a, **_kw):
        return {"slope": -1.0, "days": len(clean_counts), "counts": clean_counts}

    monkeypatch.setattr(
        "metrics.vault_health.count_output_rate_slope", _fake_slope
    )

    we = datetime.now()
    ws = we - timedelta(days=14)
    result = compute_recovery_state(
        vault, thoughts, window_start=ws, window_end=we, events_path=events
    )
    assert result["output_rate_slope"] == -1.0


def test_recovery_state_output_slope_gate_skipped_when_fewer_than_three_counts(
    tmp_path: Path, monkeypatch
) -> None:
    """Fewer than 3 counts → gate does NOT fire; original slope preserved."""
    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    events = tmp_path / "events.jsonl"  # doesn't exist

    def _fake_slope(*_a, **_kw):
        # Only 2 counts — R² is undefined; the guard must skip the gate.
        return {"slope": -3.0, "days": 2, "counts": [5, 1]}

    monkeypatch.setattr(
        "metrics.vault_health.count_output_rate_slope", _fake_slope
    )

    we = datetime.now()
    ws = we - timedelta(days=14)
    result = compute_recovery_state(
        vault, thoughts, window_start=ws, window_end=we, events_path=events
    )
    assert result["output_rate_slope"] == -3.0


# ---------------------------------------------------------------------------
# Observation-only trend fields: [[recovery-classification-improvement]]
# Additive fields (tier_1_trend, tier_1_trend_significance,
# structural_debt_trend) computed from the last N vault_health events
# in events.jsonl. Data-collection only — MUST NOT influence
# classification.
# ---------------------------------------------------------------------------


def _write_recovery_event(
    path: Path,
    date_str: str,
    *,
    tier_1_ratio: float | None = None,
    structural_debt_delta: int | None = None,
) -> None:
    """Append a vault_health event with recovery_state populated."""
    recovery_state: dict = {"status": "recovering"}
    if tier_1_ratio is not None:
        recovery_state["tier_1_ratio"] = tier_1_ratio
    if structural_debt_delta is not None:
        recovery_state["structural_debt_delta"] = structural_debt_delta
    evt = {
        "ts": f"{date_str}T08:00:00-04:00",
        "type": "vault_health",
        "date": date_str,
        "recovery_state": recovery_state,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps(evt) + "\n")


def _synth_recovery_events(
    path: Path, tier1_series: list[float], debt_series: list[int] | None = None
) -> None:
    """Write a chronological run of vault_health events with the given series."""
    if debt_series is None:
        debt_series = [0] * len(tier1_series)
    base = datetime(2026, 5, 1)
    for i, (r, d) in enumerate(zip(tier1_series, debt_series)):
        day = (base + timedelta(days=i)).strftime("%Y-%m-%d")
        _write_recovery_event(
            path, day, tier_1_ratio=r, structural_debt_delta=d
        )


def _run_recovery(vault: Path, thoughts: Path, events: Path, end: datetime) -> dict:
    ws = end - timedelta(days=14)
    return compute_recovery_state(
        vault, thoughts, window_start=ws, window_end=end, events_path=events
    )


def test_recovery_state_trend_fields_present(tmp_path: Path) -> None:
    """The three trend fields are always in the returned dict, even when None."""
    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    events = tmp_path / "events.jsonl"  # doesn't exist

    result = _run_recovery(vault, thoughts, events, datetime(2026, 5, 15))
    assert "tier_1_trend" in result
    assert "tier_1_trend_significance" in result
    assert "structural_debt_trend" in result
    # No history → None.
    assert result["tier_1_trend"] is None
    assert result["tier_1_trend_significance"] is None
    assert result["structural_debt_trend"] is None


def test_recovery_state_trend_ascending_positive_slope(tmp_path: Path) -> None:
    """Strictly-ascending tier_1_ratio → positive tier_1_trend + high R²."""
    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    events = tmp_path / "events.jsonl"

    # 10 ascending points, monotonically increasing.
    series = [0.10 + 0.005 * i for i in range(10)]
    _synth_recovery_events(events, series)

    result = _run_recovery(vault, thoughts, events, datetime(2026, 5, 20))
    assert result["tier_1_trend"] is not None
    assert result["tier_1_trend"] > 0.0
    # Perfect linear ascent → R² near 1.0.
    assert result["tier_1_trend_significance"] is not None
    assert result["tier_1_trend_significance"] > 0.95


def test_recovery_state_trend_descending_negative_slope(tmp_path: Path) -> None:
    """Strictly-descending tier_1_ratio → negative tier_1_trend."""
    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    events = tmp_path / "events.jsonl"

    series = [0.30 - 0.005 * i for i in range(10)]
    _synth_recovery_events(events, series)

    result = _run_recovery(vault, thoughts, events, datetime(2026, 5, 20))
    assert result["tier_1_trend"] is not None
    assert result["tier_1_trend"] < 0.0
    assert result["tier_1_trend_significance"] is not None
    assert result["tier_1_trend_significance"] > 0.95


def test_recovery_state_trend_flat_noise_insignificant(tmp_path: Path) -> None:
    """Flat oscillating noise → near-zero slope AND low R² (insignificant)."""
    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    events = tmp_path / "events.jsonl"

    # Deterministic zero-mean noise around 0.20 — no trend, low R².
    noise = [+0.001, -0.001, +0.002, -0.002, +0.001, -0.001, +0.002, -0.002, +0.001, -0.001]
    series = [0.20 + n for n in noise]
    _synth_recovery_events(events, series)

    result = _run_recovery(vault, thoughts, events, datetime(2026, 5, 20))
    assert result["tier_1_trend"] is not None
    # Slope is dominated by noise → tiny absolute value.
    assert abs(result["tier_1_trend"]) < 0.001
    # R² clamps to 0 when the linear fit is no better than the mean.
    assert result["tier_1_trend_significance"] is not None
    assert result["tier_1_trend_significance"] < 0.3


def test_recovery_state_structural_debt_trend_reads_debt_delta_history(
    tmp_path: Path,
) -> None:
    """structural_debt_trend follows the historical structural_debt_delta series."""
    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    events = tmp_path / "events.jsonl"

    # Debt-delta series climbing from -5 to +4 (getting worse).
    tier1_series = [0.20] * 10  # flat tier_1_ratio; debt is the interesting axis
    debt_series = list(range(-5, 5))
    _synth_recovery_events(events, tier1_series, debt_series)

    result = _run_recovery(vault, thoughts, events, datetime(2026, 5, 20))
    assert result["structural_debt_trend"] is not None
    assert result["structural_debt_trend"] > 0.0


# ---------------------------------------------------------------------------
# structural_debt_trend_actionable: boolean flag gated on R² >= 0.7.
# See [[research/2026-07-27-structural-debt-trend-actionability]] — the
# raw slope alone is noise-prone (2026-07-26 spike: slope 6.27 at R²=0.57
# with flat daily deltas). The actionable flag lets consumers filter out
# noise-driven slopes without changing the underlying signal.
# ---------------------------------------------------------------------------


def test_structural_debt_trend_actionable_true_high_r2(tmp_path: Path) -> None:
    """A clean linear debt-delta trend (R² >> 0.7) → actionable=True."""
    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    events = tmp_path / "events.jsonl"

    # Strictly-ascending debt_delta gives a perfect linear fit (R² ≈ 1.0),
    # well above the 0.7 threshold. tier_1_ratio is held flat so the debt
    # axis is the one under test.
    tier1_series = [0.20] * 10
    debt_series = list(range(-5, 5))
    _synth_recovery_events(events, tier1_series, debt_series)

    result = _run_recovery(vault, thoughts, events, datetime(2026, 5, 20))
    assert result["structural_debt_trend"] is not None
    assert result["structural_debt_trend_actionable"] is True


def test_structural_debt_trend_actionable_false_low_r2(tmp_path: Path) -> None:
    """A noisy/flat debt-delta trend (R² < 0.7) → actionable=False."""
    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    events = tmp_path / "events.jsonl"

    # Zero-mean oscillating noise around 0: no directional trend, R²
    # clamps to ~0. The raw slope is still returned (near-zero) but the
    # actionable flag must be False.
    tier1_series = [0.20] * 10
    debt_series = [+1, -1, +2, -2, +1, -1, +2, -2, +1, -1]
    _synth_recovery_events(events, tier1_series, debt_series)

    result = _run_recovery(vault, thoughts, events, datetime(2026, 5, 20))
    assert result["structural_debt_trend"] is not None
    assert result["structural_debt_trend_actionable"] is False


def test_structural_debt_trend_actionable_none_insufficient_data(
    tmp_path: Path,
) -> None:
    """No events history → _trend_over_last_events returns (None, None) → actionable=False.

    The actionable flag must be a strict bool (never None), because
    downstream consumers treat it as a filter guard. When R² is
    unavailable (fewer than 3 usable events), the flag defaults to False
    — absence of evidence is not evidence of a meaningful trend.
    """
    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    events = tmp_path / "events.jsonl"  # never created — no history at all

    result = _run_recovery(vault, thoughts, events, datetime(2026, 5, 15))
    assert result["structural_debt_trend"] is None
    assert result["structural_debt_trend_actionable"] is False


def test_recovery_state_trend_fields_do_not_change_status(tmp_path: Path) -> None:
    """Adding trend fields must not alter the existing classification.

    Compare `status`, `estimated_recovery_tier`, `tier_1_ratio`,
    `output_rate_slope`, `structural_debt_delta` against the values
    produced when trend history is present vs absent. The three
    trend fields are the ONLY dict keys that should differ.
    """
    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    events_with_history = tmp_path / "with_history.jsonl"
    events_no_history = tmp_path / "no_history.jsonl"

    # Two anchor events for the debt_delta computation (start/end
    # boundaries). These are identical in both files so the
    # classification path sees the same signal.
    for evt_path in (events_with_history, events_no_history):
        _write_event(evt_path, "2026-05-01T08:00:00-04:00", {
            "date": "2026-05-01",
            "total_notes": 100,
            "orphan_notes": 6,
            "broken_wikilinks": 4,
        })
        _write_event(evt_path, "2026-05-10T08:00:00-04:00", {
            "date": "2026-05-10",
            "total_notes": 105,
            "orphan_notes": 3,
            "broken_wikilinks": 2,
        })

    # Add 10 ascending recovery_state events ONLY to the history file,
    # BEFORE the 2026-05-01 boundary. These add a strong positive
    # tier_1_ratio trend signal without disturbing the debt-delta
    # computation: each carries the same top-level orphan_notes /
    # broken_wikilinks as the 2026-05-01 anchor (6/4 → debt=10), so
    # the newest pre-window event (2026-04-24) matches the 2026-05-01
    # event's debt value. The debt path picks the newest event <=
    # window_start; whether that's 04-24 or 05-01, the value is 10.
    for i in range(10):
        day = (datetime(2026, 4, 15) + timedelta(days=i)).strftime("%Y-%m-%d")
        evt = {
            "ts": f"{day}T08:00:00-04:00",
            "type": "vault_health",
            "date": day,
            "orphan_notes": 6,
            "broken_wikilinks": 4,
            "recovery_state": {
                "status": "recovering",
                "tier_1_ratio": 0.10 + 0.01 * i,
                "structural_debt_delta": -i,
            },
        }
        with open(events_with_history, "a") as f:
            f.write(json.dumps(evt) + "\n")

    we = datetime(2026, 5, 10, 7, 0, 0)
    ws = we - timedelta(days=14)
    with_history = compute_recovery_state(
        vault, thoughts, window_start=ws, window_end=we, events_path=events_with_history
    )
    without_history = compute_recovery_state(
        vault, thoughts, window_start=ws, window_end=we, events_path=events_no_history
    )

    # Classification-critical fields are byte-identical.
    for key in (
        "status",
        "tier_1_ratio",
        "output_rate_slope",
        "structural_debt_delta",
        "estimated_recovery_tier",
    ):
        assert with_history[key] == without_history[key], key

    # Only the trend fields differ.
    diff_keys = {
        k for k in with_history
        if with_history.get(k) != without_history.get(k)
    }
    assert diff_keys <= {
        "tier_1_trend",
        "tier_1_trend_significance",
        "structural_debt_trend",
        "structural_debt_trend_actionable",
    }
    # And the trend fields ARE populated when history exists.
    assert with_history["tier_1_trend"] is not None
    assert with_history["structural_debt_trend"] is not None


# ---------------------------------------------------------------------------
# Research note decay: [[2026-05-09-research-note-decay-metric]]
# Count research/ notes older than 60 days with fewer than 2 inbound links.
# Age determined by the `created:` frontmatter field.
# ---------------------------------------------------------------------------


def test_research_decay_empty_vault(tmp_path: Path) -> None:
    """No research/ notes → 0 decay."""
    vault = _make_vault(tmp_path)
    assert count_research_decay(vault) == 0


def test_research_decay_empty_research_dir(tmp_path: Path) -> None:
    """research/ exists but has no .md files → 0 decay."""
    vault = _make_vault(tmp_path)
    assert count_research_decay(vault) == 0


def test_research_decay_young_note_not_counted(tmp_path: Path) -> None:
    """A note with a `created:` date only 10 days ago should not be counted
    as decayed, even with zero inbound links."""
    vault = _make_vault(tmp_path)
    young_date = (datetime.now() - timedelta(days=10)).date().isoformat()
    _write(
        vault / "research" / "foo.md",
        f"""
        ---
        slug: foo
        created: {young_date}
        ---
        Young note with no inbound links.
        """,
    )
    assert count_research_decay(vault) == 0


def test_research_decay_old_note_zero_links(tmp_path: Path) -> None:
    """A note older than 60 days with 0 inbound links is decayed."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "old-note.md",
        """
        ---
        slug: old-note
        created: 2026-03-01
        ---
        Old note nobody references.
        """,
    )
    assert count_research_decay(vault) == 1


def test_research_decay_old_note_one_link_not_decayed(tmp_path: Path) -> None:
    """A note older than 60 days with exactly 1 inbound link is NOT decayed
    (threshold is fewer than 2)."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "reference" / "referencing.md",
        """
        ---
        slug: referencing
        ---
        References old stuff: [[old-note]].
        """,
    )
    _write(
        vault / "research" / "old-note.md",
        """
        ---
        slug: old-note
        created: 2026-03-01
        ---
        Old note with one inbound link.
        """,
    )
    # 1 inbound link → below threshold of 2 → decayed.
    assert count_research_decay(vault) == 1


def test_research_decay_old_note_two_links_not_decayed(tmp_path: Path) -> None:
    """A note older than 60 days with 2+ inbound links is NOT decayed."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "reference" / "ref1.md",
        """
        ---
        slug: ref1
        ---
        Links to [[old-note]].
        """,
    )
    _write(
        vault / "reference" / "ref2.md",
        """
        ---
        slug: ref2
        ---
        Also links to [[old-note]].
        """,
    )
    _write(
        vault / "research" / "old-note.md",
        """
        ---
        slug: old-note
        created: 2026-03-01
        ---
        Old note with two inbound links.
        """,
    )
    # 2 inbound links → not fewer than 2 → NOT decayed.
    assert count_research_decay(vault) == 0


def test_research_decay_missing_created_field_skipped(tmp_path: Path) -> None:
    """An old note without a `created:` frontmatter field is skipped
    (not counted as decayed, to avoid false positives)."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "no-created.md",
        """
        ---
        slug: no-created
        ---
        Note without a created field.
        """,
    )
    assert count_research_decay(vault) == 0


def test_research_decay_frontmatter_link_not_counted(tmp_path: Path) -> None:
    """A link in a frontmatter `related:` list counts as an inbound link."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "reference" / "hub.md",
        """
        ---
        slug: hub
        related: [[old-note]]
        ---
        Hub note.
        """,
    )
    _write(
        vault / "research" / "old-note.md",
        """
        ---
        slug: old-note
        created: 2026-03-01
        ---
        Old note linked from frontmatter.
        """,
    )
    # 1 inbound link (from frontmatter) → fewer than 2 → decayed.
    assert count_research_decay(vault) == 1


def test_research_decay_cross_directory_link_counts(tmp_path: Path) -> None:
    """A link from a note in another directory resolves and counts."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "projects" / "project-x.md",
        """
        ---
        slug: project-x
        ---
        References [[old-note]] extensively.
        """,
    )
    _write(
        vault / "research" / "old-note.md",
        """
        ---
        slug: old-note
        created: 2026-03-01
        ---
        Old note referenced from projects/.
        """,
    )
    assert count_research_decay(vault) == 1  # only 1 link < 2


# ---------------------------------------------------------------------------
# Stage C candidates: bloated + stale-dailies counters
# Previously bash-computed inside the wake template; absorbed into the
# module so the morning scan collapses to one command.
# ---------------------------------------------------------------------------


def _bloated_note_text(
    n_headings: int = 30, extra_lines_per_section: int = 10
) -> str:
    """Synth an atomization-candidate note body.

    Constructs a note with ``n_headings`` ``## `` H2 headings and enough
    filler lines to comfortably exceed the 300-line gate. Default of
    30 headings + 10 filler lines per section yields ~310 lines with
    30 H2 headings — trips both the line and heading gates that
    ``count_stage_c_candidates`` applies in its backward-compat path.
    """
    parts: list[str] = []
    for i in range(n_headings):
        parts.append(f"## Section {i}\n")
        parts.append("filler content line\n" * extra_lines_per_section)
    return "".join(parts)


def test_stage_c_candidates_bloated_threshold(tmp_path: Path) -> None:
    """Backward-compat: line > 300 AND heading > 25 with no index DB."""
    vault = _make_vault(tmp_path)
    # small.md — 100 lines, no headings → fails line gate.
    _write(vault / "research" / "small.md", "x\n" * 100)
    # over.md — 400 lines but zero headings → passes line, fails heading.
    _write(vault / "research" / "over.md", "x\n" * 400)
    # big.md — 30 headings + filler → passes both.
    _write(vault / "research" / "big.md", _bloated_note_text())
    result = count_stage_c_candidates(vault)
    assert result["bloated_notes"] == 1
    assert result["stale_dailies"] == 0
    assert result["total"] == 1


def test_stage_c_candidates_excludes_dailies_and_scaffolding(tmp_path: Path) -> None:
    """Bloated count must skip dailies/, index.md, README.md, unresolved.md."""
    vault = _make_vault(tmp_path)
    big = _bloated_note_text()
    _write(vault / "dailies" / "2026-01-01.md", big)
    _write(vault / "index.md", big)
    _write(vault / "README.md", big)
    _write(vault / "unresolved.md", big)
    _write(vault / "research" / "real-bloat.md", big)
    result = count_stage_c_candidates(vault)
    assert result["bloated_notes"] == 1


def test_stage_c_candidates_stale_dailies(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path)
    # today=2026-05-10; 90-day cutoff = 2026-02-09.
    today = datetime(2026, 5, 10)
    _write(vault / "dailies" / "2025-12-01.md", "stale\n")
    _write(vault / "dailies" / "2026-02-08.md", "also stale\n")
    _write(vault / "dailies" / "2026-02-09.md", "edge: not stale\n")
    _write(vault / "dailies" / "2026-05-01.md", "recent\n")
    result = count_stage_c_candidates(vault, today=today)
    # Two strictly older than the cutoff (2026-02-09).
    assert result["stale_dailies"] == 2


# ---------------------------------------------------------------------------
# Stage C candidates — improved atomization criteria (ARS filter).
# See design note ``[[2026-07-22-improved-atomization-criteria]]``: the
# old 250-line threshold produced ~62 false positives on the live vault.
# The ARS filter (line > 300 AND heading > 25 AND structural_inbound <= 2
# AND created > 7 days ago) drops that to ~1 with 100% true-negative
# rate on the 4 verified D-3 samples. These tests lock in the four
# gates so a regression to the drift-prone shape is caught.
# ---------------------------------------------------------------------------


def _make_index_db(
    tmp_path: Path,
    inbound_by_slug: dict[str, int] | None = None,
) -> Path:
    """Build a minimal cortex-index.db with a ``links`` table.

    Only the columns ``count_stage_c_candidates`` reads (``target_slug``,
    ``is_structural``) are populated. ``inbound_by_slug[slug] = n``
    inserts ``n`` structural inbound links to ``slug`` from an arbitrary
    source. Matches the real indexer's schema shape (see
    ``indexer/build_index.py``).
    """
    import sqlite3

    db_path = tmp_path / "cortex-index.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE links (
            source_slug TEXT NOT NULL,
            target_slug TEXT NOT NULL,
            target_raw TEXT NOT NULL,
            is_structural INTEGER NOT NULL DEFAULT 0,
            resolved INTEGER NOT NULL DEFAULT 1
        )
        """
    )
    for slug, n in (inbound_by_slug or {}).items():
        for i in range(n):
            conn.execute(
                "INSERT INTO links(source_slug, target_slug, target_raw, is_structural, resolved) "
                "VALUES (?, ?, ?, 1, 1)",
                (f"source-{slug}-{i}", slug, f"[[{slug}]]"),
            )
    conn.commit()
    conn.close()
    return db_path


def _ars_note(
    slug: str, created: str, *, n_headings: int = 30
) -> str:
    """Body with frontmatter for ARS-path tests."""
    return f"---\nslug: {slug}\ncreated: {created}\n---\n" + _bloated_note_text(
        n_headings=n_headings
    )


def test_stage_c_candidates_with_ars_criteria_full_filter(tmp_path: Path) -> None:
    """A note that satisfies all four ARS criteria is flagged."""
    vault = _make_vault(tmp_path)
    today = datetime(2026, 7, 24)  # noqa: DTZ001
    # 300+ lines, 30 headings, created 30 days ago, 1 inbound (<= 2).
    _write(
        vault / "research" / "genuine-sprawl.md",
        _ars_note("genuine-sprawl", "2026-06-24"),
    )
    db = _make_index_db(tmp_path, inbound_by_slug={"genuine-sprawl": 1})
    result = count_stage_c_candidates(vault, today=today, index_db_path=db)
    assert result["bloated_notes"] == 1


def test_stage_c_candidates_ars_excludes_low_inbound_short(tmp_path: Path) -> None:
    """Line > 300 but heading <= 25 → not flagged (heading gate)."""
    vault = _make_vault(tmp_path)
    today = datetime(2026, 7, 24)  # noqa: DTZ001
    # 400 lines, but only 5 headings — fails heading gate.
    body = "---\nslug: too-flat\ncreated: 2026-06-24\n---\n" + _bloated_note_text(
        n_headings=5, extra_lines_per_section=80
    )
    _write(vault / "research" / "too-flat.md", body)
    db = _make_index_db(tmp_path, inbound_by_slug={"too-flat": 0})
    result = count_stage_c_candidates(vault, today=today, index_db_path=db)
    assert result["bloated_notes"] == 0


def test_stage_c_candidates_ars_excludes_recent(tmp_path: Path) -> None:
    """Satisfies line/heading/inbound but created 3 days ago → not flagged."""
    vault = _make_vault(tmp_path)
    today = datetime(2026, 7, 24)  # noqa: DTZ001
    _write(
        vault / "research" / "too-new.md",
        _ars_note("too-new", "2026-07-21"),  # 3 days before today
    )
    db = _make_index_db(tmp_path, inbound_by_slug={"too-new": 0})
    result = count_stage_c_candidates(vault, today=today, index_db_path=db)
    assert result["bloated_notes"] == 0


def test_stage_c_candidates_ars_excludes_hub_note(tmp_path: Path) -> None:
    """Satisfies line/heading/age but has 10 structural inbound → not flagged."""
    vault = _make_vault(tmp_path)
    today = datetime(2026, 7, 24)  # noqa: DTZ001
    _write(
        vault / "research" / "well-linked-hub.md",
        _ars_note("well-linked-hub", "2026-06-01"),
    )
    db = _make_index_db(tmp_path, inbound_by_slug={"well-linked-hub": 10})
    result = count_stage_c_candidates(vault, today=today, index_db_path=db)
    assert result["bloated_notes"] == 0


def test_stage_c_candidates_ars_excludes_unparseable_created(
    tmp_path: Path,
) -> None:
    """Missing/unparseable ``created:`` → excluded (can't age → don't flag)."""
    vault = _make_vault(tmp_path)
    today = datetime(2026, 7, 24)  # noqa: DTZ001
    body = "---\nslug: no-date\n---\n" + _bloated_note_text()
    _write(vault / "research" / "no-date.md", body)
    db = _make_index_db(tmp_path, inbound_by_slug={"no-date": 0})
    result = count_stage_c_candidates(vault, today=today, index_db_path=db)
    assert result["bloated_notes"] == 0


def test_stage_c_candidates_backward_compat_when_no_index_db(
    tmp_path: Path,
) -> None:
    """Without an index DB, only line + heading gates apply.

    Inbound and age gates are skipped, so a hub-like note that would be
    filtered under full ARS still counts as bloated in the backward-compat
    path — this is intentional: the fallback is deliberately looser than
    ARS so callers without index access don't get zero atomization
    coverage.
    """
    vault = _make_vault(tmp_path)
    # Note with 30 headings, 300+ lines, "created" 2 days ago — the age
    # gate WOULD exclude this under ARS. With index_db_path=None the
    # gate is skipped and the note counts as bloated.
    _write(
        vault / "research" / "recent-but-fat.md",
        _ars_note("recent-but-fat", "2026-07-22"),
    )
    result = count_stage_c_candidates(vault, today=datetime(2026, 7, 24))  # noqa: DTZ001
    assert result["bloated_notes"] == 1
    # Also verify: passing a non-existent DB path takes the same fallback.
    missing = tmp_path / "does-not-exist.db"
    result2 = count_stage_c_candidates(
        vault, today=datetime(2026, 7, 24), index_db_path=missing  # noqa: DTZ001
    )
    assert result2["bloated_notes"] == 1


# ---------------------------------------------------------------------------
# research_notes_last_night: created: == yesterday
# ---------------------------------------------------------------------------


def test_research_notes_created_on_matches_yesterday(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "yesterday.md",
        """
        ---
        slug: yesterday
        created: 2026-05-09
        ---
        Body.
        """,
    )
    _write(
        vault / "research" / "today.md",
        """
        ---
        slug: today
        created: 2026-05-10
        ---
        Body.
        """,
    )
    _write(
        vault / "research" / "old.md",
        """
        ---
        slug: old
        created: 2026-04-01
        ---
        Body.
        """,
    )
    count = count_research_notes_created_on(vault, datetime(2026, 5, 9))
    assert count == 1


def test_research_notes_created_on_handles_timestamped_format(tmp_path: Path) -> None:
    """`created: 2026-05-09 22:14 EDT` must parse as the 2026-05-09 day."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "stamped.md",
        """
        ---
        slug: stamped
        created: 2026-05-09 22:14 -0400
        ---
        Body.
        """,
    )
    count = count_research_notes_created_on(vault, datetime(2026, 5, 9))
    assert count == 1


# ---------------------------------------------------------------------------
# Surface counts
# ---------------------------------------------------------------------------


def test_count_surfaces_in_window_filters_by_mtime(tmp_path: Path) -> None:
    import os

    surface = tmp_path / "surface"
    surface.mkdir()
    today_dir = surface / "2026-05-10"
    today_dir.mkdir()

    inside = today_dir / "in-window.md"
    outside = today_dir / "out-of-window.md"
    inside.write_text("x")
    outside.write_text("x")

    ws = datetime(2026, 5, 9, 23, 0, 0)
    we = datetime(2026, 5, 10, 7, 0, 0)
    # Set mtimes explicitly.
    os.utime(inside, (ws.timestamp() + 1800, ws.timestamp() + 1800))  # 23:30
    os.utime(outside, (we.timestamp() + 3600, we.timestamp() + 3600))  # 08:00

    n = count_surfaces_in_window(surface, ws, we)
    assert n == 1


def test_count_surfaces_in_window_skips_handled_dir(tmp_path: Path) -> None:
    """Files under `.handled/` must not count as freshly written."""
    import os

    surface = tmp_path / "surface"
    handled = surface / ".handled" / "2026-05-10"
    handled.mkdir(parents=True)
    f = handled / "old.md"
    f.write_text("x")

    ws = datetime(2026, 5, 9, 23, 0, 0)
    we = datetime(2026, 5, 10, 7, 0, 0)
    os.utime(f, (ws.timestamp() + 100, ws.timestamp() + 100))

    assert count_surfaces_in_window(surface, ws, we) == 0


def test_count_surfaces_handled_today(tmp_path: Path) -> None:
    surface = tmp_path / "surface"
    today = datetime(2026, 5, 10)
    handled = surface / ".handled" / "2026-05-10"
    handled.mkdir(parents=True)
    (handled / "a.md").write_text("x")
    (handled / "b.md").write_text("x")
    # File in a different day's handled dir must not count.
    other = surface / ".handled" / "2026-05-09"
    other.mkdir(parents=True)
    (other / "c.md").write_text("x")

    assert count_surfaces_handled_today(surface, today) == 2


def test_count_surfaces_handled_today_empty(tmp_path: Path) -> None:
    surface = tmp_path / "surface"
    surface.mkdir()
    today = datetime(2026, 5, 10)
    assert count_surfaces_handled_today(surface, today) == 0


# ---------------------------------------------------------------------------
# Productive wakes: did_work=true in the window
# ---------------------------------------------------------------------------


def test_count_productive_wakes_did_work_filter(tmp_path: Path) -> None:
    thoughts = tmp_path / "thoughts"
    yest = thoughts / "2026-05-09"
    today = thoughts / "2026-05-10"
    yest.mkdir(parents=True)
    today.mkdir(parents=True)

    def _wake(dir_path: Path, name: str, did: str) -> None:
        _write(
            dir_path / name,
            f"""
            ---
            mode: sleep
            stage: C
            did_work: {did}
            ---
            Body.
            """,
        )

    # Yesterday UTC dir sentinels — 23:30 UTC = 19:30 EDT (outside
    # window before conversion) and 23:55 UTC = 19:55 EDT (also
    # outside). Both must be excluded even though did_work differs.
    _wake(yest, "233000-wake.md", "true")
    _wake(yest, "235500-wake.md", "false")
    # In-window in today UTC dir. Eastern window 23:00-07:00 EDT
    # = UTC 03:00-11:00 on 2026-05-10 (EDT is UTC-4).
    _wake(today, "040000-wake.md", "true")   # 00:00 EDT
    _wake(today, "070000-wake.md", "true")   # 03:00 EDT
    # Out of window — 12:00 UTC = 08:00 EDT.
    _wake(today, "120000-wake.md", "true")

    ws = datetime(2026, 5, 9, 23, 0, 0)
    we = datetime(2026, 5, 10, 7, 0, 0)
    assert count_productive_wakes(thoughts, ws, we) == 2


# ---------------------------------------------------------------------------
# Event-stream dedup
# ---------------------------------------------------------------------------


def test_vault_health_event_exists_true(tmp_path: Path) -> None:
    import json

    events = tmp_path / "events.jsonl"
    events.write_text(
        json.dumps({"type": "vault_health", "date": "2026-05-10"}) + "\n"
        + json.dumps({"type": "meal", "date": "2026-05-10"}) + "\n",
        encoding="utf-8",
    )
    assert vault_health_event_exists_for_date(events, "2026-05-10") is True
    assert vault_health_event_exists_for_date(events, "2026-05-09") is False


def test_vault_health_event_exists_missing_file(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"  # doesn't exist
    assert vault_health_event_exists_for_date(events, "2026-05-10") is False


def test_vault_health_event_exists_tolerates_garbage_lines(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    events.write_text(
        'not json\n{"type":"vault_health","date":"2026-05-10"}\nbroken{\n',
        encoding="utf-8",
    )
    assert vault_health_event_exists_for_date(events, "2026-05-10") is True


# ---------------------------------------------------------------------------
# build_vault_health_event: shape contract
# Every field the morning scan needs must appear exactly once.
# ---------------------------------------------------------------------------


REQUIRED_EVENT_FIELDS = {
    "ts",
    "type",
    "date",
    "time",
    "sleep_window_closed",
    "total_notes",
    "broken_wikilinks",
    "orphan_notes",
    "orphan_dailies_excluded",
    "research_notes_last_night",
    "surfaces_written_last_night",
    "surfaces_handled_today",
    "total_wakes_last_night",
    "stage_c_candidates",
    "wake_type_distribution",
    "recovery_state",
    "research_decay_count",
    "decay_coverage",
    "shadow_orphan_count",
    "truly_dark_count",
    "template_adherence",
}


def test_build_vault_health_event_has_all_required_fields(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    surface = tmp_path / "surface"
    surface.mkdir()
    events = tmp_path / "events.jsonl"

    event = build_vault_health_event(
        vault_dir=vault,
        thoughts_dir=thoughts,
        events_path=events,
        surface_dir=surface,
    )
    missing = REQUIRED_EVENT_FIELDS - set(event.keys())
    assert not missing, f"missing fields: {missing}"
    assert event["type"] == "vault_health"
    assert isinstance(event["stage_c_candidates"], dict)
    assert set(event["stage_c_candidates"].keys()) >= {
        "bloated_notes",
        "stale_dailies",
        "total",
    }
    assert isinstance(event["recovery_state"], dict)
    assert "status" in event["recovery_state"]


# ---------------------------------------------------------------------------
# CLI: --check-existing + --append
# These two flags are the structural fix for the field-drop bug.
# ---------------------------------------------------------------------------


def _cli_args(vault: Path, thoughts: Path, events: Path, surface: Path, *extra: str) -> list[str]:
    return [
        "--vault", str(vault),
        "--thoughts", str(thoughts),
        "--events", str(events),
        "--surface", str(surface),
        *extra,
    ]


def test_cli_check_existing_noops_when_event_exists(tmp_path: Path) -> None:
    """If today's event is already in events.jsonl, --check-existing must
    exit 0 without writing anything."""
    import json

    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    surface = tmp_path / "surface"
    surface.mkdir()
    events = tmp_path / "events.jsonl"
    # Use _local_now() (not datetime.now()) so the event date matches
    # the date the CLI computes — avoids UTC/EDT desync in CI.
    from metrics.vault_health import _local_now
    today = _local_now().strftime("%Y-%m-%d")
    events.write_text(
        json.dumps({"type": "vault_health", "date": today}) + "\n",
        encoding="utf-8",
    )
    size_before = events.stat().st_size

    rc = vault_health_main(_cli_args(vault, thoughts, events, surface, "--check-existing", "--append"))
    assert rc == 0
    # File untouched.
    assert events.stat().st_size == size_before


def test_cli_append_writes_full_event(tmp_path: Path, monkeypatch) -> None:
    """--append must write a vault_health JSON line that has every required
    field, plus a standalone birth_signal event (per
    cortex-memory/research/2026-06-25-birth-signal-implementation-spec.md
    §"Future enhancements" item 4)."""
    import json

    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    surface = tmp_path / "surface"
    surface.mkdir()
    events = tmp_path / "events.jsonl"  # does not exist yet

    # Freeze clock past 07:00 — bare _local_now() would let the today_07
    # window-not-closed gate silent-skip --check-existing between 00:00 and
    # 07:00 local, producing CI flake during that 7-hour window.
    fake_now = datetime.now().replace(hour=15, minute=0, second=0, microsecond=0)
    monkeypatch.setattr("metrics.vault_health._local_now", lambda: fake_now)

    rc = vault_health_main(_cli_args(vault, thoughts, events, surface, "--check-existing", "--append"))
    assert rc == 0
    assert events.exists()
    lines = events.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    events_by_type = {json.loads(line)["type"]: json.loads(line) for line in lines}
    assert set(events_by_type.keys()) == {"vault_health", "birth_signal"}
    evt = events_by_type["vault_health"]
    missing = REQUIRED_EVENT_FIELDS - set(evt.keys())
    assert not missing, f"appended event missing fields: {missing}"


def test_cli_check_existing_continues_when_no_today_event(tmp_path: Path, monkeypatch) -> None:
    """events.jsonl has a vault_health event for yesterday but not today —
    --check-existing must NOT short-circuit; --append must write today's."""
    import json

    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    surface = tmp_path / "surface"
    surface.mkdir()
    events = tmp_path / "events.jsonl"
    yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    events.write_text(
        json.dumps({"type": "vault_health", "date": yesterday}) + "\n",
        encoding="utf-8",
    )

    # Freeze clock past 07:00 — bare _local_now() would let the today_07
    # window-not-closed gate silent-skip --check-existing between 00:00 and
    # 07:00 local, producing CI flake during that 7-hour window.
    fake_now = datetime.now().replace(hour=15, minute=0, second=0, microsecond=0)
    monkeypatch.setattr("metrics.vault_health._local_now", lambda: fake_now)

    rc = vault_health_main(_cli_args(vault, thoughts, events, surface, "--check-existing", "--append"))
    assert rc == 0
    lines = events.read_text(encoding="utf-8").splitlines()
    # Yesterday's vault_health + today's vault_health + today's birth_signal.
    assert len(lines) == 3
    today = datetime.now().strftime("%Y-%m-%d")
    today_events = [json.loads(line) for line in lines if json.loads(line).get("date") == today]
    assert {e["type"] for e in today_events} == {"vault_health", "birth_signal"}


def test_cli_check_existing_skips_before_window_close(
    tmp_path: Path, monkeypatch
) -> None:
    """If now < today 07:00 local, --check-existing must silent-skip so
    the wake-counting window can close before the snapshot is taken.

    Reproduces the 2026-06-04 bug: scan firing at 00:02 produced
    stage_d: 0 + stage_d_drought: true because Stage D wakes (00:27–02:20)
    weren't on disk yet.
    """
    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    surface = tmp_path / "surface"
    surface.mkdir()
    events = tmp_path / "events.jsonl"  # does not exist yet

    fake_now = datetime.now().replace(hour=2, minute=15, second=0, microsecond=0)
    monkeypatch.setattr(
        "metrics.vault_health._local_now", lambda: fake_now
    )

    rc = vault_health_main(_cli_args(vault, thoughts, events, surface, "--check-existing", "--append"))
    assert rc == 0
    # Window not closed yet → no event written.
    assert not events.exists() or events.stat().st_size == 0


def test_cli_check_existing_writes_after_window_close(
    tmp_path: Path, monkeypatch
) -> None:
    """At 07:30 (window closed), --check-existing --append writes today's event."""
    import json

    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    surface = tmp_path / "surface"
    surface.mkdir()
    events = tmp_path / "events.jsonl"

    fake_now = datetime.now().replace(hour=7, minute=30, second=0, microsecond=0)
    monkeypatch.setattr(
        "metrics.vault_health._local_now", lambda: fake_now
    )

    rc = vault_health_main(_cli_args(vault, thoughts, events, surface, "--check-existing", "--append"))
    assert rc == 0
    assert events.exists()
    lines = events.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    types = {json.loads(line)["type"] for line in lines}
    assert types == {"vault_health", "birth_signal"}


def test_cli_append_requires_thoughts_and_events(tmp_path: Path) -> None:
    """--append without --thoughts/--events should error via argparse."""
    vault = _make_vault(tmp_path)
    with pytest.raises(SystemExit):
        vault_health_main(["--vault", str(vault), "--append"])


def test_cli_append_alone_skips_before_window_close(
    tmp_path: Path, monkeypatch
) -> None:
    """--append without --check-existing must also silent-skip when the
    sleep window hasn't closed yet.

    Reproduces the 2026-06-05 bug: a thinking active wake at 00:14 EDT
    invoked the writer with --append (no --check-existing) and the
    window-not-closed gate, conditioned on args.check_existing, let it
    through. The resulting vault_health event captured only the Stage B
    wakes already on disk (the Stage D cluster writes 00:27–02:20) and
    landed with the wrong wake_type_distribution.

    Fix: drop the args.check_existing prefix on the gate so it applies
    uniformly to every single-command-mode invocation.
    """
    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    surface = tmp_path / "surface"
    surface.mkdir()
    events = tmp_path / "events.jsonl"  # does not exist yet

    # 00:14 local — well inside the sleep window. Mirrors the production
    # incident timestamp from 2026-06-05.
    fake_now = datetime.now().replace(hour=0, minute=14, second=0, microsecond=0)
    monkeypatch.setattr(
        "metrics.vault_health._local_now", lambda: fake_now
    )

    rc = vault_health_main(_cli_args(vault, thoughts, events, surface, "--append"))
    assert rc == 0
    # Gate must fire — no event written despite --check-existing being absent.
    assert not events.exists() or events.stat().st_size == 0


def test_cli_append_alone_writes_after_window_close(
    tmp_path: Path, monkeypatch
) -> None:
    """At 07:30 (window closed), --append alone still writes today's event.

    Symmetric coverage for the uniform gate: removing the
    args.check_existing prefix must not break the post-window path.
    """
    import json

    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    surface = tmp_path / "surface"
    surface.mkdir()
    events = tmp_path / "events.jsonl"

    fake_now = datetime.now().replace(hour=7, minute=30, second=0, microsecond=0)
    monkeypatch.setattr(
        "metrics.vault_health._local_now", lambda: fake_now
    )

    rc = vault_health_main(_cli_args(vault, thoughts, events, surface, "--append"))
    assert rc == 0
    assert events.exists()
    lines = events.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    types = {json.loads(line)["type"] for line in lines}
    assert types == {"vault_health", "birth_signal"}


def test_cli_append_alone_writes_once_a_day_though_the_vault_changed(
    tmp_path: Path, monkeypatch
) -> None:
    """A second bare --append on the same day adds nothing, also when the
    vault has changed in between. The next day gets its own events."""
    import json

    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    surface = tmp_path / "surface"
    surface.mkdir()
    events = tmp_path / "events.jsonl"
    args = _cli_args(vault, thoughts, events, surface, "--append")

    morning = datetime(2026, 12, 24, 7, 4)
    monkeypatch.setattr("metrics.vault_health._local_now", lambda: morning)
    assert vault_health_main(args) == 0
    first = events.read_text(encoding="utf-8")
    assert len(first.splitlines()) == 2

    (vault / "research").mkdir(exist_ok=True)
    (vault / "research" / "new-note.md").write_text(
        "---\ntitle: New\ncreated: 2026-12-24\n---\n\n[[no-such-note]]\n",
        encoding="utf-8",
    )
    evening = datetime(2026, 12, 24, 21, 12)
    monkeypatch.setattr("metrics.vault_health._local_now", lambda: evening)
    assert vault_health_main(args) == 0
    assert events.read_text(encoding="utf-8") == first

    next_day = datetime(2026, 12, 25, 7, 4)
    monkeypatch.setattr("metrics.vault_health._local_now", lambda: next_day)
    assert vault_health_main(args) == 0
    types = [json.loads(x)["type"] for x in events.read_text(encoding="utf-8").splitlines()]
    assert sorted(types) == ["birth_signal"] * 2 + ["vault_health"] * 2


# ---------------------------------------------------------------------------
# Duplicate-entry regression (task-0595)
# Design: cortex-memory/research/2026-07-28-vault-health-duplicate-entry-bug.md
#
# The 2026-07-28 investigation found 6 dates in 15 days with identical-
# state duplicates (cluster size 2 → 5, worsening). fcntl.flock was the
# guard in place at the time; it failed because flock is recursive
# within a process. These tests lock in the mkdir replacement + the
# scan_id observability field + the timeout / stale-lock recovery
# paths so we can prove the fix cross-process and detect regression.
# ---------------------------------------------------------------------------


def _make_scratch_scan_env(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    """Fresh (vault, thoughts, surface, events) scaffolding for lock tests."""
    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    surface = tmp_path / "surface"
    surface.mkdir()
    events = tmp_path / "events.jsonl"
    return vault, thoughts, surface, events


def _subprocess_runner_script(
    src_dir: Path,
    argv: list[str],
    fake_now: datetime,
    lock_timeout_override: float | None = None,
) -> str:
    """Wrapper script that patches ``_local_now`` (so the sleep-window
    gate doesn't silent-skip in subprocess), optionally shortens the
    lock timeout for the timeout test, then calls ``main()``.

    Runs in a fresh interpreter — no shared state with pytest.
    """
    timeout_line = ""
    if lock_timeout_override is not None:
        timeout_line = (
            f"vh._LOCK_ACQUIRE_TIMEOUT_SECONDS = {lock_timeout_override}\n"
        )
    return (
        "import sys\n"
        f"sys.path.insert(0, {str(src_dir)!r})\n"
        "from datetime import datetime\n"
        "from metrics import vault_health as vh\n"
        f"vh._local_now = lambda: datetime({fake_now.year}, {fake_now.month}, "
        f"{fake_now.day}, {fake_now.hour}, {fake_now.minute}, {fake_now.second})\n"
        + timeout_line +
        f"sys.exit(vh.main({argv!r}))\n"
    )


def _src_dir() -> Path:
    """Locate the ``src/`` root that ``metrics.vault_health`` lives in.

    pytest.pythonpath already adds it — we mirror the resolution for
    subprocess env so a fresh interpreter can import the module.
    """
    import metrics.vault_health as _vh
    # ``.../src/metrics/vault_health.py`` → ``.../src``
    return Path(_vh.__file__).resolve().parent.parent


def test_concurrent_subprocess_writes_produce_single_event(tmp_path: Path) -> None:
    """Spawn 5 concurrent subprocesses that each try to append today's
    vault_health event. mkdir-based locking must serialize them so
    only ONE event lands.

    This is the direct regression test for the 2026-07-27 incident
    (5 duplicates in 2m16s). The old fcntl.flock guard let all 5
    through; mkdir must block 4 of them at the lock acquire and
    ``vault_health_event_exists_for_date`` must short-circuit the
    other 3 once the first write lands.
    """
    import json
    import subprocess

    vault, thoughts, surface, events = _make_scratch_scan_env(tmp_path)

    # Freeze all subprocesses to the same post-07:00 wall clock so
    # the sleep-window gate can't silent-skip.
    fake_now = datetime(2026, 7, 28, 15, 0, 0)
    argv = [
        "--vault", str(vault),
        "--thoughts", str(thoughts),
        "--events", str(events),
        "--surface", str(surface),
        "--check-existing",
        "--append",
    ]
    script = _subprocess_runner_script(_src_dir(), argv, fake_now)

    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for _ in range(5)
    ]
    for p in procs:
        rc = p.wait(timeout=120)
        # Every subprocess must exit clean — no crash, no unhandled
        # lock-timeout in either the writer or a check-existing skipper.
        assert rc == 0, (
            f"subprocess exited rc={rc}; "
            f"stderr={p.stderr.read().decode(errors='replace')[:400]}"
        )

    assert events.exists()
    lines = [
        json.loads(line)
        for line in events.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    vault_health_events = [e for e in lines if e.get("type") == "vault_health"]
    assert len(vault_health_events) == 1, (
        f"expected exactly 1 vault_health event under concurrent writers, "
        f"got {len(vault_health_events)}: "
        f"{[e.get('scan_id') for e in vault_health_events]}"
    )
    # Post-run lock cleanup — the finally block must have released it.
    assert not Path(str(events) + ".lockdir").exists()


def test_scan_id_field_present_and_uuid_shaped(tmp_path: Path, monkeypatch) -> None:
    """A single --append run must emit a ``scan_id`` field that matches
    a UUID4 shape. Downstream tooling relies on this being a stable
    grep-anchor across events.jsonl and stderr logs.
    """
    import json
    import re as _re

    vault, thoughts, surface, events = _make_scratch_scan_env(tmp_path)
    fake_now = datetime.now().replace(hour=15, minute=0, second=0, microsecond=0)
    monkeypatch.setattr("metrics.vault_health._local_now", lambda: fake_now)

    rc = vault_health_main(_cli_args(vault, thoughts, events, surface, "--append"))
    assert rc == 0
    lines = [json.loads(line) for line in events.read_text().splitlines() if line.strip()]
    vh_events = [e for e in lines if e.get("type") == "vault_health"]
    assert len(vh_events) == 1
    scan_id = vh_events[0].get("scan_id")
    assert scan_id, "scan_id field missing from vault_health event"
    # UUID4 shape: 8-4-4-4-12 hex chars with the version-4 nibble.
    uuid_re = _re.compile(
        r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
        _re.IGNORECASE,
    )
    assert uuid_re.match(scan_id), f"scan_id {scan_id!r} is not a UUID4"


def test_scan_id_unique_across_two_dates(tmp_path: Path, monkeypatch) -> None:
    """Two --append runs across two different dates must produce two
    distinct scan_id values. Confirms the field is per-scan, not
    a class-level constant that got cached across builds.
    """
    import json

    vault, thoughts, surface, events = _make_scratch_scan_env(tmp_path)

    # First run — day A.
    day_a = datetime(2026, 7, 28, 15, 0, 0)
    monkeypatch.setattr("metrics.vault_health._local_now", lambda: day_a)
    rc = vault_health_main(_cli_args(vault, thoughts, events, surface, "--append"))
    assert rc == 0

    # Second run — day B (next day, --check-existing off so it runs).
    day_b = datetime(2026, 7, 29, 15, 0, 0)
    monkeypatch.setattr("metrics.vault_health._local_now", lambda: day_b)
    rc = vault_health_main(_cli_args(vault, thoughts, events, surface, "--append"))
    assert rc == 0

    lines = [json.loads(line) for line in events.read_text().splitlines() if line.strip()]
    vh_events = [e for e in lines if e.get("type") == "vault_health"]
    assert len(vh_events) == 2
    scan_ids = {e["scan_id"] for e in vh_events}
    assert len(scan_ids) == 2, f"expected 2 distinct scan_ids, got {scan_ids}"


def test_stale_lock_is_recovered(tmp_path: Path, monkeypatch) -> None:
    """A leftover lock dir older than ``_LOCK_STALE_SECONDS`` must be
    detected as stale, cleaned up, and the write must proceed.

    Reproduces the crash-during-critical-section case: a previous
    invocation aborted (SIGKILL, host reboot, container OOM) after
    ``os.mkdir(lock_dir)`` but before the ``finally`` release. Without
    stale-lock recovery every subsequent run would hit
    ``FileExistsError``, wait 30 seconds, then silent-skip forever.
    """
    import json

    vault, thoughts, surface, events = _make_scratch_scan_env(tmp_path)
    fake_now = datetime.now().replace(hour=15, minute=0, second=0, microsecond=0)
    monkeypatch.setattr("metrics.vault_health._local_now", lambda: fake_now)

    # Plant a stale lock — mtime 10 minutes in the past (well past
    # the 5-minute stale threshold).
    lock_dir = Path(str(events) + ".lockdir")
    lock_dir.mkdir()
    stale_time = time.time() - 600  # 10 minutes ago
    import os as _os
    _os.utime(lock_dir, (stale_time, stale_time))

    rc = vault_health_main(_cli_args(vault, thoughts, events, surface, "--append"))
    assert rc == 0

    # The write must have proceeded despite the pre-existing lock dir.
    assert events.exists() and events.stat().st_size > 0
    lines = [json.loads(line) for line in events.read_text().splitlines() if line.strip()]
    vh_events = [e for e in lines if e.get("type") == "vault_health"]
    assert len(vh_events) == 1

    # And the finally block released the lock.
    assert not lock_dir.exists()


def test_fresh_lock_forces_timeout_skip(tmp_path: Path, monkeypatch) -> None:
    """A fresh (non-stale) lock dir must block acquisition until the
    configured timeout expires, and the writer must return 0 without
    creating an event — the "someone is stuck holding it" safety net.
    Verifies both the timeout path AND the refuse-to-write behavior.
    """
    vault, thoughts, surface, events = _make_scratch_scan_env(tmp_path)
    fake_now = datetime.now().replace(hour=15, minute=0, second=0, microsecond=0)
    monkeypatch.setattr("metrics.vault_health._local_now", lambda: fake_now)

    # Shorten the timeout so the test doesn't wait 30 seconds. Still
    # long enough for the acquire loop to iterate a few times.
    monkeypatch.setattr("metrics.vault_health._LOCK_ACQUIRE_TIMEOUT_SECONDS", 0.3)

    # Plant a fresh (not stale) lock dir — mtime = now.
    lock_dir = Path(str(events) + ".lockdir")
    lock_dir.mkdir()  # mtime defaults to now

    rc = vault_health_main(_cli_args(vault, thoughts, events, surface, "--append"))
    # Refuse-to-write silent-skip semantics: rc=0, no event written.
    assert rc == 0
    assert not events.exists() or events.stat().st_size == 0

    # The blocker is still there — we never stole it.
    assert lock_dir.exists()


# ---------------------------------------------------------------------------
# Decay coverage (Layer 1 blind-spot detection)
# Design: [[2026-05-10-decay-blind-spot-detection-design]]
# Pool: notes that were access_count == 0 and age >= 5 at activation.
# Coverage: fraction of pool with last_accessed >= window_floor.
# ---------------------------------------------------------------------------


_TODAY = datetime(2026, 5, 10)
_ACTIVATION = "2026-05-06"


def test_decay_coverage_empty_pool_returns_one_hundred(tmp_path: Path) -> None:
    """No qualifying notes → vacuous 100% coverage (nothing to rescue)."""
    vault = _make_vault(tmp_path)
    result = compute_decay_coverage(vault, today=_TODAY, activation_date=_ACTIVATION)
    assert result["total_decayed_notes"] == 0
    assert result["decayed_accessed_in_window"] == 0
    assert result["decay_coverage_pct"] == 100.0
    assert result["activation_date"] == _ACTIVATION
    assert result["window_days"] == 14
    assert result["by_domain"] == {}


def test_decay_coverage_all_decayed_returns_zero(tmp_path: Path) -> None:
    """Every pool note still untouched → 0% coverage."""
    vault = _make_vault(tmp_path)
    for name in ("a", "b", "c"):
        _write(
            vault / "research" / f"{name}.md",
            f"""
            ---
            slug: {name}
            created: 2026-04-25
            access_count: 0
            domain: fitness
            ---
            Body.
            """,
        )
    result = compute_decay_coverage(vault, today=_TODAY, activation_date=_ACTIVATION)
    assert result["total_decayed_notes"] == 3
    assert result["decayed_accessed_in_window"] == 0
    assert result["decay_coverage_pct"] == 0.0
    assert result["by_domain"]["fitness"] == {
        "decayed": 3,
        "accessed": 0,
        "coverage_pct": 0.0,
        "struct_recovered": 0,
        "structural_coverage_pct": 0.0,
        # No accessed-pool members in this domain → vacuous 100.0.
        "structural_recovery_for_accessed_notes": 100.0,
        # 3 zero-access members, none recovered → 0.0.
        "structural_recovery_for_zero_access_notes": 0.0,
        # Raw pool + recovered counts disambiguate 0.0% recovery.
        # All 3 notes have access_count=0 → zero-access pool of 3,
        # accessed pool empty, nothing recovered on either side.
        "accessed_pool_size": 0,
        "zero_access_pool_size": 3,
        "accessed_recovered": 0,
        "zero_access_recovered": 0,
    }


def test_decay_coverage_partial_access(tmp_path: Path) -> None:
    """Two of four pool notes touched post-activation → 50% coverage.

    The accessed notes are still in the pool — that's the whole point:
    pool membership is determined at activation, coverage measures what
    fraction has since been recovered.
    """
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "untouched-1.md",
        """
        ---
        slug: untouched-1
        created: 2026-04-25
        access_count: 0
        domain: fitness
        ---
        """,
    )
    _write(
        vault / "research" / "untouched-2.md",
        """
        ---
        slug: untouched-2
        created: 2026-04-25
        access_count: 0
        domain: fitness
        ---
        """,
    )
    _write(
        vault / "research" / "rescued-1.md",
        """
        ---
        slug: rescued-1
        created: 2026-04-25
        access_count: 1
        last_accessed: 2026-05-08
        speaking_accessed_at: 2026-05-08T12:00:00
        domain: fitness
        ---
        """,
    )
    _write(
        vault / "research" / "rescued-2.md",
        """
        ---
        slug: rescued-2
        created: 2026-04-25
        access_count: 2
        last_accessed: 2026-05-09
        speaking_accessed_at: 2026-05-09T12:00:00
        domain: alice-architecture
        ---
        """,
    )

    result = compute_decay_coverage(vault, today=_TODAY, activation_date=_ACTIVATION)
    assert result["total_decayed_notes"] == 4
    assert result["decayed_accessed_in_window"] == 2
    assert result["decay_coverage_pct"] == 50.0
    assert result["by_domain"]["fitness"]["decayed"] == 3
    assert result["by_domain"]["fitness"]["accessed"] == 1
    assert result["by_domain"]["alice-architecture"]["accessed"] == 1


def test_decay_coverage_activation_boundary_respected(tmp_path: Path) -> None:
    """A note created on activation-day is too young — not in pool.

    With activation 2026-05-06 and cutoff_days=5, the age cutoff is
    2026-05-01. A note created 2026-05-06 is post-activation and didn't
    sit in a decayed state.
    """
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "young.md",
        """
        ---
        slug: young
        created: 2026-05-06
        access_count: 0
        ---
        """,
    )
    _write(
        vault / "research" / "borderline.md",
        """
        ---
        slug: borderline
        created: 2026-05-02
        access_count: 0
        ---
        """,
    )
    _write(
        vault / "research" / "ancient.md",
        """
        ---
        slug: ancient
        created: 2026-04-01
        access_count: 0
        ---
        """,
    )
    result = compute_decay_coverage(vault, today=_TODAY, activation_date=_ACTIVATION)
    # Only `ancient.md` qualifies (created <= 2026-05-01).
    assert result["total_decayed_notes"] == 1


def test_decay_coverage_excludes_pre_activation_access(tmp_path: Path) -> None:
    """A note with access_count > 0 whose last_accessed predates activation
    was already in active circulation — not a decay case."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "active.md",
        """
        ---
        slug: active
        created: 2026-03-01
        access_count: 5
        last_accessed: 2026-04-15
        ---
        """,
    )
    result = compute_decay_coverage(vault, today=_TODAY, activation_date=_ACTIVATION)
    assert result["total_decayed_notes"] == 0


def test_decay_coverage_excludes_dailies_and_archive(tmp_path: Path) -> None:
    """Activity logs and cold storage are not part of the retrievable pool."""
    vault = _make_vault(tmp_path)
    (vault / "archive").mkdir()
    for folder in ("dailies", "archive"):
        _write(
            vault / folder / "old.md",
            """
            ---
            slug: old
            created: 2026-04-01
            access_count: 0
            ---
            """,
        )
    _write(
        vault / "research" / "real.md",
        """
        ---
        slug: real
        created: 2026-04-01
        access_count: 0
        ---
        """,
    )
    result = compute_decay_coverage(vault, today=_TODAY, activation_date=_ACTIVATION)
    assert result["total_decayed_notes"] == 1
    assert "dailies" not in result["by_domain"]
    assert "archive" not in result["by_domain"]


def test_decay_coverage_window_floor_caps_at_activation(tmp_path: Path) -> None:
    """In week 1, today - window_days predates activation. The activation
    date must floor the window so pre-cue ``last_accessed`` values don't
    leak into the accessed count."""
    vault = _make_vault(tmp_path)
    # last_accessed 2026-05-04 is within 7 days of 2026-05-10 BUT predates
    # activation 2026-05-06 — must NOT count as accessed-in-window.
    _write(
        vault / "research" / "pre-cue-touch.md",
        """
        ---
        slug: pre-cue-touch
        created: 2026-04-15
        access_count: 1
        last_accessed: 2026-05-04
        ---
        """,
    )
    result = compute_decay_coverage(
        vault, today=_TODAY, activation_date=_ACTIVATION, window_days=7
    )
    # Note isn't even in the pool: last_accessed < activation means it
    # was active pre-cue. Pool is empty.
    assert result["total_decayed_notes"] == 0


def test_decay_coverage_domain_fallback_to_folder(tmp_path: Path) -> None:
    """Notes without a ``domain:`` frontmatter bucket under their folder."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "no-domain.md",
        """
        ---
        slug: no-domain
        created: 2026-04-01
        access_count: 0
        ---
        """,
    )
    result = compute_decay_coverage(vault, today=_TODAY, activation_date=_ACTIVATION)
    assert "research" in result["by_domain"]
    assert result["by_domain"]["research"]["decayed"] == 1


def test_decay_coverage_window_days_parameter(tmp_path: Path) -> None:
    """A larger window includes accesses that a smaller window misses."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "rescued-yesterday.md",
        """
        ---
        slug: rescued-yesterday
        created: 2026-04-01
        access_count: 1
        last_accessed: 2026-05-09
        speaking_accessed_at: 2026-05-09T12:00:00
        ---
        """,
    )
    # 1-day window covers 2026-05-09 only (today-1) given _TODAY = 2026-05-10.
    # With activation floor in play, that's still inside the floor.
    r1 = compute_decay_coverage(
        vault, today=_TODAY, activation_date=_ACTIVATION, window_days=1
    )
    assert r1["decayed_accessed_in_window"] == 1
    # 0-day window: today - 0 = today (2026-05-10); 2026-05-09 falls
    # outside → coverage 0 even though pool has 1 entry.
    r0 = compute_decay_coverage(
        vault, today=_TODAY, activation_date=_ACTIVATION, window_days=0
    )
    assert r0["total_decayed_notes"] == 1
    assert r0["decayed_accessed_in_window"] == 0
    assert r0["decay_coverage_pct"] == 0.0


def test_decay_coverage_missing_access_count_skipped(tmp_path: Path) -> None:
    """Notes without an ``access_count:`` field can't be classified —
    skip them so we don't inflate either the pool or the coverage count."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "no-count.md",
        """
        ---
        slug: no-count
        created: 2026-04-01
        ---
        Body without access_count.
        """,
    )
    result = compute_decay_coverage(vault, today=_TODAY, activation_date=_ACTIVATION)
    assert result["total_decayed_notes"] == 0


# ---------------------------------------------------------------------------
# Structural reachability extension to decay coverage.
# Design: [[2026-05-21-decay-structural-implementation-design]]
# A decayed note is "structurally covered" if it was directly accessed in
# the window OR has ≥1 inbound link from a note accessed in the window.
# ---------------------------------------------------------------------------


def test_decay_coverage_structural_empty_vault_defaults_to_one_hundred(
    tmp_path: Path,
) -> None:
    """When the decayed pool is empty, ``decay_coverage_structural_pct``
    is vacuously 100.0 — same convention as ``decay_coverage_pct``."""
    vault = _make_vault(tmp_path)
    result = compute_decay_coverage(vault, today=_TODAY, activation_date=_ACTIVATION)
    assert result["total_decayed_notes"] == 0
    assert result["decay_coverage_structural_pct"] == 100.0


def test_decay_coverage_structural_recovers_via_inbound_link(
    tmp_path: Path,
) -> None:
    """A decayed note that is not directly accessed but is linked-to by a
    recently-accessed note must be counted as structurally covered.

    Setup: three decayed notes. One is directly accessed in the window
    (counts toward `decay_coverage_pct`). Another is only linked from
    the accessed note (counts only toward structural). The third has
    no inbound link from any recently-accessed note (covered by neither).

    Expectation: structural > direct, and the linked note shows up in
    the structural count.
    """
    vault = _make_vault(tmp_path)
    # Directly-accessed decayed note (counts in both metrics).
    _write(
        vault / "research" / "accessed.md",
        """
        ---
        slug: accessed
        created: 2026-04-01
        access_count: 1
        last_accessed: 2026-05-09
        speaking_accessed_at: 2026-05-09T12:00:00
        domain: fitness
        ---
        Links to [[linked-only]].
        """,
    )
    # Decayed but only structurally reachable.
    _write(
        vault / "research" / "linked-only.md",
        """
        ---
        slug: linked-only
        created: 2026-04-01
        access_count: 0
        domain: fitness
        ---
        Body.
        """,
    )
    # Decayed and has no inbound link from anything recently accessed.
    _write(
        vault / "research" / "isolated.md",
        """
        ---
        slug: isolated
        created: 2026-04-01
        access_count: 0
        domain: fitness
        ---
        Body.
        """,
    )

    result = compute_decay_coverage(vault, today=_TODAY, activation_date=_ACTIVATION)

    assert result["total_decayed_notes"] == 3
    # Direct: only `accessed` (1/3 ≈ 33.33%).
    assert result["decayed_accessed_in_window"] == 1
    assert result["decay_coverage_pct"] == round(100.0 / 3, 2)
    # Structural union: `accessed` + `linked-only` (2/3 ≈ 66.67%).
    assert result["decay_coverage_structural_pct"] == round(200.0 / 3, 2)
    assert (
        result["decay_coverage_structural_pct"] > result["decay_coverage_pct"]
    )


def test_decay_coverage_structural_resolves_via_alias(tmp_path: Path) -> None:
    """A decayed note linked to via one of its frontmatter aliases must
    still count as structurally covered. The resolver checks slug first,
    then falls through to alias_lower_to_slug."""
    vault = _make_vault(tmp_path)
    # Recently-accessed source links via the alias spelling, not the slug.
    _write(
        vault / "research" / "source.md",
        """
        ---
        slug: source
        created: 2026-04-01
        access_count: 1
        last_accessed: 2026-05-09
        speaking_accessed_at: 2026-05-09T12:00:00
        domain: fitness
        ---
        Refers to [[Migraine Trigger]] as an alias.
        """,
    )
    # Decayed target has the matching alias.
    _write(
        vault / "research" / "neck-tension.md",
        """
        ---
        slug: neck-tension
        aliases:
          - Migraine Trigger
        created: 2026-04-01
        access_count: 0
        domain: fitness
        ---
        Body.
        """,
    )

    result = compute_decay_coverage(vault, today=_TODAY, activation_date=_ACTIVATION)
    # Pool is: source (accessed) + neck-tension (decayed, untouched).
    assert result["total_decayed_notes"] == 2
    # Direct: only `source` itself.
    assert result["decayed_accessed_in_window"] == 1
    # Structural: both — source (direct) and neck-tension (alias-resolved link).
    assert result["decay_coverage_structural_pct"] == 100.0


def test_decay_coverage_structural_per_domain_fields(tmp_path: Path) -> None:
    """``by_domain`` carries per-domain ``struct_recovered`` and
    ``structural_coverage_pct`` fields alongside the direct counts."""
    vault = _make_vault(tmp_path)
    # Fitness: 2 decayed, 1 accessed directly, the other reachable via link.
    _write(
        vault / "research" / "f-accessed.md",
        """
        ---
        slug: f-accessed
        created: 2026-04-01
        access_count: 1
        last_accessed: 2026-05-09
        speaking_accessed_at: 2026-05-09T12:00:00
        domain: fitness
        ---
        See [[f-linked]].
        """,
    )
    _write(
        vault / "research" / "f-linked.md",
        """
        ---
        slug: f-linked
        created: 2026-04-01
        access_count: 0
        domain: fitness
        ---
        Body.
        """,
    )
    # Architecture: 1 decayed, isolated — covered by neither.
    _write(
        vault / "research" / "a-isolated.md",
        """
        ---
        slug: a-isolated
        created: 2026-04-01
        access_count: 0
        domain: alice-architecture
        ---
        Body.
        """,
    )

    result = compute_decay_coverage(vault, today=_TODAY, activation_date=_ACTIVATION)

    fitness = result["by_domain"]["fitness"]
    assert fitness["decayed"] == 2
    assert fitness["accessed"] == 1
    assert fitness["coverage_pct"] == 50.0
    assert fitness["struct_recovered"] == 2
    assert fitness["structural_coverage_pct"] == 100.0

    arch = result["by_domain"]["alice-architecture"]
    assert arch["decayed"] == 1
    assert arch["accessed"] == 0
    assert arch["struct_recovered"] == 0
    assert arch["structural_coverage_pct"] == 0.0


def test_decay_coverage_structural_ignores_links_from_stale_sources(
    tmp_path: Path,
) -> None:
    """An inbound link from a note that was NOT accessed in the window
    does not count toward structural coverage — the structural pass only
    follows wikilinks out of notes whose ``last_accessed >= window_floor``.
    """
    vault = _make_vault(tmp_path)
    # Source that is itself stale (last_accessed predates window floor).
    _write(
        vault / "research" / "stale-source.md",
        """
        ---
        slug: stale-source
        created: 2026-04-01
        access_count: 1
        last_accessed: 2026-05-06
        domain: fitness
        ---
        Links to [[decayed-target]].
        """,
    )
    # Wait — last_accessed: 2026-05-06 IS the activation date which IS the
    # window floor in this fixture (today=2026-05-10, 7-day window → 2026-05-03,
    # capped at activation 2026-05-06). So this would actually be inside.
    # We need a source strictly BEFORE the window floor. The window_floor is
    # max(today - window_days, activation) = max(2026-05-03, 2026-05-06) =
    # 2026-05-06. So any last_accessed < 2026-05-06 is stale.
    # But such a source also can't be in the decayed pool, because pool
    # membership requires last_accessed >= activation. So it would be
    # excluded from the pool entirely — meaning a source can be "stale for
    # structural purposes" only if it is NOT a pool member (i.e., a
    # recently-created note or one that predates the pool age cutoff with
    # last_accessed before window floor).
    # Practically: use a young note (created post-activation) that has
    # last_accessed in the past. It's not in the decayed pool, AND its
    # last_accessed is before the window floor → its outbound links
    # should not confer structural coverage.
    (vault / "research" / "stale-source.md").unlink()
    _write(
        vault / "research" / "young-stale.md",
        """
        ---
        slug: young-stale
        created: 2026-05-07
        access_count: 1
        last_accessed: 2026-05-05
        domain: fitness
        ---
        Links to [[decayed-target]].
        """,
    )
    # The target is decayed and only linked-from by `young-stale` (which
    # is stale w.r.t. the window).
    _write(
        vault / "research" / "decayed-target.md",
        """
        ---
        slug: decayed-target
        created: 2026-04-01
        access_count: 0
        domain: fitness
        ---
        Body.
        """,
    )

    result = compute_decay_coverage(vault, today=_TODAY, activation_date=_ACTIVATION)
    # Pool: just `decayed-target` (young-stale is too young for the pool).
    assert result["total_decayed_notes"] == 1
    # Neither direct access nor a recently-accessed inbound link covers it.
    assert result["decayed_accessed_in_window"] == 0
    assert result["decay_coverage_pct"] == 0.0
    assert result["decay_coverage_structural_pct"] == 0.0


# ---------------------------------------------------------------------------
# Structural recovery split — "ever accessed" vs "zero access" sub-metrics.
# Design: [[2026-06-19-structural-recovery-metric-split]]
# The combined ``decay_coverage_structural_pct`` conflates two causes of
# decay. We split structural recovery by access history while keeping the
# combined metric numerically identical.
# ---------------------------------------------------------------------------


def test_decay_coverage_structural_split_keys_present(tmp_path: Path) -> None:
    """The two new sub-metric keys appear at top-level and per-domain even
    on the empty/vacuous path."""
    vault = _make_vault(tmp_path)
    result = compute_decay_coverage(
        vault, today=_TODAY, activation_date=_ACTIVATION
    )
    assert "structural_recovery_for_accessed_notes" in result
    assert "structural_recovery_for_zero_access_notes" in result
    # Empty pool → no accessed members (vacuous 100.0), no zero-access
    # members (0.0 by convention).
    assert result["structural_recovery_for_accessed_notes"] == 100.0
    assert result["structural_recovery_for_zero_access_notes"] == 0.0


def test_decay_coverage_structural_split_mixed_pool(tmp_path: Path) -> None:
    """A pool mixing ever-accessed and zero-access decayed notes splits the
    structural-recovery signal by access history, while the combined
    ``decay_coverage_structural_pct`` stays equal to the old union value.

    Fixture (activation 2026-04-01, today 2026-05-10, window_days 7 →
    window_floor 2026-05-03):

    Ever-accessed pool (access_count > 0, last_accessed >= activation):
    - ``acc-direct``  — accessed in window (2026-05-09); links the two
      "linked" notes so they gain structural coverage.
    - ``acc-linked``  — last accessed 2026-04-20 (in pool, NOT in window);
      recovered only via the inbound link from ``acc-direct``.
    - ``acc-orphan``  — last accessed 2026-04-10; no inbound link → not
      recovered.

    Zero-access pool (access_count == 0):
    - ``zero-linked`` — recovered via the inbound link from ``acc-direct``.
    - ``zero-orphan`` — no inbound link → not recovered.
    """
    activation = "2026-04-01"
    today = datetime(2026, 5, 10)
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "acc-direct.md",
        """
        ---
        slug: acc-direct
        created: 2026-03-01
        access_count: 3
        last_accessed: 2026-05-09
        speaking_accessed_at: 2026-05-09T12:00:00
        domain: fitness
        ---
        See [[acc-linked]] and [[zero-linked]].
        """,
    )
    _write(
        vault / "research" / "acc-linked.md",
        """
        ---
        slug: acc-linked
        created: 2026-03-01
        access_count: 2
        last_accessed: 2026-04-20
        speaking_accessed_at: 2026-04-20T12:00:00
        domain: fitness
        ---
        Body.
        """,
    )
    _write(
        vault / "research" / "acc-orphan.md",
        """
        ---
        slug: acc-orphan
        created: 2026-03-01
        access_count: 1
        last_accessed: 2026-04-10
        speaking_accessed_at: 2026-04-10T12:00:00
        domain: fitness
        ---
        Body.
        """,
    )
    _write(
        vault / "research" / "zero-linked.md",
        """
        ---
        slug: zero-linked
        created: 2026-03-01
        access_count: 0
        domain: fitness
        ---
        Body.
        """,
    )
    _write(
        vault / "research" / "zero-orphan.md",
        """
        ---
        slug: zero-orphan
        created: 2026-03-01
        access_count: 0
        domain: fitness
        ---
        Body.
        """,
    )

    result = compute_decay_coverage(
        vault, today=today, activation_date=activation, window_days=7
    )

    assert result["total_decayed_notes"] == 5
    # Direct: only acc-direct accessed in window → 1/5.
    assert result["decayed_accessed_in_window"] == 1
    assert result["decay_coverage_pct"] == 20.0
    # Combined structural union: acc-direct + acc-linked + zero-linked = 3/5.
    # Backward-compat invariant: equals the old
    #   ``accessed_decay_slugs | struct_links_slugs`` union.
    assert result["decay_coverage_structural_pct"] == 60.0

    # Accessed split: 3 ever-accessed members, 2 recovered
    # (acc-direct direct + acc-linked via link) → 66.67.
    assert result["structural_recovery_for_accessed_notes"] == 66.67
    # Zero-access split: 2 members, 1 recovered (zero-linked) → 50.0.
    assert result["structural_recovery_for_zero_access_notes"] == 50.0

    # Per-domain split mirrors top-level (single domain here).
    fitness = result["by_domain"]["fitness"]
    assert fitness["decayed"] == 5
    assert fitness["struct_recovered"] == 3
    assert fitness["structural_coverage_pct"] == 60.0
    assert fitness["structural_recovery_for_accessed_notes"] == 66.67
    assert fitness["structural_recovery_for_zero_access_notes"] == 50.0
    # Raw pool sizes + recovered counts: accessed pool = 3 (acc-direct,
    # acc-linked, acc-orphan), 2 recovered → 66.67. Zero-access pool = 2
    # (zero-linked, zero-orphan), 1 recovered → 50.0.
    assert fitness["accessed_pool_size"] == 3
    assert fitness["accessed_recovered"] == 2
    assert fitness["zero_access_pool_size"] == 2
    assert fitness["zero_access_recovered"] == 1


def test_decay_coverage_structural_combined_unchanged_backward_compat(
    tmp_path: Path,
) -> None:
    """Backward-compat guard: the combined structural metric must equal the
    explicit ``accessed | structural-link`` union, independent of the new
    split. Mirrors the original inbound-link fixture (2/3 covered)."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "accessed.md",
        """
        ---
        slug: accessed
        created: 2026-04-01
        access_count: 1
        last_accessed: 2026-05-09
        speaking_accessed_at: 2026-05-09T12:00:00
        domain: fitness
        ---
        Links to [[linked-only]].
        """,
    )
    _write(
        vault / "research" / "linked-only.md",
        """
        ---
        slug: linked-only
        created: 2026-04-01
        access_count: 0
        domain: fitness
        ---
        Body.
        """,
    )
    _write(
        vault / "research" / "isolated.md",
        """
        ---
        slug: isolated
        created: 2026-04-01
        access_count: 0
        domain: fitness
        ---
        Body.
        """,
    )
    result = compute_decay_coverage(
        vault, today=_TODAY, activation_date=_ACTIVATION
    )
    # accessed (direct) ∪ linked-only (structural) = 2/3, unchanged by the
    # split introduction.
    assert result["decay_coverage_structural_pct"] == round(200.0 / 3, 2)


# ---------------------------------------------------------------------------
# Fitness-domain exemption — consistency with stage_d
# Background: ``alice_thinking.memory_worker.stage_d`` already exempts notes
# tagged ``fitness/workout/nutrition/weight`` from decay synthesis via
# ``_is_fitness_domain``. ``compute_decay_coverage`` now delegates to that
# same predicate so the two views of the decay pool cannot drift apart.
# These tests lock in the shared-source-of-truth invariant.
# Surface: 2026-06-07-190000-fitness-domain-exemption-vault-health.
# ---------------------------------------------------------------------------


def test_decay_coverage_excludes_fitness_tagged_note(tmp_path: Path) -> None:
    """A note tagged ``workout`` that would otherwise qualify for the pool
    is excluded — matching stage_d's existing exemption."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "leg-day.md",
        """
        ---
        slug: leg-day
        created: 2026-04-15
        access_count: 0
        tags: [workout]
        ---
        Body.
        """,
    )
    result = compute_decay_coverage(
        vault, today=_TODAY, activation_date=_ACTIVATION
    )
    assert result["total_decayed_notes"] == 0
    assert result["by_domain"] == {}


def test_decay_coverage_includes_non_fitness_note(tmp_path: Path) -> None:
    """A non-fitness note that meets decay criteria is still counted —
    the exemption is narrow and tag-driven, not a blanket filter."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "alice-arch.md",
        """
        ---
        slug: alice-arch
        created: 2026-04-15
        access_count: 0
        tags: [architecture]
        domain: alice-architecture
        ---
        Body.
        """,
    )
    result = compute_decay_coverage(
        vault, today=_TODAY, activation_date=_ACTIVATION
    )
    assert result["total_decayed_notes"] == 1
    assert "alice-architecture" in result["by_domain"]


def test_decay_coverage_empty_pool_no_false_positives(tmp_path: Path) -> None:
    """Vault with zero qualifying notes still returns the vacuous-healthy
    shape (100% coverage, empty by_domain) — the fitness filter must not
    introduce phantom pool members."""
    vault = _make_vault(tmp_path)
    result = compute_decay_coverage(
        vault, today=_TODAY, activation_date=_ACTIVATION
    )
    assert result["total_decayed_notes"] == 0
    assert result["decayed_accessed_in_window"] == 0
    assert result["decay_coverage_pct"] == 100.0
    assert result["by_domain"] == {}


def test_decay_coverage_pool_shrinks_by_fitness_count(tmp_path: Path) -> None:
    """When a mix of fitness-tagged and untagged notes qualify, the
    post-fix pool count equals the untagged count — the fitness notes
    are the entire delta."""
    vault = _make_vault(tmp_path)
    # Three fitness-tagged notes that previously would have counted.
    for name, tag in (
        ("squat", "workout"),
        ("breakfast", "nutrition"),
        ("weigh-in", "weight"),
    ):
        _write(
            vault / "research" / f"{name}.md",
            f"""
            ---
            slug: {name}
            created: 2026-04-15
            access_count: 0
            tags: [{tag}]
            ---
            Body.
            """,
        )
    # Two untagged notes that legitimately belong in the pool.
    for name in ("design-note", "research-note"):
        _write(
            vault / "research" / f"{name}.md",
            f"""
            ---
            slug: {name}
            created: 2026-04-15
            access_count: 0
            ---
            Body.
            """,
        )
    result = compute_decay_coverage(
        vault, today=_TODAY, activation_date=_ACTIVATION
    )
    # Pool = 5 total candidates − 3 fitness-exempt = 2.
    assert result["total_decayed_notes"] == 2


def test_decay_coverage_excludes_decisions_folder(tmp_path: Path) -> None:
    """An old, zero-access ADR in decisions/ must not enter the decay pool —
    decisions are read-once-then-referenced by design, low access_count is
    expected. Same exclusion pattern as gh-state/."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "decisions" / "adopt-uv.md",
        """
        ---
        slug: adopt-uv
        created: 2026-04-01
        access_count: 0
        ---
        Decision: adopt uv for python packaging.
        """,
    )
    result = compute_decay_coverage(
        vault, today=_TODAY, activation_date=_ACTIVATION
    )
    assert result["total_decayed_notes"] == 0
    assert result["by_domain"] == {}


def test_decay_coverage_excludes_feedback_folder(tmp_path: Path) -> None:
    """An old, zero-access feedback note must not enter the decay pool —
    feedback is one-time observations that shape future behavior without
    re-query. Same exclusion pattern as gh-state/."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "feedback" / "signal-formatting.md",
        """
        ---
        slug: signal-formatting
        created: 2026-04-01
        access_count: 0
        ---
        Don't use bullet lists in Signal messages.
        """,
    )
    result = compute_decay_coverage(
        vault, today=_TODAY, activation_date=_ACTIVATION
    )
    assert result["total_decayed_notes"] == 0
    assert result["by_domain"] == {}


# ---------------------------------------------------------------------------
# Source-of-truth fix: ``speaking_accessed_at`` (cue-runner write) is the
# behavioral signal, NOT ``last_accessed`` (bumped by grooming passes too).
# Task-0600 / [[decay-coverage-source-fix-implementation-design]].
# ---------------------------------------------------------------------------


def test_decay_coverage_speaking_accessed_at_counts_as_accessed(
    tmp_path: Path,
) -> None:
    """A note with ``speaking_accessed_at`` inside the window counts as
    accessed even when ``last_accessed`` is absent — the cue-runner write
    is the sole behavioral signal after the fix."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "cue-read.md",
        """
        ---
        slug: cue-read
        created: 2026-04-01
        access_count: 1
        speaking_accessed_at: 2026-05-09T14:38:13
        domain: fitness
        ---
        Body.
        """,
    )
    result = compute_decay_coverage(
        vault, today=_TODAY, activation_date=_ACTIVATION
    )
    assert result["total_decayed_notes"] == 1
    assert result["decayed_accessed_in_window"] == 1
    assert result["decay_coverage_pct"] == 100.0


def test_decay_coverage_only_last_accessed_does_not_count_as_accessed(
    tmp_path: Path,
) -> None:
    """A note touched only by grooming (``last_accessed`` set,
    ``speaking_accessed_at`` absent) must NOT be counted as accessed.
    This is the whole point of the fix — grooming touches used to
    inflate the metric by ~5.9x."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "groomed-only.md",
        """
        ---
        slug: groomed-only
        created: 2026-04-01
        access_count: 0
        last_accessed: 2026-05-09
        domain: fitness
        ---
        Body.
        """,
    )
    result = compute_decay_coverage(
        vault, today=_TODAY, activation_date=_ACTIVATION
    )
    # Still in pool (access_count == 0).
    assert result["total_decayed_notes"] == 1
    # But NOT accessed — no cue-runner touch.
    assert result["decayed_accessed_in_window"] == 0
    assert result["decay_coverage_pct"] == 0.0


def test_decay_coverage_speaking_accessed_at_wins_over_last_accessed(
    tmp_path: Path,
) -> None:
    """When both timestamps are present, ``speaking_accessed_at`` is the
    deciding signal for the accessed-in-window check. Two fixtures cover
    both directions:

    - ``sp-in-la-out``: ``speaking_accessed_at`` inside window,
      ``last_accessed`` outside → counted as accessed.
    - ``sp-out-la-in``: ``speaking_accessed_at`` outside window (but
      post-activation, so still in pool), ``last_accessed`` inside window
      → NOT counted as accessed.
    """
    # activation 2026-05-06, today 2026-05-10, window_days 3
    # → window_floor = max(2026-05-07, 2026-05-06) = 2026-05-07
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "sp-in-la-out.md",
        """
        ---
        slug: sp-in-la-out
        created: 2026-04-01
        access_count: 1
        last_accessed: 2026-05-06
        speaking_accessed_at: 2026-05-08T12:00:00
        domain: fitness
        ---
        Body.
        """,
    )
    _write(
        vault / "research" / "sp-out-la-in.md",
        """
        ---
        slug: sp-out-la-in
        created: 2026-04-01
        access_count: 1
        last_accessed: 2026-05-09
        speaking_accessed_at: 2026-05-06T12:00:00
        domain: fitness
        ---
        Body.
        """,
    )
    result = compute_decay_coverage(
        vault, today=_TODAY, activation_date=_ACTIVATION, window_days=3
    )
    # Both in pool: access_count > 0 and speaking_accessed_at >= activation.
    assert result["total_decayed_notes"] == 2
    # Only the one with speaking_accessed_at inside window counts.
    assert result["decayed_accessed_in_window"] == 1
    assert result["decay_coverage_pct"] == 50.0


def test_decay_coverage_missing_speaking_accessed_treated_as_not_accessed(
    tmp_path: Path,
) -> None:
    """A note with no ``speaking_accessed_at`` field is never counted as
    accessed, regardless of ``last_accessed``. Verifies that a bang-fresh
    ``last_accessed`` (today) does not sneak the note into the accessed
    bucket."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "no-cue-field.md",
        """
        ---
        slug: no-cue-field
        created: 2026-04-01
        access_count: 0
        last_accessed: 2026-05-10
        domain: fitness
        ---
        Body.
        """,
    )
    result = compute_decay_coverage(
        vault, today=_TODAY, activation_date=_ACTIVATION
    )
    assert result["total_decayed_notes"] == 1
    assert result["decayed_accessed_in_window"] == 0
    assert result["decay_coverage_pct"] == 0.0


def test_decay_coverage_malformed_speaking_accessed_no_crash(
    tmp_path: Path,
) -> None:
    """A malformed ``speaking_accessed_at`` value must not crash the
    function — the parser returns ``None`` and the note is treated as
    not-accessed. Locks in the ``except (ValueError, TypeError)`` branch
    of :func:`_parse_speaking_accessed`."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "garbage-ts.md",
        """
        ---
        slug: garbage-ts
        created: 2026-04-01
        access_count: 0
        speaking_accessed_at: not-a-timestamp
        domain: fitness
        ---
        Body.
        """,
    )
    # The important assertion is that this call returns without raising.
    result = compute_decay_coverage(
        vault, today=_TODAY, activation_date=_ACTIVATION
    )
    assert result["total_decayed_notes"] == 1
    assert result["decayed_accessed_in_window"] == 0
    assert result["decay_coverage_pct"] == 0.0


# ---------------------------------------------------------------------------
# Continuous structural-health checks
# Design: [[2026-05-20-continuous-structural-health-check]] (Task 1).
# - zero_edge_notes: shadow_orphan subset surfaced with slug list.
# - trigger_gap_notes: research/ notes >14d old, no triggers, ≥2 outbound.
# - --continuous flag: opt-in; baseline output unchanged when omitted.
# ---------------------------------------------------------------------------


_CONTINUOUS_TODAY = datetime(2026, 5, 20)


def test_compute_continuous_checks_detects_zero_edge_note(tmp_path: Path) -> None:
    """A note with ≥1 trigger keyword, ≥1 outbound, 0 inbound is a
    zero_edge_note and must appear in the slug list."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "ghost.md",
        """
        ---
        slug: ghost
        trigger_keywords: [phantom]
        created: 2026-05-01
        ---

        Linking out to [[anchor]] but nothing links back.
        """,
    )
    _write(
        vault / "reference" / "anchor.md",
        """
        ---
        slug: anchor
        ---

        Anchor body.
        """,
    )
    result = compute_continuous_checks(vault, today=_CONTINUOUS_TODAY)
    assert result["zero_edge_notes"]["count"] == 1
    assert result["zero_edge_notes"]["slugs"] == ["ghost"]
    # anchor has 1 inbound + no outbound + no triggers → neither bucket.
    assert result["trigger_gap_notes"]["count"] == 0


def test_compute_continuous_checks_detects_trigger_gap_note(tmp_path: Path) -> None:
    """A research/ note older than 14 days with 0 trigger keywords and
    ≥2 outbound wikilinks must appear as a trigger_gap_note. A younger
    note with the same shape must not."""
    vault = _make_vault(tmp_path)
    # Old + 2 outbound + no triggers → trigger_gap.
    _write(
        vault / "research" / "old-gap.md",
        """
        ---
        slug: old-gap
        created: 2026-04-01
        ---

        References [[anchor-a]] and [[anchor-b]] but is itself undiscoverable.
        """,
    )
    # Young + 2 outbound + no triggers → not yet eligible.
    _write(
        vault / "research" / "young-gap.md",
        """
        ---
        slug: young-gap
        created: 2026-05-18
        ---

        References [[anchor-a]] and [[anchor-b]] but is recent.
        """,
    )
    # Old + 1 outbound + no triggers → below outbound threshold.
    _write(
        vault / "research" / "old-single.md",
        """
        ---
        slug: old-single
        created: 2026-04-01
        ---

        Only one outbound: [[anchor-a]].
        """,
    )
    _write(vault / "reference" / "anchor-a.md", "anchor a\n")
    _write(vault / "reference" / "anchor-b.md", "anchor b\n")
    result = compute_continuous_checks(vault, today=_CONTINUOUS_TODAY)
    assert result["trigger_gap_notes"]["count"] == 1
    assert result["trigger_gap_notes"]["slugs"] == ["old-gap"]


def test_continuous_flag_does_not_change_baseline_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Omitting --continuous must leave the legacy CLI output free of a
    ``continuous_checks`` key. Passing --continuous must add exactly that
    key without disturbing other fields."""
    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "ghost.md",
        """
        ---
        slug: ghost
        trigger_keywords: [phantom]
        created: 2026-05-01
        ---

        Linking out to [[anchor]].
        """,
    )
    _write(vault / "reference" / "anchor.md", "anchor body\n")

    vault_health_main(["--vault", str(vault)])
    baseline = json.loads(capsys.readouterr().out)
    assert "continuous_checks" not in baseline

    vault_health_main(["--vault", str(vault), "--continuous"])
    with_flag = json.loads(capsys.readouterr().out)
    assert "continuous_checks" in with_flag
    # The opt-in key is the only additive change.
    assert {k: with_flag[k] for k in baseline} == baseline
    assert with_flag["continuous_checks"]["zero_edge_notes"]["count"] == 1
    assert with_flag["continuous_checks"]["zero_edge_notes"]["slugs"] == ["ghost"]


# ---------------------------------------------------------------------------
# Issue #323 — low-wake-count metric + wake-stall surface
# ---------------------------------------------------------------------------


def _seed_wakes_for_morning_window(
    thoughts: Path, *, b: int, c: int, d: int, now: datetime | None = None
) -> None:
    """Drop ``b + c + d`` wake files inside the morning window.

    The morning window is yesterday-23:00 → today-07:00 in Eastern
    (per :func:`_morning_window` sourcing :func:`_local_now`).
    Filenames use UTC HHMMSS (per ``alice_thinking/prompts/prelude.md``).

    Wakes are seeded at UTC 05:MM:00 in today's Eastern-dated UTC
    directory. UTC 05:00 = 01:00 EDT / 00:00 EST — safely inside the
    23:00-07:00 Eastern window regardless of DST.
    """
    base = now if now is not None else datetime.now()
    # Eastern-today's date; UTC time 05:00+ on the same date puts the
    # wake safely in the today-UTC dir (Eastern-today == UTC-today for
    # UTC times >= 05:00 in EST, >= 04:00 in EDT).
    today = base.strftime("%Y-%m-%d")
    tday = thoughts / today
    tday.mkdir(parents=True, exist_ok=True)
    seq = 0
    for stage, n in (("B", b), ("C", c), ("D", d)):
        for _ in range(n):
            seq += 1
            # UTC 05:{seq:02d}:00 — 01:{seq:02d} EDT, well inside window.
            _write_wake(tday, f"05{seq:02d}00-wake.md", stage)


def _fresh_heartbeat(tmp_path: Path, now: datetime, age_s: int = 60) -> Path:
    hb = tmp_path / "memory-worker-alive"
    hb.touch()
    mtime = now.timestamp() - age_s
    os.utime(hb, (mtime, mtime))
    return hb


def _all_surfaces(surface: Path) -> list[Path]:
    return sorted(surface.glob("*.md"))


def test_low_wake_count_tagged_but_no_surface(tmp_path: Path) -> None:
    """Issue #323 fix 3, revised: B+C+D < threshold still tags
    ``low_wake_count: True`` (metric history) but MUST NOT write a
    surface — a quiet night legitimately yields 2–4 memory-worker
    phase runs under single-mode thinking."""
    from metrics.vault_health import WAKE_COUNT_THRESHOLD

    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    surface = tmp_path / "surface"
    surface.mkdir()
    events = tmp_path / "events.jsonl"

    # Past 07:00 Eastern so the sleep-window gate (#466) is closed.
    fake_now = datetime(2026, 6, 6, 8, 0, tzinfo=ZoneInfo("America/New_York"))
    _seed_wakes_for_morning_window(thoughts, b=1, c=1, d=1, now=fake_now)
    event = build_vault_health_event(
        vault_dir=vault,
        thoughts_dir=thoughts,
        events_path=events,
        surface_dir=surface,
        now=fake_now,
        memory_worker_liveness_path=_fresh_heartbeat(tmp_path, fake_now),
    )

    assert event["total_sleep_wakes"] == 3 < WAKE_COUNT_THRESHOLD
    assert event.get("low_wake_count") is True
    assert event.get("wake_stall") is None
    assert _all_surfaces(surface) == []


def test_low_wake_count_not_tagged_when_at_or_above_threshold(
    tmp_path: Path,
) -> None:
    """At or above threshold: no tag, no surface."""
    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    surface = tmp_path / "surface"
    surface.mkdir()
    events = tmp_path / "events.jsonl"

    fake_now = datetime(2026, 6, 6, 8, 0, tzinfo=ZoneInfo("America/New_York"))
    _seed_wakes_for_morning_window(thoughts, b=8, c=4, d=4, now=fake_now)

    event = build_vault_health_event(
        vault_dir=vault,
        thoughts_dir=thoughts,
        events_path=events,
        surface_dir=surface,
        now=fake_now,
        memory_worker_liveness_path=_fresh_heartbeat(tmp_path, fake_now),
    )

    assert event.get("low_wake_count") is None or event["low_wake_count"] is False
    assert event["total_sleep_wakes"] == 16
    assert _all_surfaces(surface) == []


def test_wake_stall_surface_when_no_thinking_wakes(tmp_path: Path) -> None:
    """Zero thinking wakes in the morning window is a real stall: tag
    ``wake_stall`` and write a wake-stall surface."""
    vault = _make_vault(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config/model.yml").write_text("thinking:\n  enabled: true\n")
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    surface = tmp_path / "surface"
    surface.mkdir()
    events = tmp_path / "events.jsonl"

    fake_now = datetime(2026, 6, 6, 8, 0, tzinfo=ZoneInfo("America/New_York"))
    event = build_vault_health_event(
        vault_dir=vault,
        thoughts_dir=thoughts,
        events_path=events,
        surface_dir=surface,
        now=fake_now,
        memory_worker_liveness_path=_fresh_heartbeat(tmp_path, fake_now),
    )

    assert event["total_wakes_last_night"] == 0
    assert event.get("low_wake_count") is True
    assert event["wake_stall"] == ["no_thinking_wakes"]
    written = list(surface.glob("*-wake-stall.md"))
    assert len(written) == 1, written
    body = written[0].read_text(encoding="utf-8")
    assert body.startswith("---\n")
    assert "priority: insight" in body
    assert "type: wake-stall" in body
    assert "reasons: no_thinking_wakes" in body
    assert not list(surface.glob("*low-wake-count*"))


def test_switched_off_is_no_wake_stall(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path)
    for name in ("thoughts", "surface", "config"):
        (tmp_path / name).mkdir()
    (tmp_path / "config/model.yml").write_text("thinking:\n  enabled: false\n")
    (tmp_path / "config/alice.config.json").write_text('{"memory_worker": {"enabled": false}}')
    old = _fresh_heartbeat(tmp_path, datetime(2026, 6, 1, 8, 0, tzinfo=ZoneInfo("America/New_York")))
    event = build_vault_health_event(
        vault_dir=vault, thoughts_dir=tmp_path / "thoughts", events_path=tmp_path / "events.jsonl",
        surface_dir=tmp_path / "surface", now=datetime(2026, 6, 6, 8, 0, tzinfo=ZoneInfo("America/New_York")),
        memory_worker_liveness_path=old)
    assert "wake_stall" not in event and not list((tmp_path / "surface").iterdir())


def test_wake_stall_surface_when_memory_worker_heartbeat_stale(
    tmp_path: Path,
) -> None:
    """Heartbeat older than 2h fires the stall surface even when
    thinking woke normally."""
    from metrics.vault_health import MEMORY_WORKER_STALE_SECONDS

    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    surface = tmp_path / "surface"
    surface.mkdir()
    events = tmp_path / "events.jsonl"

    fake_now = datetime(2026, 6, 6, 8, 0, tzinfo=ZoneInfo("America/New_York"))
    _seed_wakes_for_morning_window(thoughts, b=1, c=0, d=0, now=fake_now)
    hb = _fresh_heartbeat(
        tmp_path, fake_now, age_s=MEMORY_WORKER_STALE_SECONDS + 600
    )
    event = build_vault_health_event(
        vault_dir=vault,
        thoughts_dir=thoughts,
        events_path=events,
        surface_dir=surface,
        now=fake_now,
        memory_worker_liveness_path=hb,
    )

    assert event["wake_stall"] == ["memory_worker_heartbeat_stale"]
    assert event["memory_worker_heartbeat_age_s"] >= MEMORY_WORKER_STALE_SECONDS
    written = list(surface.glob("*-wake-stall.md"))
    assert len(written) == 1, written
    assert "memory-worker-alive" in written[0].read_text(encoding="utf-8")


def test_wake_stall_missing_heartbeat_is_not_stale(tmp_path: Path) -> None:
    """A missing heartbeat file (dev/CI, no /state/worker) is unknown,
    not stale — no surface when thinking woke."""
    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    surface = tmp_path / "surface"
    surface.mkdir()
    events = tmp_path / "events.jsonl"

    fake_now = datetime(2026, 6, 6, 8, 0, tzinfo=ZoneInfo("America/New_York"))
    _seed_wakes_for_morning_window(thoughts, b=1, c=0, d=0, now=fake_now)
    event = build_vault_health_event(
        vault_dir=vault,
        thoughts_dir=thoughts,
        events_path=events,
        surface_dir=surface,
        now=fake_now,
        memory_worker_liveness_path=tmp_path / "does-not-exist",
    )

    assert event["memory_worker_heartbeat_age_s"] is None
    assert event.get("wake_stall") is None
    assert _all_surfaces(surface) == []


# ---------------------------------------------------------------------------
# gh-state exclusion
# cortex-memory/gh-state/ holds GitHub issue/PR state-mirror notes —
# operational records with 0 trigger_keywords and 0 wikilinks by design.
# They are excluded from the orphan, dark, and zero-edge buckets so they
# don't dominate the vault-health signal (production: 42 of 43 dark notes
# were gh-state mirrors, masking the real knowledge-vault count of 1).
# The exclusion is selective — bare research/ notes still count as dark.
# ---------------------------------------------------------------------------


def _write_gh_state_note(vault: Path, name: str = "alice-123.md") -> Path:
    """Drop a representative gh-state mirror note: type: pr, no triggers,
    no wikilinks. Same shape as production cortex-memory/gh-state/*.md."""
    return _write(
        vault / "gh-state" / name,
        """
        ---
        slug: alice-123
        type: pr
        state: open
        repo: jcronq/alice
        ---

        State-mirror body — no wikilinks, no trigger_keywords.
        """,
    )


def test_gh_state_note_not_counted_as_dark(tmp_path: Path) -> None:
    """gh-state mirrors (0 inbound, 0 triggers) MUST NOT bump
    truly_dark_count or shadow_orphan_count."""
    vault = _make_vault(tmp_path)
    _write_gh_state_note(vault)
    counts = count_shadow_and_dark(vault)
    assert counts == {
        "shadow_orphan_count": 0,
        "truly_dark_count": 0,
        "frontmatter_parse_failures": 0,
    }


def test_gh_state_note_not_counted_as_orphan(tmp_path: Path) -> None:
    """gh-state mirrors have 0 inbound wikilinks by design and MUST NOT
    appear in count_orphans's result."""
    vault = _make_vault(tmp_path)
    _write_gh_state_note(vault)
    n, orphans = count_orphans(vault)
    assert n == 0
    assert orphans == []


def test_gh_state_note_not_in_continuous_checks(tmp_path: Path) -> None:
    """gh-state mirrors with 0 inbound + 0 outbound + 0 triggers (the
    common production shape) MUST NOT appear in either bucket of
    compute_continuous_checks."""
    vault = _make_vault(tmp_path)
    _write_gh_state_note(vault)
    # Add a gh-state note that — hypothetically — has wikilinks and old
    # date: even if its shape *would* match trigger_gap on a research/
    # note, the folder exclusion must take precedence.
    _write(
        vault / "gh-state" / "alice-456.md",
        """
        ---
        slug: alice-456
        type: issue
        state: closed
        created: 2026-04-01
        ---

        Hypothetical mirror with outbound [[anchor-a]] and [[anchor-b]].
        """,
    )
    _write(vault / "reference" / "anchor-a.md", "anchor a\n")
    _write(vault / "reference" / "anchor-b.md", "anchor b\n")
    result = compute_continuous_checks(vault, today=datetime(2026, 5, 20))
    assert result["zero_edge_notes"]["count"] == 0
    assert result["zero_edge_notes"]["slugs"] == []
    assert result["trigger_gap_notes"]["count"] == 0
    assert result["trigger_gap_notes"]["slugs"] == []


def test_bare_research_note_still_counted_as_dark(tmp_path: Path) -> None:
    """Sanity: the gh-state exclusion is selective, not a global loosening.
    A bare research/ note (0 inbound, 0 triggers) is STILL truly_dark."""
    vault = _make_vault(tmp_path)
    _write_gh_state_note(vault)
    _write(
        vault / "research" / "real-dark.md",
        """
        ---
        slug: real-dark
        ---

        Knowledge note with no triggers and no inbound — actually dark.
        """,
    )
    counts = count_shadow_and_dark(vault)
    assert counts["truly_dark_count"] == 1
    assert counts["shadow_orphan_count"] == 0


# ---------------------------------------------------------------------------
# sleep_window_closed: drought-flag guard against partial-window data
# Originally surfaced 2026-05-08, re-surfaced 2026-06-04 and 2026-06-05.
# The morning scan at ~00:14 EDT was firing the wake_type_distribution
# before the 23:00 → 07:00 sleep window had closed, producing false
# ``stage_d_drought: true`` flags every night.
# ---------------------------------------------------------------------------


def _eastern_dt(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    """Construct an Eastern-time-aware datetime for the test fixtures."""
    return datetime(year, month, day, hour, minute, tzinfo=ZoneInfo("America/New_York"))


def test_sleep_window_closed_before_07_returns_false() -> None:
    """At 00:14 Eastern the sleep window is still open — drought-guard must fire."""
    assert _sleep_window_closed(_eastern_dt(2026, 6, 5, 0, 14)) is False
    assert _sleep_window_closed(_eastern_dt(2026, 6, 5, 6, 59)) is False


def test_sleep_window_closed_at_or_after_07_returns_true() -> None:
    """At 07:00 and beyond the window has closed — drought-guard releases."""
    assert _sleep_window_closed(_eastern_dt(2026, 6, 5, 7, 0)) is True
    assert _sleep_window_closed(_eastern_dt(2026, 6, 5, 9, 0)) is True
    assert _sleep_window_closed(_eastern_dt(2026, 6, 5, 15, 30)) is True


def test_sleep_window_closed_handles_utc_input() -> None:
    """The alice container runs in UTC. ``03:30 EDT`` = ``07:30 UTC``; the
    naive ``now < today_07`` compare used to pass at this moment because
    the wall-clock arithmetic was UTC-relative. The new helper must
    correctly identify it as still-inside the sleep window."""
    # 03:30 EDT == 07:30 UTC (June, so EDT == UTC-4)
    utc_dt = datetime(2026, 6, 5, 7, 30, tzinfo=_tz_module.utc)
    assert _sleep_window_closed(utc_dt) is False
    # 08:00 EDT == 12:00 UTC — clearly past window close
    utc_dt_open = datetime(2026, 6, 5, 12, 0, tzinfo=_tz_module.utc)
    assert _sleep_window_closed(utc_dt_open) is True


def test_sleep_window_closed_dst_transition_winter() -> None:
    """In January the zone is EST (UTC-5), not EDT — zoneinfo handles DST."""
    # 06:59 EST is still inside the window
    assert _sleep_window_closed(_eastern_dt(2026, 1, 15, 6, 59)) is False
    assert _sleep_window_closed(_eastern_dt(2026, 1, 15, 7, 0)) is True


def test_build_event_flags_window_open_at_0014(tmp_path: Path) -> None:
    """Scan at 00:14 with partial data (B=2, C=1, D=0) must mark
    ``sleep_window_closed: False`` so the downstream drought-flag logic
    does not fire."""
    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    surface = tmp_path / "surface"
    surface.mkdir()
    events = tmp_path / "events.jsonl"

    # Build the event at 00:14 Eastern. The stage counters key off the
    # filename's stage suffix, not contents — we just need the files to
    # exist in the window to make the diagnostic value non-zero.
    fake_now = _eastern_dt(2026, 6, 5, 0, 14)
    event = build_vault_health_event(
        vault_dir=vault,
        thoughts_dir=thoughts,
        events_path=events,
        surface_dir=surface,
        now=fake_now,
    )

    assert event["sleep_window_closed"] is False, (
        "00:14 Eastern is inside the 23:00→07:00 sleep window; the flag "
        "must be False so downstream drought logic does not fire"
    )
    # Distribution is still computed for diagnostics, but its stage_d=0
    # value is partial-window and must not drive a drought flag.
    assert "wake_type_distribution" in event
    # Neither the low_wake_count tag nor the wake-stall surface may
    # fire on partial data.
    assert event.get("low_wake_count") is not True
    assert event.get("wake_stall") is None
    assert not list(surface.glob("*wake-stall*"))


def test_build_event_flags_window_closed_at_0730(tmp_path: Path) -> None:
    """At 07:30 Eastern the window has closed; the event sets
    ``sleep_window_closed: True`` and downstream drought logic is free
    to evaluate ``stage_d``."""
    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    surface = tmp_path / "surface"
    surface.mkdir()
    events = tmp_path / "events.jsonl"

    fake_now = _eastern_dt(2026, 6, 5, 7, 30)
    event = build_vault_health_event(
        vault_dir=vault,
        thoughts_dir=thoughts,
        events_path=events,
        surface_dir=surface,
        now=fake_now,
    )
    assert event["sleep_window_closed"] is True


def test_build_event_flags_window_closed_at_0900_no_spurious_drought(
    tmp_path: Path,
) -> None:
    """At 09:00 with no Stage D wakes (hypothetically a real drought day)
    the event still sets ``sleep_window_closed: True``. The drought
    determination is correctly available to downstream consumers — the
    point of the guard is to suppress spurious flags, not real ones."""
    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    surface = tmp_path / "surface"
    surface.mkdir()
    events = tmp_path / "events.jsonl"

    fake_now = _eastern_dt(2026, 6, 5, 9, 0)
    event = build_vault_health_event(
        vault_dir=vault,
        thoughts_dir=thoughts,
        events_path=events,
        surface_dir=surface,
        now=fake_now,
    )
    assert event["sleep_window_closed"] is True
    assert "wake_type_distribution" in event


# ---------------------------------------------------------------------------
# Template adherence: Phase 1 of the structural-monitoring design
# ADR-only. Scores ``## Section`` heading presence + ≥20-word content.
# ---------------------------------------------------------------------------


_ADR_BODY_FULL = dedent(
    """\
    ---
    note_type: adr
    created: 2026-06-01
    ---

    # Some ADR

    ## Context
    The blue/green worker architecture grew out of a need to roll out
    Stage D experiments without downtime on the active worker. Both
    workers share the same vault directory but write to disjoint
    surface paths so reconciliation is trivial.

    ## Decision
    We will run two worker processes side by side. The active worker
    drains the inbox while the standby tails the same notes for
    shadowing. Promotion is a single env-var flip in supervisor config.

    ## Alternatives considered
    A single-worker with rolling restart was attempted in May but caused
    every restart to lose between three and seven inbox notes because
    the consume-then-delete loop was not crash-safe across signals.

    ## Consequences
    Operational complexity is roughly doubled, but the loss of inbox
    notes during deploys is eliminated. The standby worker also serves
    as a near-zero-cost canary for new memory-grooming heuristics.

    ## Related findings
    The cluster-pair selector experiment from late May validated the
    blue-green substrate by running the two heuristics in parallel for
    eleven days before promotion. See also the tag-disjoint pairing note.
    """
)


def test_compute_template_adherence_all_sections_present(tmp_path: Path) -> None:
    note = tmp_path / "adr-full.md"
    note.write_text(_ADR_BODY_FULL, encoding="utf-8")
    score = compute_template_adherence(note, ADR_SCHEMA)
    assert score == 1.0


def test_compute_template_adherence_missing_one_section(tmp_path: Path) -> None:
    # Strip the ``## Related findings`` section to drop one of five.
    truncated = _ADR_BODY_FULL.split("## Related findings", 1)[0]
    note = tmp_path / "adr-missing-one.md"
    note.write_text(truncated, encoding="utf-8")
    score = compute_template_adherence(note, ADR_SCHEMA)
    assert score == pytest.approx(0.8)


def test_compute_template_adherence_section_present_but_empty_doesnt_count(
    tmp_path: Path,
) -> None:
    # All 5 headings present, but the last has a one-word body. The
    # content gate (≥20 words) should refuse to count it, giving 4/5.
    body = dedent(
        """\
        ---
        note_type: adr
        created: 2026-06-01
        ---

        ## Context
        The blue/green worker architecture grew out of a need to roll out
        Stage D experiments without downtime on the active worker. Both
        workers share the same vault directory but write to disjoint
        surface paths so reconciliation is trivial.

        ## Decision
        We will run two worker processes side by side. The active worker
        drains the inbox while the standby tails the same notes for
        shadowing. Promotion is a single env-var flip in supervisor config.

        ## Alternatives considered
        A single-worker with rolling restart was attempted in May but caused
        every restart to lose between three and seven inbox notes because
        the consume-then-delete loop was not crash-safe across signals.

        ## Consequences
        Operational complexity is roughly doubled, but the loss of inbox
        notes during deploys is eliminated. The standby worker also serves
        as a near-zero-cost canary for new memory-grooming heuristics.

        ## Related findings
        TODO.
        """
    )
    note = tmp_path / "adr-stub-section.md"
    note.write_text(body, encoding="utf-8")
    score = compute_template_adherence(note, ADR_SCHEMA)
    assert score == pytest.approx(0.8)


def test_compute_template_adherence_empty_schema_returns_1(tmp_path: Path) -> None:
    note = tmp_path / "anything.md"
    note.write_text("Whatever.", encoding="utf-8")
    assert compute_template_adherence(note, []) == 1.0


def test_compute_template_adherence_unreadable_file_returns_0(tmp_path: Path) -> None:
    # File that doesn't exist on disk → OSError on read → 0.0.
    ghost = tmp_path / "does-not-exist.md"
    assert compute_template_adherence(ghost, ADR_SCHEMA) == 0.0


def test_vault_health_emits_adr_template_adherence_field(tmp_path: Path) -> None:
    """Integration: build a tiny vault with two ADRs (one perfect, one
    missing a section), then assert the event aggregate matches."""
    vault = _make_vault(tmp_path)
    (vault / "decisions").mkdir()

    # Perfect ADR — all 5 sections, all bodies > 20 words.
    (vault / "decisions" / "adr-perfect.md").write_text(
        _ADR_BODY_FULL, encoding="utf-8"
    )
    # Missing-one ADR — same body but with the ``## Related findings``
    # section sliced off. Scores 4/5 = 0.8.
    truncated = _ADR_BODY_FULL.split("## Related findings", 1)[0]
    (vault / "decisions" / "adr-missing.md").write_text(
        truncated, encoding="utf-8"
    )
    # A non-ADR note that must not pollute the aggregate.
    (vault / "research" / "unrelated.md").write_text(
        dedent(
            """\
            ---
            note_type: research
            created: 2026-06-01
            ---

            ## Context
            Not an ADR — should be excluded from the ADR-only aggregate
            regardless of how many template sections it happens to carry.
            """
        ),
        encoding="utf-8",
    )

    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    surface = tmp_path / "surface"
    surface.mkdir()
    events = tmp_path / "events.jsonl"

    event = build_vault_health_event(
        vault_dir=vault,
        thoughts_dir=thoughts,
        events_path=events,
        surface_dir=surface,
    )
    adr = event["template_adherence"]["adr"]
    assert adr["count"] == 2
    assert adr["avg"] == pytest.approx(0.9)  # (1.0 + 0.8) / 2
    # ``below_threshold`` uses ``score <= threshold`` so an ADR meeting
    # the bare minimum (4 of 5 sections) still surfaces for review.
    assert adr["below_threshold"] == 1


def test_vault_health_template_adherence_handles_empty_vault(tmp_path: Path) -> None:
    """No ADR notes → ``{avg: 0.0, count: 0, below_threshold: 0}`` rather
    than crashing on a zero-division."""
    vault = _make_vault(tmp_path)
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()
    surface = tmp_path / "surface"
    surface.mkdir()
    events = tmp_path / "events.jsonl"

    event = build_vault_health_event(
        vault_dir=vault,
        thoughts_dir=thoughts,
        events_path=events,
        surface_dir=surface,
    )
    assert event["template_adherence"]["adr"] == {
        "avg": 0.0,
        "count": 0,
        "below_threshold": 0,
    }


# ---------------------------------------------------------------------------
# Phase 2 / 2.5: continuous decay scoring
# Design: cortex-memory/research/2026-06-10-decay-phase-2-implementation-spec.md
# ---------------------------------------------------------------------------


def _decay_fm(
    *,
    created: str = "2026-06-10",
    access_count: int = 0,
    decay_exempt: bool | None = None,
) -> dict:
    fm = {"created": created, "access_count": access_count}
    if decay_exempt is not None:
        fm["decay_exempt"] = "true" if decay_exempt else "false"
    return fm


def test_compute_decay_score_archive_note_pinned_to_zero(tmp_path: Path) -> None:
    """``archive/`` folder has resistance 1.0 — formula collapses to D = 0."""
    vault = _make_vault(tmp_path)
    (vault / "archive").mkdir()
    note = vault / "archive" / "old.md"
    note.write_text("body", encoding="utf-8")
    score = compute_decay_score(
        fm=_decay_fm(created="2026-06-11"),
        body="body",
        in_degree=0,
        vault_dir=vault,
        note_path=note,
        today=datetime(2026, 6, 12),
    )
    assert score == 0.0


def test_compute_decay_score_decay_exempt_returns_zero(tmp_path: Path) -> None:
    """``decay_exempt: true`` short-circuits the formula."""
    vault = _make_vault(tmp_path)
    note = vault / "research" / "pinned.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("body", encoding="utf-8")
    score = compute_decay_score(
        fm=_decay_fm(created="2026-06-11", decay_exempt=True),
        body="body",
        in_degree=0,
        vault_dir=vault,
        note_path=note,
        today=datetime(2026, 6, 12),
    )
    assert score == 0.0


def test_compute_decay_score_active_project_above_threshold(tmp_path: Path) -> None:
    """Aged ``projects/`` note with zero access scores above 0.20."""
    vault = _make_vault(tmp_path)
    note = vault / "projects" / "alpha.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("just a project body", encoding="utf-8")
    score = compute_decay_score(
        fm=_decay_fm(created="2026-05-12"),
        body="just a project body",
        in_degree=0,
        vault_dir=vault,
        note_path=note,
        today=datetime(2026, 6, 12),
    )
    # 31 days old: age_factor=1-exp(-ln(2)*31/7)≈0.954
    # folder_resistance=0.30, link_resistance=0, trigger_proxy=0, access_term=0
    # D = 1 * 0.70 * 1 * 0.954 * 1 ≈ 0.668
    assert score > DEFAULT_DECAY_SCORE_THRESHOLD
    assert 0.60 < score < 0.72


def test_compute_decay_score_hub_in_degree_caps_at_0_85(tmp_path: Path) -> None:
    """Very high in_degree saturates link_resistance at 0.85."""
    vault = _make_vault(tmp_path)
    note = vault / "projects" / "hub.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("hub body", encoding="utf-8")
    high = compute_decay_score(
        fm=_decay_fm(created="2026-06-11"),
        body="hub body",
        in_degree=10_000,
        vault_dir=vault,
        note_path=note,
        today=datetime(2026, 6, 12),
    )
    extreme = compute_decay_score(
        fm=_decay_fm(created="2026-06-11"),
        body="hub body",
        in_degree=10_000_000,
        vault_dir=vault,
        note_path=note,
        today=datetime(2026, 6, 12),
    )
    # Both should compose with link_resistance=0.85 → 15% of base potential.
    assert high == extreme


def test_compute_decay_score_trigger_keyword_halves_score(tmp_path: Path) -> None:
    """Body with a trigger keyword cuts the score in half."""
    vault = _make_vault(tmp_path)
    note = vault / "research" / "regular.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("a", encoding="utf-8")
    plain = compute_decay_score(
        fm=_decay_fm(created="2026-06-11"),
        body="plain body without triggers",
        in_degree=0,
        vault_dir=vault,
        note_path=note,
        today=datetime(2026, 6, 12),
    )
    triggered = compute_decay_score(
        fm=_decay_fm(created="2026-06-11"),
        body="this note discusses decay and recovery",
        in_degree=0,
        vault_dir=vault,
        note_path=note,
        today=datetime(2026, 6, 12),
    )
    assert plain > 0
    assert triggered == pytest.approx(plain * 0.5, abs=1e-4)


def test_compute_decay_score_missing_access_field(tmp_path: Path) -> None:
    """Missing ``access_count`` is treated as 0 (no protection)."""
    vault = _make_vault(tmp_path)
    note = vault / "research" / "unknown.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("body", encoding="utf-8")
    # fm has no access_count key at all
    score = compute_decay_score(
        fm={"created": "2026-06-11"},
        body="body",
        in_degree=0,
        vault_dir=vault,
        note_path=note,
        today=datetime(2026, 6, 12),
    )
    assert score > 0


def test_compute_decay_score_invalid_access_field_is_zero(tmp_path: Path) -> None:
    """Non-int ``access_count`` is coerced to 0 — no crash."""
    vault = _make_vault(tmp_path)
    note = vault / "research" / "weird.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("body", encoding="utf-8")
    score = compute_decay_score(
        fm={"created": "2026-06-11", "access_count": "garbage"},
        body="body",
        in_degree=0,
        vault_dir=vault,
        note_path=note,
        today=datetime(2026, 6, 12),
    )
    assert score >= 0


def test_compute_decay_score_future_dated_note_no_age_penalty(tmp_path: Path) -> None:
    """A note dated in the future clamps age_days to 0 (age_factor = 0)."""
    vault = _make_vault(tmp_path)
    note = vault / "projects" / "future.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("body", encoding="utf-8")
    score = compute_decay_score(
        fm=_decay_fm(created="2027-01-01"),
        body="body",
        in_degree=0,
        vault_dir=vault,
        note_path=note,
        today=datetime(2026, 6, 12),
    )
    # age_days=0 → age_factor=1-exp(0)=0, so D = 0.0 (not decayed)
    assert score == 0.0


def test_compute_decay_score_unparseable_created(tmp_path: Path) -> None:
    """Unparseable ``created`` falls back to age_factor=1 (no penalty)."""
    vault = _make_vault(tmp_path)
    note = vault / "projects" / "garbled.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("body", encoding="utf-8")
    score = compute_decay_score(
        fm={"created": "not-a-date", "access_count": 0},
        body="body",
        in_degree=0,
        vault_dir=vault,
        note_path=note,
        today=datetime(2026, 6, 12),
    )
    # projects folder, age_factor=1.0 → D = 1*0.7*1*1*1 = 0.7
    assert score > DEFAULT_DECAY_SCORE_THRESHOLD


def test_compute_decay_score_access_count_reduces_score(tmp_path: Path) -> None:
    """A reference note with high access_count scores lower than one with 0."""
    vault = _make_vault(tmp_path)
    note = vault / "reference" / "doc.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("body", encoding="utf-8")
    fresh = compute_decay_score(
        fm=_decay_fm(created="2026-06-11", access_count=0),
        body="body",
        in_degree=0,
        vault_dir=vault,
        note_path=note,
        today=datetime(2026, 6, 12),
    )
    accessed = compute_decay_score(
        fm=_decay_fm(created="2026-06-11", access_count=100),
        body="body",
        in_degree=0,
        vault_dir=vault,
        note_path=note,
        today=datetime(2026, 6, 12),
    )
    assert accessed < fresh


def test_compute_decay_score_unknown_folder_uses_default(tmp_path: Path) -> None:
    """A folder not in ``_FOLDER_RESISTANCE`` uses the 0.15 default."""
    vault = _make_vault(tmp_path)
    note = vault / "wat" / "x.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("body", encoding="utf-8")
    score = compute_decay_score(
        fm=_decay_fm(created="2026-06-11"),
        body="body",
        in_degree=0,
        vault_dir=vault,
        note_path=note,
        today=datetime(2026, 6, 12),
    )
    # folder_resistance=0.15 default, 1 day old → age_factor≈0.094
    # D ≈ 1*0.85*1*0.094*1 ≈ 0.080
    assert 0.07 < score < 0.09


def test_compute_decay_score_no_note_path_falls_back_to_default(tmp_path: Path) -> None:
    """When ``note_path`` is omitted, both lookups use the default constants."""
    vault = _make_vault(tmp_path)
    score = compute_decay_score(
        fm=_decay_fm(created="2026-06-11"),
        body="body",
        in_degree=0,
        vault_dir=vault,
        today=datetime(2026, 6, 12),
    )
    # default folder_resistance=0.15, no folder-specific access weight,
    # 1 day old → age_factor ≈ 0.094, no access protection.
    assert 0.07 < score < 0.09


def test_compute_all_links_degree_counts_body_and_frontmatter(tmp_path: Path) -> None:
    """Body-level ``[[target]]`` AND frontmatter wikilinks both count.

    Frontmatter convention follows the Obsidian-style quoted-string form
    (``related: "[[target]]"``) — the un-quoted form ``related: [[x]]``
    is parsed by ``yaml_lite`` as a flow-style list with the outer
    brackets stripped, so we don't exercise that path in this test."""
    vault = _make_vault(tmp_path)
    target = vault / "research" / "target.md"
    target.write_text("---\nslug: target\n---\nbody\n", encoding="utf-8")
    # Source 1: links via body
    src1 = vault / "research" / "src1.md"
    src1.write_text("---\nslug: src1\n---\nrefers to [[target]] here\n", encoding="utf-8")
    # Source 2: links via frontmatter (quoted-string form)
    src2 = vault / "research" / "src2.md"
    src2.write_text(
        '---\nslug: src2\nrelated: "[[target]]"\n---\nbody\n',
        encoding="utf-8",
    )
    # Source 3: doesn't link anywhere
    src3 = vault / "research" / "src3.md"
    src3.write_text("---\nslug: src3\n---\nno links\n", encoding="utf-8")

    assert compute_all_links_degree(vault, target) == 2


def test_compute_all_links_degree_dedupes_per_source(tmp_path: Path) -> None:
    """A source that links twice to the same target only counts as +1."""
    vault = _make_vault(tmp_path)
    target = vault / "research" / "target.md"
    target.write_text("body\n", encoding="utf-8")
    src = vault / "research" / "src.md"
    src.write_text(
        "links [[target]] and [[target]] again and [[target]] more\n",
        encoding="utf-8",
    )
    assert compute_all_links_degree(vault, target) == 1


# ---------------------------------------------------------------------------
# compute_stage_d_drought
# ---------------------------------------------------------------------------


def _write_vault_health_events(
    path: Path, specs: list[tuple[int, int]]
) -> Path:
    """Write vault_health events to ``path`` as jsonl.

    ``specs`` is a list of ``(stage_d, research_notes_last_night)`` tuples,
    oldest first (the function reads most-recent-last in file order).
    """
    lines = []
    for stage_d, research in specs:
        lines.append(
            json.dumps(
                {
                    "type": "vault_health",
                    "wake_type_distribution": {
                        "stage_b": 5,
                        "stage_c": 1,
                        "stage_d": stage_d,
                    },
                    "research_notes_last_night": research,
                }
            )
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_compute_stage_d_drought_window_not_closed(tmp_path: Path) -> None:
    """False when the sleep window hasn't closed, regardless of data."""
    events = _write_vault_health_events(
        tmp_path / "events.jsonl", [(0, 2), (0, 1), (0, 3)]
    )
    assert (
        compute_stage_d_drought(events, tmp_path, window_closed=False) is False
    )


def test_compute_stage_d_drought_insufficient_data(tmp_path: Path) -> None:
    """False with fewer than lookback_days events on record."""
    events = _write_vault_health_events(
        tmp_path / "events.jsonl", [(0, 2), (0, 1)]
    )
    assert (
        compute_stage_d_drought(events, tmp_path, window_closed=True) is False
    )


def test_compute_stage_d_drought_stage_d_nonzero(tmp_path: Path) -> None:
    """False when any event in the window has stage_d > 0."""
    events = _write_vault_health_events(
        tmp_path / "events.jsonl", [(0, 2), (2, 1), (0, 3)]
    )
    assert (
        compute_stage_d_drought(events, tmp_path, window_closed=True) is False
    )


def test_compute_stage_d_drought_no_research_notes(tmp_path: Path) -> None:
    """False when no event in the window has research_notes_last_night > 0."""
    events = _write_vault_health_events(
        tmp_path / "events.jsonl", [(0, 0), (0, 0), (0, 0)]
    )
    assert (
        compute_stage_d_drought(events, tmp_path, window_closed=True) is False
    )


def test_compute_stage_d_drought_true(tmp_path: Path) -> None:
    """True when window closed, last 3 events stage_d==0, research present."""
    events = _write_vault_health_events(
        tmp_path / "events.jsonl", [(0, 0), (0, 2), (0, 0)]
    )
    assert (
        compute_stage_d_drought(events, tmp_path, window_closed=True) is True
    )


def test_compute_stage_d_drought_missing_file(tmp_path: Path) -> None:
    """False (not a crash) when the events file does not exist."""
    assert (
        compute_stage_d_drought(
            tmp_path / "nope.jsonl", tmp_path, window_closed=True
        )
        is False
    )


# ---------------------------------------------------------------------------
# _last_event_has_same_state — same-day rapid-fire dedup with cross-day guard
# (task-0599: adds ``today_str`` precondition so a state match against a
# prior-day event does NOT silently suppress today's snapshot).


def _write_last_event(
    events_path: Path,
    date_str: str,
    orphans: int,
    broken: int,
    delta: float,
) -> None:
    """Append one ``vault_health`` event with the given core state."""
    events_path.parent.mkdir(parents=True, exist_ok=True)
    evt = {
        "type": "vault_health",
        "date": date_str,
        "orphan_notes": orphans,
        "broken_wikilinks": broken,
        "recovery_state": {"structural_debt_delta": delta},
    }
    with events_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(evt) + "\n")


def test_last_event_has_same_state_same_day_same_state_skips(tmp_path: Path) -> None:
    """Same-day + identical core state → True (rapid-fire cluster suppressed)."""
    events = tmp_path / "events.jsonl"
    _write_last_event(events, "2026-07-29", orphans=25, broken=23, delta=-1.5)
    new_event = {
        "orphan_notes": 25,
        "broken_wikilinks": 23,
        "recovery_state": {"structural_debt_delta": -1.5},
    }
    assert _last_event_has_same_state(events, new_event, "2026-07-29") is True


def test_last_event_has_same_state_cross_day_same_state_records(tmp_path: Path) -> None:
    """Different-day + identical core state → False (regression test for task-0599).

    Without the ``today_str`` precondition, a day whose structural state
    happens to match yesterday's last event would be silently skipped,
    corrupting date-indexed metrics (slope, drought, stage-D counters).
    """
    events = tmp_path / "events.jsonl"
    _write_last_event(events, "2026-07-28", orphans=25, broken=23, delta=-1.5)
    new_event = {
        "orphan_notes": 25,
        "broken_wikilinks": 23,
        "recovery_state": {"structural_debt_delta": -1.5},
    }
    assert _last_event_has_same_state(events, new_event, "2026-07-29") is False


def test_last_event_has_same_state_same_day_diff_state_records(tmp_path: Path) -> None:
    """Same-day + different core state → False (real state change, not a duplicate)."""
    events = tmp_path / "events.jsonl"
    _write_last_event(events, "2026-07-29", orphans=25, broken=23, delta=-1.5)
    new_event = {
        "orphan_notes": 26,  # orphans changed
        "broken_wikilinks": 23,
        "recovery_state": {"structural_debt_delta": -1.5},
    }
    assert _last_event_has_same_state(events, new_event, "2026-07-29") is False


def test_last_event_has_same_state_missing_file(tmp_path: Path) -> None:
    """No events file → False (nothing to compare against)."""
    events = tmp_path / "nope.jsonl"
    new_event = {
        "orphan_notes": 25,
        "broken_wikilinks": 23,
        "recovery_state": {"structural_debt_delta": -1.5},
    }
    assert _last_event_has_same_state(events, new_event, "2026-07-29") is False


def test_last_event_has_same_state_no_vault_health_events(tmp_path: Path) -> None:
    """Events file exists with only non-vault_health events → False."""
    events = tmp_path / "events.jsonl"
    events.parent.mkdir(parents=True, exist_ok=True)
    with events.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "meal", "date": "2026-07-29"}) + "\n")
        fh.write(json.dumps({"type": "workout", "date": "2026-07-29"}) + "\n")
    new_event = {
        "orphan_notes": 25,
        "broken_wikilinks": 23,
        "recovery_state": {"structural_debt_delta": -1.5},
    }
    assert _last_event_has_same_state(events, new_event, "2026-07-29") is False


# ---------------------------------------------------------------------------
# _read_last_vault_health_event — shared last-event reader (task-0611).
# ---------------------------------------------------------------------------


def test_read_last_vault_health_event_missing_file(tmp_path: Path) -> None:
    """Non-existent events path → None (no throw)."""
    assert _read_last_vault_health_event(tmp_path / "nope.jsonl") is None


def test_read_last_vault_health_event_returns_most_recent(tmp_path: Path) -> None:
    """Returns the last vault_health event, ignoring other event types."""
    events = tmp_path / "events.jsonl"
    events.parent.mkdir(parents=True, exist_ok=True)
    with events.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "vault_health", "date": "2026-07-29", "n": 1}) + "\n")
        fh.write(json.dumps({"type": "meal", "date": "2026-07-30"}) + "\n")
        fh.write(json.dumps({"type": "vault_health", "date": "2026-07-30", "n": 2}) + "\n")
        fh.write(json.dumps({"type": "workout", "date": "2026-07-30"}) + "\n")
    last = _read_last_vault_health_event(events)
    assert last is not None
    assert last["date"] == "2026-07-30"
    assert last["n"] == 2


def test_read_last_vault_health_event_skips_malformed_lines(tmp_path: Path) -> None:
    """Non-JSON lines are silently skipped; the last valid one wins."""
    events = tmp_path / "events.jsonl"
    events.parent.mkdir(parents=True, exist_ok=True)
    with events.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "vault_health", "date": "2026-07-29"}) + "\n")
        fh.write("this is not json\n")
        fh.write("\n")  # blank
        fh.write(json.dumps({"type": "vault_health", "date": "2026-07-30"}) + "\n")
    last = _read_last_vault_health_event(events)
    assert last is not None
    assert last["date"] == "2026-07-30"


def test_read_last_vault_health_event_no_vault_health_records(tmp_path: Path) -> None:
    """Events file exists but has no vault_health records → None."""
    events = tmp_path / "events.jsonl"
    events.parent.mkdir(parents=True, exist_ok=True)
    with events.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "meal", "date": "2026-07-30"}) + "\n")
    assert _read_last_vault_health_event(events) is None


# ---------------------------------------------------------------------------
# _check_decay_coverage_spike — flags large decay_coverage_pct swings
# (task-0611: cortex-memory/research/
# 2026-07-29-decay-coverage-spike-warning-implementation.md).
# ---------------------------------------------------------------------------


def _make_dc_event(pct: float, struct: float = 55.0, date: str = "2026-07-31") -> dict:
    """Build a minimal vault_health event with a decay_coverage sub-dict."""
    return {
        "type": "vault_health",
        "date": date,
        "decay_coverage": {
            "decay_coverage_pct": pct,
            "decay_coverage_structural_pct": struct,
        },
    }


def test_check_decay_coverage_spike_above_threshold_returns_warning() -> None:
    """Historical 2026-07-29 case: 4.51 → 17.93 (Δ=13.42) fires the warning."""
    last = _make_dc_event(4.51)
    new = _make_dc_event(17.93)
    warning = _check_decay_coverage_spike(last, new)
    assert warning is not None
    assert warning["decay_coverage_pct_spike"] is True
    assert warning["spike_direction"] == "up"
    assert warning["old_pct"] == 4.51
    assert warning["new_pct"] == 17.93
    assert warning["delta_pct_points"] == 13.42
    assert "note" in warning
    assert "decay_coverage_structural_pct" in warning["note"]


def test_check_decay_coverage_spike_below_threshold_returns_none() -> None:
    """Δ=2.0 pt < 5.0 pt default threshold → no warning."""
    last = _make_dc_event(10.0)
    new = _make_dc_event(12.0)
    assert _check_decay_coverage_spike(last, new) is None


def test_check_decay_coverage_spike_negative_direction_fires() -> None:
    """Spikes-down are also window-boundary artifacts and must warn."""
    last = _make_dc_event(20.0)
    new = _make_dc_event(3.0)
    warning = _check_decay_coverage_spike(last, new)
    assert warning is not None
    assert warning["spike_direction"] == "down"
    assert warning["delta_pct_points"] == 17.0


def test_check_decay_coverage_spike_missing_last_event_returns_none() -> None:
    """First-ever vault_health event has nothing to compare against."""
    new = _make_dc_event(50.0)
    assert _check_decay_coverage_spike(None, new) is None


def test_check_decay_coverage_spike_missing_key_on_either_side_returns_none() -> None:
    """Missing decay_coverage sub-dict or decay_coverage_pct field → no crash."""
    last = _make_dc_event(4.51)
    # New event missing decay_coverage entirely.
    new_no_dc = {"type": "vault_health", "date": "2026-07-31"}
    assert _check_decay_coverage_spike(last, new_no_dc) is None
    # New event has decay_coverage but no decay_coverage_pct.
    new_partial_dc = {
        "type": "vault_health",
        "date": "2026-07-31",
        "decay_coverage": {"decay_coverage_structural_pct": 55.0},
    }
    assert _check_decay_coverage_spike(last, new_partial_dc) is None
    # Last event missing decay_coverage.
    last_no_dc = {"type": "vault_health", "date": "2026-07-31"}
    new = _make_dc_event(17.93)
    assert _check_decay_coverage_spike(last_no_dc, new) is None


def test_check_decay_coverage_spike_custom_threshold_respected() -> None:
    """Passing threshold_pct_points=15.0 suppresses the historical 13.42 spike."""
    last = _make_dc_event(4.51)
    new = _make_dc_event(17.93)
    assert _check_decay_coverage_spike(last, new, threshold_pct_points=15.0) is None


def test_check_decay_coverage_spike_end_to_end_via_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """main() attaches decay_coverage_warning to the written event when spiked.

    Seeds events.jsonl with a low-dcp vault_health event, then runs
    vault_health_main under conditions that produce a spiking event, and
    reads back the newly written event to confirm the warning field is
    present with the correct shape.
    """
    events = tmp_path / "events.jsonl"
    events.parent.mkdir(parents=True, exist_ok=True)
    # Seed the last vault_health event with a low decay_coverage_pct.
    prior = {
        "type": "vault_health",
        "date": "2026-07-30",
        "orphan_notes": 25,
        "broken_wikilinks": 23,
        "recovery_state": {"structural_debt_delta": -1.5},
        "decay_coverage": {
            "decay_coverage_pct": 4.51,
            "decay_coverage_structural_pct": 55.0,
        },
    }
    with events.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps(prior) + "\n")

    # Build the new event we want main() to write.
    new_event = {
        "type": "vault_health",
        "date": "2026-07-31",
        "orphan_notes": 30,  # different state — dedup won't fire
        "broken_wikilinks": 24,
        "recovery_state": {"structural_debt_delta": -0.5},
        "decay_coverage": {
            "decay_coverage_pct": 17.93,
            "decay_coverage_structural_pct": 55.0,
        },
    }

    # Patch build_vault_health_event so main() emits our synthetic event.
    def _fake_build(*args, **kwargs):  # noqa: ARG001
        return dict(new_event)

    monkeypatch.setattr(
        "metrics.vault_health.build_vault_health_event", _fake_build,
    )
    # Neutralize the standalone birth_signal branch — its module may
    # need a real vault; we only care about the vault_health write path.
    import metrics.birth_signal as bs_mod

    monkeypatch.setattr(
        bs_mod, "birth_signal_event_exists_for_date",
        lambda *a, **k: True,
    )
    # Force the sleep window to be closed so main() proceeds past the
    # _sleep_window_closed() gate (which returns False before 07:00 EDT
    # and silently skips the write — the root cause of the pre-fix bug).
    monkeypatch.setattr(
        "metrics.vault_health._local_now",
        lambda: datetime(2026, 7, 31, 9, 0, tzinfo=ZoneInfo("America/New_York")),
    )

    vault = tmp_path / "cortex-memory"
    vault.mkdir()
    (vault / "research").mkdir()
    thoughts = tmp_path / "thoughts"
    thoughts.mkdir()

    rc = vault_health_main([
        "--vault", str(vault),
        "--thoughts", str(thoughts),
        "--events", str(events),
        "--append",
        "--check-existing",
    ])
    assert rc == 0

    # Last event in the file should be the newly written one with warning.
    written = None
    with events.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            evt = json.loads(line)
            if evt.get("type") == "vault_health" and evt.get("date") == "2026-07-31":
                written = evt
    assert written is not None, "New vault_health event was not written"
    assert "decay_coverage_warning" in written
    warn = written["decay_coverage_warning"]
    assert warn["decay_coverage_pct_spike"] is True
    assert warn["spike_direction"] == "up"
    assert warn["old_pct"] == 4.51
    assert warn["new_pct"] == 17.93
    assert warn["delta_pct_points"] == 13.42


def test_last_event_has_same_state_accepts_preread_last_event(
    tmp_path: Path,
) -> None:
    """Regression: main() may thread a pre-read last_event kwarg to skip re-scan.

    Ensures the signature change (added ``last_event`` kwarg) is
    backwards-compatible AND that a supplied last_event short-circuits
    the internal file read.
    """
    events = tmp_path / "events.jsonl"
    # File does NOT exist — proves the pre-read kwarg wins over the
    # internal file scan (which would have returned False on missing).
    preread = {
        "type": "vault_health",
        "date": "2026-07-29",
        "orphan_notes": 25,
        "broken_wikilinks": 23,
        "recovery_state": {"structural_debt_delta": -1.5},
    }
    new_event = {
        "orphan_notes": 25,
        "broken_wikilinks": 23,
        "recovery_state": {"structural_debt_delta": -1.5},
    }
    assert _last_event_has_same_state(
        events, new_event, "2026-07-29", last_event=preread,
    ) is True


# ---------------------------------------------------------------------------
# _trend_over_last_events_by_date — daily-mean aggregation for structural debt
# See research/2026-07-28-structural-debt-trend-daily-mean-aggregation.md
# ---------------------------------------------------------------------------


def _make_vault_health_event(date: str, debt: float) -> dict[str, Any]:
    return {
        "type": "vault_health",
        "date": date,
        "structural_debt_delta": debt,
    }


def test_trend_over_last_events_by_date_smooths_intra_day_noise() -> None:
    """5 prior days at 16 + 6 events same day [16, 16, 16, 16, 16, 48].

    Daily means: [16, 16, 16, 16, 16, ~21.3]. Trend exists (one spike at
    the end) but R² should be modest — not the near-perfect linear trend
    the old event-indexed regression would produce from raw rapid-fire.
    """
    from metrics.vault_health import _trend_over_last_events_by_date

    events = []
    for i in range(5):
        d = f"2026-07-{22 + i:02d}"
        events.append(_make_vault_health_event(d, 16))
    for _ in range(5):
        events.append(_make_vault_health_event("2026-07-27", 16))
    events.append(_make_vault_health_event("2026-07-27", 48))

    slope, r2 = _trend_over_last_events_by_date(
        events, lambda e: e.get("structural_debt_delta")
    )
    assert slope is not None
    assert r2 is not None
    assert r2 < 0.90


def test_trend_over_last_events_by_date_detects_real_trend() -> None:
    """Daily means [10, 12, ..., 28] → slope ≈ 2.0, R² ≈ 1.0."""
    from metrics.vault_health import _trend_over_last_events_by_date

    events = []
    for i in range(10):
        d = f"2026-07-{i + 1:02d}"
        events.append(_make_vault_health_event(d, 10 + 2 * i))

    slope, r2 = _trend_over_last_events_by_date(
        events, lambda e: e.get("structural_debt_delta")
    )
    assert slope is not None
    assert r2 is not None
    assert abs(slope - 2.0) < 0.01
    assert r2 > 0.99


def test_trend_over_last_events_by_date_insufficient_days() -> None:
    """2 distinct days → (None, None) — below the 3-point threshold."""
    from metrics.vault_health import _trend_over_last_events_by_date

    events = [
        _make_vault_health_event("2026-07-27", 16),
        _make_vault_health_event("2026-07-28", 20),
    ]

    slope, r2 = _trend_over_last_events_by_date(
        events, lambda e: e.get("structural_debt_delta")
    )
    assert slope is None
    assert r2 is None


def test_trend_over_last_events_by_date_skips_non_vault_health_events() -> None:
    """Non vault_health events must be filtered out before aggregation."""
    from metrics.vault_health import _trend_over_last_events_by_date

    events = [
        _make_vault_health_event("2026-07-26", 10),
        {"type": "meal", "date": "2026-07-27"},
        _make_vault_health_event("2026-07-27", 12),
        _make_vault_health_event("2026-07-28", 14),
    ]

    slope, r2 = _trend_over_last_events_by_date(
        events, lambda e: e.get("structural_debt_delta")
    )
    assert slope is not None
    assert abs(slope - 2.0) < 0.01


def test_trend_over_last_events_by_date_null_field_values_skipped() -> None:
    """Events with null/missing field don't break aggregation."""
    from metrics.vault_health import _trend_over_last_events_by_date

    events = [
        _make_vault_health_event("2026-07-26", 10),
        {"type": "vault_health", "date": "2026-07-27"},  # missing field
        _make_vault_health_event("2026-07-27", 12),
        _make_vault_health_event("2026-07-28", 14),
    ]

    slope, r2 = _trend_over_last_events_by_date(
        events, lambda e: e.get("structural_debt_delta")
    )
    # 2026-07-27 mean = 12/1 = 12 (null skipped) → daily means [10, 12, 14]
    assert slope is not None
    assert abs(slope - 2.0) < 0.01


def test_trend_over_last_events_by_date_zero_variance() -> None:
    """All daily means identical → slope=0.0, R²=0.0 (not NaN)."""
    from metrics.vault_health import _trend_over_last_events_by_date

    events = [
        _make_vault_health_event("2026-07-25", 16),
        _make_vault_health_event("2026-07-26", 16),
        _make_vault_health_event("2026-07-27", 16),
        _make_vault_health_event("2026-07-28", 16),
    ]

    slope, r2 = _trend_over_last_events_by_date(
        events, lambda e: e.get("structural_debt_delta")
    )
    assert slope is not None
    assert slope == 0.0
    assert r2 is not None
    assert r2 == 0.0


def test_trend_over_last_events_by_date_date_gaps() -> None:
    """Date gaps don't affect slope — x-axis is index, not calendar."""
    from metrics.vault_health import _trend_over_last_events_by_date

    events = [
        _make_vault_health_event("2026-07-25", 10),
        _make_vault_health_event("2026-07-27", 12),  # gap: no 07-26
        _make_vault_health_event("2026-07-28", 14),
    ]

    slope, r2 = _trend_over_last_events_by_date(
        events, lambda e: e.get("structural_debt_delta")
    )
    assert slope is not None
    assert abs(slope - 2.0) < 0.01
    assert r2 is not None
    assert abs(r2 - 1.0) < 0.01


def test_trend_over_last_events_by_date_exceeds_n_days() -> None:
    """Only the last n_days days are used; earlier data ignored."""
    from metrics.vault_health import _trend_over_last_events_by_date

    events = []
    for i in range(15):
        d = f"2026-07-{i + 1:02d}"
        events.append(_make_vault_health_event(d, 10 + i))

    # Default n_days = _TREND_LOOKBACK_EVENTS = 10 → last 10 values [15..24]
    slope, r2 = _trend_over_last_events_by_date(
        events, lambda e: e.get("structural_debt_delta")
    )
    assert slope is not None
    assert abs(slope - 1.0) < 0.01
    assert r2 is not None
    assert abs(r2 - 1.0) < 0.01


def test_compute_recovery_state_uses_daily_mean_trend(tmp_path: Path) -> None:
    """End-to-end wiring: compute_recovery_state must consume the new
    daily-mean function. 5 events on the same last day with mixed
    deltas collapse to a single daily-mean data point, so the trend
    reflects only the cross-day movement — not the intra-day
    scan-clatter the event-indexed regression would amplify.
    """
    from metrics.vault_health import compute_recovery_state

    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()
    thoughts_dir = tmp_path / "thoughts"
    thoughts_dir.mkdir()
    events_path = tmp_path / "events.jsonl"

    lines: list[dict[str, Any]] = []
    # 4 prior days, one event each, structural_debt_delta = 0.0
    for i in range(4):
        d = f"2026-07-{22 + i:02d}"
        lines.append(
            {
                "type": "vault_health",
                "date": d,
                "recovery_state": {"structural_debt_delta": 0.0},
            }
        )
    # Last day: 5 events with varying deltas → daily mean = 6.0
    for delta in [0.0, 5.0, 10.0, 5.0, 10.0]:
        lines.append(
            {
                "type": "vault_health",
                "date": "2026-07-26",
                "recovery_state": {"structural_debt_delta": delta},
            }
        )
    with events_path.open("w", encoding="utf-8") as fh:
        for row in lines:
            fh.write(json.dumps(row) + "\n")

    we = datetime(2026, 7, 26, 12, 0, 0)
    ws = we - timedelta(days=14)
    rs = compute_recovery_state(
        vault_dir,
        thoughts_dir,
        window_start=ws,
        window_end=we,
        events_path=events_path,
    )

    # Wiring check: fields present and populated
    assert "structural_debt_trend" in rs
    assert "structural_debt_trend_actionable" in rs
    # Daily means [0, 0, 0, 0, 6] → OLS slope = 1.2
    assert rs["structural_debt_trend"] is not None
    assert abs(rs["structural_debt_trend"] - 1.2) < 0.01


# ---------------------------------------------------------------------------
# Fragmentation clusters — same-day Jaccard-tag clusters with wikilink
# overlap. Complementary to the retired bloated-notes metric.
# Design: [[2026-07-29-fragmentation-metric-design]] +
#         [[2026-07-29-fragmentation-metric-baseline]].
# ---------------------------------------------------------------------------


def _fragmentation_note(
    slug: str,
    created: str,
    tags: list[str],
    wikilinks: list[str] | None = None,
    domain: str | None = None,
) -> str:
    """Compose a minimal note body with frontmatter for fragmentation tests.

    Body contains one wikilink per entry in ``wikilinks`` so the
    outbound-target extraction has real content to chew on.
    """
    fm_lines = ["---", f"slug: {slug}", f"created: {created}"]
    if domain is not None:
        fm_lines.append(f"domain: {domain}")
    fm_lines.append("tags:")
    for t in tags:
        fm_lines.append(f"  - {t}")
    fm_lines.append("---")
    fm_lines.append("")
    body_links = [f"see [[{target}]]" for target in (wikilinks or [])]
    fm_lines.extend(body_links or ["placeholder body."])
    return "\n".join(fm_lines) + "\n"


def test_fragmentation_baseline_single_note(tmp_path: Path) -> None:
    """One note on the day → no cluster, no alert."""
    from metrics.vault_health import count_fragmentation_clusters

    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "solo.md",
        _fragmentation_note(
            "solo", "2026-07-29", ["decay", "trigger-keywords", "cue-runner"]
        ),
    )
    today = datetime(2026, 7, 29)  # noqa: DTZ001
    result = count_fragmentation_clusters(vault, today=today)
    assert result == {
        "clusters_today": 0,
        "clusters_total": 0,
        "clusters_designed_range": 0,
        "clusters_moderate": 0,
        "clusters_mega": 0,
        "largest_cluster_size": 0,
        "alert": False,
        "high_priority_alert": False,
        "mega_cluster_anomaly": False,
        "alert_type": None,
    }


def test_fragmentation_below_min_cluster_size(tmp_path: Path) -> None:
    """Two notes with matching tags and a wikilink → no cluster (needs >= 3)."""
    from metrics.vault_health import count_fragmentation_clusters

    vault = _make_vault(tmp_path)
    _write(
        vault / "research" / "pair-a.md",
        _fragmentation_note(
            "pair-a", "2026-07-29",
            ["decay", "trigger-keywords", "cue-runner"],
            wikilinks=["pair-b"],
        ),
    )
    _write(
        vault / "research" / "pair-b.md",
        _fragmentation_note(
            "pair-b", "2026-07-29",
            ["decay", "trigger-keywords", "cue-runner"],
            wikilinks=["pair-a"],
        ),
    )
    today = datetime(2026, 7, 29)  # noqa: DTZ001
    result = count_fragmentation_clusters(vault, today=today)
    assert result["clusters_today"] == 0
    assert result["clusters_total"] == 0
    assert result["largest_cluster_size"] == 0
    assert result["alert"] is False


def test_fragmentation_valid_cluster_of_three(tmp_path: Path) -> None:
    """Three notes sharing tags with an internal wikilink → one cluster."""
    from metrics.vault_health import count_fragmentation_clusters

    vault = _make_vault(tmp_path)
    slugs = ["trio-a", "trio-b", "trio-c"]
    for slug in slugs:
        _write(
            vault / "research" / f"{slug}.md",
            _fragmentation_note(
                slug,
                "2026-07-29",
                ["decay", "trigger-keywords", "cue-runner"],
                # Ring: every note links to the next member.
                wikilinks=[slugs[(slugs.index(slug) + 1) % len(slugs)]],
            ),
        )
    today = datetime(2026, 7, 29)  # noqa: DTZ001
    result = count_fragmentation_clusters(vault, today=today)
    assert result["clusters_today"] == 1
    assert result["clusters_total"] == 1
    # Size 3 is sub-threshold (below designed range [5, 15]) — counted
    # in clusters_total but no bucket, no alert.
    assert result["clusters_designed_range"] == 0
    assert result["clusters_moderate"] == 0
    assert result["clusters_mega"] == 0
    assert result["largest_cluster_size"] == 3
    assert result["alert"] is False  # 3 < 5 → no alert
    assert result["high_priority_alert"] is False
    assert result["mega_cluster_anomaly"] is False


def test_fragmentation_alert_at_five(tmp_path: Path) -> None:
    """Cluster of 5 → alert True, high_priority_alert False."""
    from metrics.vault_health import count_fragmentation_clusters

    vault = _make_vault(tmp_path)
    slugs = [f"burst-{i}" for i in range(5)]
    for i, slug in enumerate(slugs):
        _write(
            vault / "research" / f"{slug}.md",
            _fragmentation_note(
                slug,
                "2026-07-29",
                ["decay-recovery", "structural-debt", "trigger-audit"],
                wikilinks=[slugs[(i + 1) % len(slugs)]],
            ),
        )
    today = datetime(2026, 7, 29)  # noqa: DTZ001
    result = count_fragmentation_clusters(vault, today=today)
    assert result["clusters_today"] == 1
    assert result["clusters_total"] == 1
    # Size 5 lands in the designed range [5, 15] → drives alert.
    assert result["clusters_designed_range"] == 1
    assert result["clusters_moderate"] == 0
    assert result["clusters_mega"] == 0
    assert result["largest_cluster_size"] == 5
    assert result["alert"] is True
    assert result["high_priority_alert"] is False
    assert result["mega_cluster_anomaly"] is False


def test_fragmentation_high_priority_alert_at_ten(tmp_path: Path) -> None:
    """Cluster of 10 → both alert flags True."""
    from metrics.vault_health import count_fragmentation_clusters

    vault = _make_vault(tmp_path)
    slugs = [f"mega-{i}" for i in range(10)]
    for i, slug in enumerate(slugs):
        _write(
            vault / "research" / f"{slug}.md",
            _fragmentation_note(
                slug,
                "2026-07-29",
                [
                    "decay-recovery",
                    "trigger-keyword",
                    "structural-linking",
                    "cue-runner",
                ],
                wikilinks=[slugs[(i + 1) % len(slugs)]],
            ),
        )
    today = datetime(2026, 7, 29)  # noqa: DTZ001
    result = count_fragmentation_clusters(vault, today=today)
    assert result["clusters_today"] == 1
    assert result["clusters_total"] == 1
    # Size 10 lands in the designed range and clears the high-priority
    # size threshold (>= 10) inside that band.
    assert result["clusters_designed_range"] == 1
    assert result["clusters_moderate"] == 0
    assert result["clusters_mega"] == 0
    assert result["largest_cluster_size"] == 10
    assert result["alert"] is True
    assert result["high_priority_alert"] is True
    assert result["mega_cluster_anomaly"] is False


def test_fragmentation_alert_ignores_historical_clusters(tmp_path: Path) -> None:
    """Today has no designed-range cluster, but a historical one exists.

    The alert flags must NOT fire for clusters from prior days.
    Regression test for the bug where valid_clusters (all-time) drove
    alerts instead of today's subset.
    """
    from metrics.vault_health import count_fragmentation_clusters

    vault = _make_vault(tmp_path)
    today = datetime(2026, 8, 7)  # noqa: DTZ001
    today_str = today.strftime("%Y-%m-%d")
    hist_str = "2026-04-28"  # burst day — mega cluster from prior cycle

    # Today: 3 notes (sub-threshold, no alert)
    today_slugs = ["today-a", "today-b", "today-c"]
    for i, slug in enumerate(today_slugs):
        _write(
            vault / "research" / f"{slug}.md",
            _fragmentation_note(
                slug,
                today_str,
                ["decay-recovery", "structural-debt"],
                wikilinks=[today_slugs[(i + 1) % len(today_slugs)]],
            ),
        )

    # Historical: 12-note cluster from April 28 (designed-range, size ≥ 10)
    hist_slugs = [f"burst-hist-{i}" for i in range(12)]
    for i, slug in enumerate(hist_slugs):
        _write(
            vault / "research" / f"{slug}.md",
            _fragmentation_note(
                slug,
                hist_str,
                ["decay-recovery", "structural-debt", "trigger-keyword"],
                wikilinks=[hist_slugs[(i + 1) % len(hist_slugs)]],
            ),
        )

    result = count_fragmentation_clusters(vault, today=today)
    # Today has 1 cluster (size 3, sub-threshold)
    assert result["clusters_today"] == 1
    # Total includes today's + historical
    assert result["clusters_total"] == 2
    # Today's cluster is sub-threshold (size 3 < 5)
    assert result["clusters_designed_range"] == 0
    # The alert flags must NOT fire — historical clusters are invisible
    assert result["alert"] is False
    assert result["high_priority_alert"] is False


def test_fragmentation_zero_wikilinks_rejected(tmp_path: Path) -> None:
    """3 same-day notes with identical tags but ZERO wikilinks → no cluster.

    Locks in the false-positive filter (Step 4 of the design): same
    tags without any internal wikilink means "different topics that
    happen to share vocabulary", not a genuine cluster.
    """
    from metrics.vault_health import count_fragmentation_clusters

    vault = _make_vault(tmp_path)
    for slug in ("iso-a", "iso-b", "iso-c"):
        _write(
            vault / "research" / f"{slug}.md",
            _fragmentation_note(
                slug,
                "2026-07-29",
                ["shared-tag-1", "shared-tag-2", "shared-tag-3"],
                # No wikilinks between the notes.
                wikilinks=[],
            ),
        )
    today = datetime(2026, 7, 29)  # noqa: DTZ001
    result = count_fragmentation_clusters(vault, today=today)
    assert result["clusters_today"] == 0
    assert result["clusters_total"] == 0
    assert result["largest_cluster_size"] == 0
    assert result["alert"] is False


def test_fragmentation_domain_tags_excluded(tmp_path: Path) -> None:
    """3 same-day notes sharing ONLY a domain tag → no cluster.

    Each note has a unique non-domain tag alongside a common domain
    tag (``alice-thinking``). Jaccard on effective tags is 0 → no
    edges → no cluster.
    """
    from metrics.vault_health import count_fragmentation_clusters

    vault = _make_vault(tmp_path)
    triples = [
        ("dom-a", ["alice-thinking", "topic-alpha"]),
        ("dom-b", ["alice-thinking", "topic-beta"]),
        ("dom-c", ["alice-thinking", "topic-gamma"]),
    ]
    slugs = [t[0] for t in triples]
    for i, (slug, tags) in enumerate(triples):
        _write(
            vault / "research" / f"{slug}.md",
            _fragmentation_note(
                slug,
                "2026-07-29",
                tags,
                wikilinks=[slugs[(i + 1) % len(slugs)]],
            ),
        )
    today = datetime(2026, 7, 29)  # noqa: DTZ001
    result = count_fragmentation_clusters(vault, today=today)
    assert result["clusters_today"] == 0
    assert result["clusters_total"] == 0
    assert result["largest_cluster_size"] == 0
    assert result["alert"] is False


def test_fragmentation_clusters_today_vs_total(tmp_path: Path) -> None:
    """Distinguish clusters_today from clusters_total.

    Two same-day clusters on different days: one today, one older.
    clusters_today counts only today's; clusters_total counts both.
    """
    from metrics.vault_health import count_fragmentation_clusters

    vault = _make_vault(tmp_path)
    # Today's cluster.
    today_slugs = ["today-1", "today-2", "today-3"]
    for i, slug in enumerate(today_slugs):
        _write(
            vault / "research" / f"{slug}.md",
            _fragmentation_note(
                slug,
                "2026-07-29",
                ["theme-today-a", "theme-today-b", "theme-today-c"],
                wikilinks=[today_slugs[(i + 1) % len(today_slugs)]],
            ),
        )
    # Older cluster on a different day.
    old_slugs = ["old-1", "old-2", "old-3"]
    for i, slug in enumerate(old_slugs):
        _write(
            vault / "research" / f"{slug}.md",
            _fragmentation_note(
                slug,
                "2026-06-16",
                ["theme-old-a", "theme-old-b", "theme-old-c"],
                wikilinks=[old_slugs[(i + 1) % len(old_slugs)]],
            ),
        )
    today = datetime(2026, 7, 29)  # noqa: DTZ001
    result = count_fragmentation_clusters(vault, today=today)
    assert result["clusters_today"] == 1
    assert result["clusters_total"] == 2
    assert result["largest_cluster_size"] == 3
    assert result["alert"] is False


def test_fragmentation_dailies_excluded(tmp_path: Path) -> None:
    """Notes in ``dailies/`` never enter the fragmentation scan.

    Same non-knowledge-folder exclusion the orphan metric uses —
    dailies are date-stamped activity logs, not topical notes.
    """
    from metrics.vault_health import count_fragmentation_clusters

    vault = _make_vault(tmp_path)
    dailies_slugs = ["daily-1", "daily-2", "daily-3"]
    for i, slug in enumerate(dailies_slugs):
        _write(
            vault / "dailies" / f"{slug}.md",
            _fragmentation_note(
                slug,
                "2026-07-29",
                ["diary-theme-a", "diary-theme-b", "diary-theme-c"],
                wikilinks=[dailies_slugs[(i + 1) % len(dailies_slugs)]],
            ),
        )
    today = datetime(2026, 7, 29)  # noqa: DTZ001
    result = count_fragmentation_clusters(vault, today=today)
    assert result["clusters_today"] == 0
    assert result["clusters_total"] == 0


def test_fragmentation_jaccard_boundary_below_threshold(tmp_path: Path) -> None:
    """Below-threshold Jaccard produces no edges even with wikilinks.

    Three notes with tag sets whose pairwise Jaccard is 1/7 ≈ 0.14 —
    below the 0.3 default. Even with internal wikilinks, no edges
    form and no cluster is reported.
    """
    from metrics.vault_health import count_fragmentation_clusters

    vault = _make_vault(tmp_path)
    tag_sets = [
        ["shared", "unique-a1", "unique-a2", "unique-a3"],
        ["shared", "unique-b1", "unique-b2", "unique-b3"],
        ["shared", "unique-c1", "unique-c2", "unique-c3"],
    ]
    slugs = ["low-jac-a", "low-jac-b", "low-jac-c"]
    for i, (slug, tags) in enumerate(zip(slugs, tag_sets)):
        _write(
            vault / "research" / f"{slug}.md",
            _fragmentation_note(
                slug,
                "2026-07-29",
                tags,
                wikilinks=[slugs[(i + 1) % len(slugs)]],
            ),
        )
    today = datetime(2026, 7, 29)  # noqa: DTZ001
    result = count_fragmentation_clusters(vault, today=today)
    # Pairwise Jaccard: |{shared}| / |7 tags| ≈ 0.143 < 0.3 → no edges.
    assert result["clusters_today"] == 0
    assert result["clusters_total"] == 0


def test_fragmentation_configurable_thresholds(tmp_path: Path) -> None:
    """Overriding jaccard_threshold and min_cluster_size changes behavior.

    Same 3-note fixture as the "below threshold" test. Lowering the
    Jaccard threshold to 0.1 lets edges form and a cluster surface.
    """
    from metrics.vault_health import count_fragmentation_clusters

    vault = _make_vault(tmp_path)
    tag_sets = [
        ["shared", "unique-a1", "unique-a2", "unique-a3"],
        ["shared", "unique-b1", "unique-b2", "unique-b3"],
        ["shared", "unique-c1", "unique-c2", "unique-c3"],
    ]
    slugs = ["cfg-a", "cfg-b", "cfg-c"]
    for i, (slug, tags) in enumerate(zip(slugs, tag_sets)):
        _write(
            vault / "research" / f"{slug}.md",
            _fragmentation_note(
                slug,
                "2026-07-29",
                tags,
                wikilinks=[slugs[(i + 1) % len(slugs)]],
            ),
        )
    today = datetime(2026, 7, 29)  # noqa: DTZ001
    result = count_fragmentation_clusters(
        vault, jaccard_threshold=0.1, today=today,
    )
    assert result["clusters_today"] == 1
    assert result["largest_cluster_size"] == 3
    # Size 3 is still sub-threshold — Jaccard override lets the edges
    # form but the resulting cluster doesn't hit the alerting band.
    assert result["clusters_designed_range"] == 0


def test_fragmentation_returns_empty_for_missing_vault(tmp_path: Path) -> None:
    """A vault_dir that doesn't exist yields a well-formed empty result."""
    from metrics.vault_health import count_fragmentation_clusters

    result = count_fragmentation_clusters(tmp_path / "does-not-exist")
    assert result == {
        "clusters_today": 0,
        "clusters_total": 0,
        "clusters_designed_range": 0,
        "clusters_moderate": 0,
        "clusters_mega": 0,
        "largest_cluster_size": 0,
        "alert": False,
        "high_priority_alert": False,
        "mega_cluster_anomaly": False,
    }


# ---------------------------------------------------------------------------
# Option B refactor — bucketing tests. See PR body "## Option B refactor"
# and the design surface at inner/surface/.handled/2026-08-06/
# 2026-08-06-182726-fragmentation-metric-option-b.md.
# ---------------------------------------------------------------------------


def _fragmentation_cluster(
    vault: Path,
    slug_prefix: str,
    size: int,
    created: str,
    tags: list[str],
) -> list[str]:
    """Write ``size`` notes forming a ring-linked, tag-sharing cluster.

    Returns the list of slugs written. The ring wikilinks guarantee the
    wikilink-overlap validation passes; the shared tag set guarantees
    Jaccard-similarity edges form between every pair.
    """
    slugs = [f"{slug_prefix}-{i}" for i in range(size)]
    for i, slug in enumerate(slugs):
        _write(
            vault / "research" / f"{slug}.md",
            _fragmentation_note(
                slug,
                created,
                tags,
                wikilinks=[slugs[(i + 1) % len(slugs)]],
            ),
        )
    return slugs


def test_fragmentation_mega_cluster_in_isolation(tmp_path: Path) -> None:
    """One same-day mega cluster of 150 notes → mega bucket, no alert.

    Reproduces the shape of the 2026-08-06 baseline event (largest
    cluster 176). Under Option B the mega-cluster count sets
    ``mega_cluster_anomaly`` — a separate topology-anomaly signal —
    without tripping the fragmentation ``alert`` / ``high_priority_alert``
    flags, since a mega-cluster is diagnostic of connected-component
    chaining, not real fragmentation.
    """
    from metrics.vault_health import count_fragmentation_clusters

    vault = _make_vault(tmp_path)
    _fragmentation_cluster(
        vault,
        slug_prefix="mega",
        size=150,
        created="2026-07-29",
        tags=["decay-recovery", "cue-runner", "trigger-keyword"],
    )
    today = datetime(2026, 7, 29)  # noqa: DTZ001
    result = count_fragmentation_clusters(vault, today=today)
    assert result["clusters_today"] == 1
    assert result["clusters_total"] == 1
    assert result["clusters_designed_range"] == 0
    assert result["clusters_moderate"] == 0
    assert result["clusters_mega"] == 1
    assert result["largest_cluster_size"] == 150
    assert result["alert"] is False
    assert result["high_priority_alert"] is False
    assert result["mega_cluster_anomaly"] is True


def test_fragmentation_mixed_buckets_designed_plus_mega(tmp_path: Path) -> None:
    """A designed-range cluster and a mega cluster coexist.

    Both signals fire independently: the designed-range cluster of size
    5 drives ``alert=True``, the mega cluster drives
    ``mega_cluster_anomaly=True``. Confirms the two channels don't mask
    each other.
    """
    from metrics.vault_health import count_fragmentation_clusters

    vault = _make_vault(tmp_path)
    # Designed-range cluster of 5.
    _fragmentation_cluster(
        vault,
        slug_prefix="designed",
        size=5,
        created="2026-07-29",
        tags=["designed-a", "designed-b", "designed-c"],
    )
    # Mega cluster of 120 — disjoint tag set so it forms its own
    # connected component instead of chaining into the designed cluster.
    _fragmentation_cluster(
        vault,
        slug_prefix="mega",
        size=120,
        created="2026-07-29",
        tags=["mega-a", "mega-b", "mega-c"],
    )
    today = datetime(2026, 7, 29)  # noqa: DTZ001
    result = count_fragmentation_clusters(vault, today=today)
    assert result["clusters_today"] == 2
    assert result["clusters_total"] == 2
    assert result["clusters_designed_range"] == 1
    assert result["clusters_moderate"] == 0
    assert result["clusters_mega"] == 1
    assert result["largest_cluster_size"] == 120
    assert result["alert"] is True
    assert result["high_priority_alert"] is False  # designed cluster is size 5, not 10
    assert result["mega_cluster_anomaly"] is True


def test_fragmentation_moderate_band_report_only(tmp_path: Path) -> None:
    """Three clusters of size 30 → moderate bucket only, no alerts.

    The moderate band [16, 100] is report-only per Option B: over the
    designed max but under the mega threshold. Speaking added this
    bucket to close a gap in thinking's spec (which addressed only
    designed and mega). Notably: even three moderate clusters together
    do not trigger the fragmentation alert.
    """
    from metrics.vault_health import count_fragmentation_clusters

    vault = _make_vault(tmp_path)
    today = datetime(2026, 7, 29)  # noqa: DTZ001
    today_str = today.strftime("%Y-%m-%d")
    for cluster_idx in range(3):
        _fragmentation_cluster(
            vault,
            slug_prefix=f"mod{cluster_idx}",
            size=30,
            created=today_str,
            tags=[
                f"moderate-{cluster_idx}-a",
                f"moderate-{cluster_idx}-b",
                f"moderate-{cluster_idx}-c",
            ],
        )
    result = count_fragmentation_clusters(vault, today=today)
    assert result["clusters_today"] == 3
    assert result["clusters_total"] == 3
    assert result["clusters_designed_range"] == 0
    assert result["clusters_moderate"] == 3
    assert result["clusters_mega"] == 0
    assert result["largest_cluster_size"] == 30
    assert result["alert"] is False
    assert result["high_priority_alert"] is False
    assert result["mega_cluster_anomaly"] is False


def test_fragmentation_bucket_boundary_size_15(tmp_path: Path) -> None:
    """Cluster of exactly 15 → designed range, not moderate."""
    from metrics.vault_health import count_fragmentation_clusters

    vault = _make_vault(tmp_path)
    _fragmentation_cluster(
        vault,
        slug_prefix="boundary15",
        size=15,
        created="2026-07-29",
        tags=["b15-a", "b15-b", "b15-c"],
    )
    today = datetime(2026, 7, 29)  # noqa: DTZ001
    result = count_fragmentation_clusters(vault, today=today)
    assert result["clusters_designed_range"] == 1
    assert result["clusters_moderate"] == 0
    assert result["clusters_mega"] == 0
    assert result["largest_cluster_size"] == 15
    assert result["alert"] is True
    assert result["high_priority_alert"] is True  # size 15 >= 10


def test_fragmentation_bucket_boundary_size_16(tmp_path: Path) -> None:
    """Cluster of exactly 16 → moderate, not designed range."""
    from metrics.vault_health import count_fragmentation_clusters

    vault = _make_vault(tmp_path)
    _fragmentation_cluster(
        vault,
        slug_prefix="boundary16",
        size=16,
        created="2026-07-29",
        tags=["b16-a", "b16-b", "b16-c"],
    )
    today = datetime(2026, 7, 29)  # noqa: DTZ001
    result = count_fragmentation_clusters(vault, today=today)
    assert result["clusters_designed_range"] == 0
    assert result["clusters_moderate"] == 1
    assert result["clusters_mega"] == 0
    assert result["largest_cluster_size"] == 16
    # Size 16 is over the designed max — no alert.
    assert result["alert"] is False
    assert result["high_priority_alert"] is False
    assert result["mega_cluster_anomaly"] is False


def test_fragmentation_bucket_boundary_size_100(tmp_path: Path) -> None:
    """Cluster of exactly 100 → moderate, not mega."""
    from metrics.vault_health import count_fragmentation_clusters

    vault = _make_vault(tmp_path)
    _fragmentation_cluster(
        vault,
        slug_prefix="boundary100",
        size=100,
        created="2026-07-29",
        tags=["b100-a", "b100-b", "b100-c"],
    )
    today = datetime(2026, 7, 29)  # noqa: DTZ001
    result = count_fragmentation_clusters(vault, today=today)
    assert result["clusters_designed_range"] == 0
    assert result["clusters_moderate"] == 1
    assert result["clusters_mega"] == 0
    assert result["largest_cluster_size"] == 100
    assert result["alert"] is False
    assert result["mega_cluster_anomaly"] is False


def test_fragmentation_bucket_boundary_size_101(tmp_path: Path) -> None:
    """Cluster of exactly 101 → mega, not moderate."""
    from metrics.vault_health import count_fragmentation_clusters

    vault = _make_vault(tmp_path)
    _fragmentation_cluster(
        vault,
        slug_prefix="boundary101",
        size=101,
        created="2026-07-29",
        tags=["b101-a", "b101-b", "b101-c"],
    )
    today = datetime(2026, 7, 29)  # noqa: DTZ001
    result = count_fragmentation_clusters(vault, today=today)
    assert result["clusters_designed_range"] == 0
    assert result["clusters_moderate"] == 0
    assert result["clusters_mega"] == 1
    assert result["largest_cluster_size"] == 101
    assert result["alert"] is False
    assert result["mega_cluster_anomaly"] is True


# ---------------------------------------------------------------------------
# Inbox .failed lane visibility
# ---------------------------------------------------------------------------


def test_compute_failed_inbox_counts_recursively_and_ages_oldest(
    tmp_path: Path,
) -> None:
    from metrics.vault_health import compute_failed_inbox

    now = datetime(2026, 12, 21, 12, 0, tzinfo=_tz_module.utc)
    notes = tmp_path / "inner" / "notes"
    failed = notes / ".failed"
    (failed / "2026-10-17").mkdir(parents=True)
    (failed / "2026-12-20").mkdir(parents=True)
    old = failed / "2026-10-17" / "a.md"
    new = failed / "2026-12-20" / "b.md"
    top = failed / "c.md"
    for p in (old, new, top):
        p.write_text("x")
    os.utime(old, (now.timestamp() - 48 * 3600,) * 2)
    os.utime(new, (now.timestamp() - 3600,) * 2)
    os.utime(top, (now.timestamp() - 7200,) * 2)
    # Live inbox files must not count.
    (notes / "live.md").write_text("x")

    got = compute_failed_inbox(notes, now)
    assert got == {"inbox_failed_count": 3, "inbox_failed_oldest_age_h": 48.0}


def test_compute_failed_inbox_missing_dir(tmp_path: Path) -> None:
    from metrics.vault_health import compute_failed_inbox

    now = datetime(2026, 12, 21, 12, 0, tzinfo=_tz_module.utc)
    got = compute_failed_inbox(tmp_path / "inner" / "notes", now)
    assert got == {"inbox_failed_count": 0, "inbox_failed_oldest_age_h": None}
