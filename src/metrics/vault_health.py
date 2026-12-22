"""Stable vault-health metrics — pure functions, no side effects.

Replaces three LLM-generated bash blocks in
``alice_thinking.prompts.active`` (and the wider thinking prompt set)
that drifted between wakes and produced order-of-magnitude wrong
numbers:

- ``orphan_notes`` — same-directory wikilink scan missed cross-directory
  references and ignored aliases. Reported ~942 orphans of 1002 notes
  when the real number was ~11 (all dailies).
- ``broken_wikilinks`` — regex over-matched code spans / fences / HTML
  comments, so the count exploded unpredictably (5422 vs 2 between two
  consecutive wakes).
- ``wake_type_distribution`` — ``find -newermt`` window only scanned
  yesterday's thoughts dir and missed wakes that wrote into today's
  dir after midnight.

The fourth bug (phase1-check delta mode) is fixed in
``inner/state/phase1-check-script.py`` directly; this module only
contributes a regression test that locks in the legacy-mode marker.

Algorithms here are intentionally exposed as pure functions: they
take filesystem paths in, return values out, and never write. The
``__main__`` entrypoint glues them together into the JSON shape the
``vault_health`` event consumes.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import sqlite3
import sys
import time
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from indexer.build_index import _meta_built_at_and_count
from indexer.yaml_lite import extract_wikilinks, split_frontmatter
from metrics.pagerank_metric import compute_weighted_sum, tier_counts

# Single source of truth for the fitness-domain exemption: stage_d already
# skips these notes during decay synthesis (see ``_is_fitness_domain`` and
# ``FITNESS_TAGS`` in stage_d). vault_health imports the same predicate so
# the two views of the decay pool cannot drift apart.
from alice_thinking.memory_worker.correction_cascade import detect_corrections
from alice_thinking.memory_worker.stage_d import _is_fitness_domain

logger = logging.getLogger(__name__)

# Low-wake-count metric (issue #323 fix 3). Total of Stage B + C + D
# wakes in the morning window, recorded as ``total_sleep_wakes`` and
# tagged ``low_wake_count: true`` when under the threshold so the metric
# history continues. It NO LONGER triggers a surface: the "healthy 8h
# sleep = 15–19 wakes" premise came from the retired day/night thinking
# architecture. Thinking is now single-mode (5-min cadence, 24/7) and
# B/C/D are memory-worker phases whose run count scales with inbox
# volume, so a quiet night legitimately yields 2–4 (false alarms fired
# 2026-10-24 and 2026-10-26 while both services were healthy).
WAKE_COUNT_THRESHOLD = 8

# Wake-stall detector (replaces the low-wake-count surface). Fires an
# insight surface only on real liveness failures, once the morning
# window has closed:
#   * the memory-worker heartbeat file is older than
#     ``MEMORY_WORKER_STALE_SECONDS``, or
#   * thinking produced zero wakes in the morning window
#     (``total_wakes_last_night == 0``).
# A missing heartbeat file is treated as "unknown" (not stale) so dev /
# CI environments without /state/worker don't fire spuriously.
# Path mirrors ``alice_thinking.memory_worker.wake.MEMORY_WORKER_LIVENESS_PATH``
# (not imported: that module pulls in every stage module).
MEMORY_WORKER_LIVENESS_PATH = Path("/state/worker/memory-worker-alive")
MEMORY_WORKER_STALE_SECONDS = 2 * 3600

# ---------------------------------------------------------------------------
# Constants

# Files that aren't real notes — exclude from totals, orphan checks, and
# resolution maps. ``unresolved.md`` is the indexer's bookkeeping page;
# ``index.md`` / ``README.md`` are vault scaffolding.
EXCLUDED_NAMES = frozenset({"index.md", "README.md", "unresolved.md"})

# Top-level folders whose contents are NOT knowledge notes and therefore
# should be skipped by orphan / dark / decay / coverage scans:
#   - ``dailies`` / ``archive`` — date-stamped activity logs; not link targets.
#   - ``gh-state`` — GitHub issue/PR state-mirror notes with 0 wikilinks by design.
#   - ``experiments`` — one-shot experiment-runner artifacts, 0/0 by design.
#   - ``thinking-replies`` — Speaking→Thinking reply confirmations using bare-
#     text "Re: <slug>" refs, not [[wikilinks]]; conversation logs, not knowledge.
# Kept as a module-level constant because the same set was previously
# duplicated inline at 4 scan sites and drifted whenever a new non-knowledge
# folder was added.
NON_KNOWLEDGE_FOLDERS: frozenset[str] = frozenset({
    "dailies",
    "archive",
    "gh-state",
    "experiments",
    "thinking-replies",
})

# Phase 1 of the structural monitoring design: ADR template-adherence
# scoring. Each canonical ADR is expected to carry these five top-level
# ``##`` sections with at least 20 words of content each. ``compute_
# template_adherence`` scores adherence as the fraction of sections that
# meet both gates. ADR-only by intent — pilots a two-axis health model
# (structure × content) before generalizing to other note_types.
ADR_SCHEMA = ["Context", "Decision", "Alternatives considered", "Consequences", "Related findings"]

# Minimum words a section body needs to count as "present" for template
# adherence. Below this we treat the heading as a stub — structurally
# present but empty. Twenty is the same floor stage_d uses for its
# investigation-completeness check.
_TEMPLATE_ADHERENCE_MIN_WORDS = 20

# Adherence at or below this counts as a flagged ADR in the aggregate
# ``below_threshold`` metric. 0.8 == "4 of 5 sections minimum"; matches
# the design note's recommended floor. The comparison is ``<=`` so an
# ADR that meets the bare minimum still surfaces for review — only
# strictly-above-floor adherence is treated as healthy.
_ADR_ADHERENCE_THRESHOLD = 0.8

# HTML comments can hide wikilink-shaped tokens (``<!-- [[foo]] -->``)
# that shouldn't count as broken links. ``yaml_lite._strip_code``
# already strips fenced blocks and inline code spans; HTML comments are
# the third hiding place we have to handle here.
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)


# Domain / meta tags excluded from the fragmentation clustering step.
# Same pattern as ``FITNESS_TAGS`` in stage_d — a single source of truth
# for "tags that identify a subsystem or note class rather than a topic".
# Two notes sharing only ``alice-thinking`` or ``vault-health`` aren't
# topically related; excluding these prevents structural noise from
# driving Jaccard edges. See design note
# ``[[2026-07-29-fragmentation-metric-design]]`` for the full rationale.
FRAGMENTATION_DOMAIN_TAGS: frozenset[str] = frozenset({
    # Alice subsystem tags
    "alice-architecture", "alice-core", "alice-sleep", "alice-system-design",
    "alice-thinking", "alice-viewer", "alice-infrastructure",
    "alice-metrics", "alice-system",
    # Vault structural tags
    "vault-health", "metrics", "fragmentation",
    # Generic meta / note-type tags
    "research", "reference", "projects",
})


# ---------------------------------------------------------------------------
# Helpers


def _strip_html_comments(body: str) -> str:
    """Remove ``<!-- ... -->`` blocks (multi-line) from a markdown body.

    ``yaml_lite.extract_wikilinks`` already strips fenced code blocks
    and inline code spans, but HTML comments are the third place a
    ``[[foo]]`` token can hide. The metrics here are stricter than the
    indexer (we want zero false positives in the broken-link count),
    so we strip comments before calling ``extract_wikilinks``.
    """
    return _HTML_COMMENT_RE.sub("", body)


def _extract_frontmatter_text(text: str) -> str:
    """Return raw frontmatter text between --- fences, or empty string.

    Used as a fallback when structured YAML parsing is unreliable
    (malformed indentation, non-standard values).
    """
    _FENCE = "---"
    lines = text.splitlines()
    if not lines or lines[0].strip() != _FENCE:
        return ""
    for i in range(1, len(lines)):
        if lines[i].strip() == _FENCE:
            return "\n".join(lines[1:i])
    return ""


def _iter_notes(vault_dir: Path) -> list[Path]:
    """Every ``*.md`` under ``vault_dir`` excluding scaffolding files
    and dotfile directories. Ordered for deterministic output."""
    if not vault_dir.exists():
        return []
    out: list[Path] = []
    for md in vault_dir.rglob("*.md"):
        if any(part.startswith(".") for part in md.relative_to(vault_dir).parts):
            continue
        if md.name in EXCLUDED_NAMES:
            continue
        out.append(md)
    out.sort()
    return out


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def _normalize_target(raw: str) -> str:
    """Strip section anchors and folder qualifiers; lowercase for alias matching."""
    target = raw.strip()
    if "#" in target:
        target = target.split("#", 1)[0].strip()
    # Folder-qualified targets (``research/foo``) — keep the basename
    # since vaults usually address by basename.
    if "/" in target:
        target = target.rsplit("/", 1)[-1]
    return target


def _aliases_from_fm(fm: dict[str, Any]) -> list[str]:
    """Frontmatter ``aliases:`` is either a string or a YAML-ish list."""
    raw = fm.get("aliases") or []
    if isinstance(raw, str):
        return [raw] if raw else []
    if isinstance(raw, list):
        return [str(a) for a in raw if a]
    return []


def _slug_from_fm(fm: dict[str, Any], filename_stem: str) -> str:
    slug = fm.get("slug")
    if isinstance(slug, str) and slug.strip():
        return slug.strip()
    return filename_stem


# ---------------------------------------------------------------------------
# count_total_notes


def count_total_notes(vault_dir: Path) -> int:
    """Recursively count ``*.md`` under ``vault_dir`` excluding
    ``index.md`` / ``README.md`` / ``unresolved.md``."""
    return len(_iter_notes(vault_dir))


# ---------------------------------------------------------------------------
# Resolution maps + wikilink extraction


def _iter_resolution_targets(vault_dir: Path) -> list[Path]:
    """Same walk as ``_iter_notes`` but INCLUDES the scaffolding files
    (``index.md``, ``README.md``, ``unresolved.md``). Those files exist
    on disk and are routinely linked to from dailies and other notes
    (e.g. ``[[index]]``, ``[[unresolved]]``); they should resolve as
    wikilink targets even though they don't count toward ``total_notes``
    or appear in the orphan candidate set.
    """
    if not vault_dir.exists():
        return []
    out: list[Path] = []
    for md in vault_dir.rglob("*.md"):
        if any(part.startswith(".") for part in md.relative_to(vault_dir).parts):
            continue
        out.append(md)
    out.sort()
    return out


def _build_resolution_index(
    vault_dir: Path,
) -> tuple[dict[str, Path], dict[str, list[str]], dict[str, str]]:
    """Return ``(by_slug, slugs_to_aliases, alias_lower_to_slug)``.

    ``by_slug`` maps slug → file path. Slugs come from frontmatter
    ``slug:`` if present, otherwise the filename stem. We also register
    the bare filename stem as a slug if it differs (so ``[[bar]]``
    resolves whether the target file is named ``bar.md`` or has
    ``slug: bar``).

    ``alias_lower_to_slug`` maps lowercased alias → slug for
    case-insensitive alias resolution.

    The walk uses :func:`_iter_resolution_targets` so scaffolding files
    (``index.md`` / ``README.md`` / ``unresolved.md``) are registered as
    resolvable targets too — they're not counted toward ``total_notes``
    or considered as orphan candidates, but ``[[index]]`` is a valid
    link that should resolve cleanly.
    """
    by_slug: dict[str, Path] = {}
    slugs_to_aliases: dict[str, list[str]] = {}
    alias_lower_to_slug: dict[str, str] = {}

    for md in _iter_resolution_targets(vault_dir):
        text = _read_text(md)
        fm, _body = split_frontmatter(text)
        slug = _slug_from_fm(fm, md.stem)
        # Register the explicit slug.
        by_slug.setdefault(slug, md)
        # Always register the bare filename stem too — a wikilink may
        # address either form.
        by_slug.setdefault(md.stem, md)
        aliases = _aliases_from_fm(fm)
        slugs_to_aliases[slug] = aliases
        for alias in aliases:
            alias_lower_to_slug.setdefault(alias.lower(), slug)
    # Canvas files are valid wikilink targets too. They live alongside
    # markdown notes (e.g. cortex-memory/canvases/*.canvas) and dailies
    # routinely link to them as [[name.canvas]]. They have no frontmatter
    # and aren't a source for outbound wikilink scanning, so they only
    # need to land in by_slug — under both the bare stem and the
    # extension-qualified form to match either link style.
    if vault_dir.exists():
        for canvas in vault_dir.rglob("*.canvas"):
            if any(part.startswith(".") for part in canvas.relative_to(vault_dir).parts):
                continue
            by_slug.setdefault(canvas.stem, canvas)
            by_slug.setdefault(f"{canvas.stem}.canvas", canvas)
    return by_slug, slugs_to_aliases, alias_lower_to_slug


def _resolve_rel(
    target: str,
    vault_dir: Path,
    by_slug: dict[str, Path],
    alias_lower_to_slug: dict[str, str],
) -> str | None:
    """Resolve a wikilink target to its vault-relative path.

    Checks slug match first, then alias lookup. Returns the path
    relative to ``vault_dir``, or ``None`` if no match.

    Top-level analogue of the local ``_resolve`` inside
    ``count_inbound_links``, parameterized for reuse by the structural
    reachability extension in :func:`compute_decay_coverage`.
    """
    lower = target.lower()
    resolved = by_slug.get(lower)
    if resolved is None:
        resolved_slug = alias_lower_to_slug.get(lower)
        if resolved_slug:
            resolved = by_slug.get(resolved_slug)
    if resolved is None:
        return None
    return str(resolved.relative_to(vault_dir))


def _extract_targets(body: str, *, rescue_inline: bool = True) -> list[str]:
    """Extract ``[[target]]`` / ``[[target|alias]]`` wikilink targets,
    excluding code spans / fences / HTML comments. Returns normalized
    targets (anchors stripped, basename only).

    ``rescue_inline`` is forwarded to ``extract_wikilinks``. The default
    preserves orphan / inbound-link semantics (a slug-shaped wikilink in
    a backtick span still counts as a reference); the broken-link metric
    overrides it to ``False`` because documentation snippets must not
    contribute to the broken-link count.
    """
    body_no_comments = _strip_html_comments(body)
    raw = extract_wikilinks(body_no_comments, rescue_inline=rescue_inline)
    return [_normalize_target(t) for t in raw if _normalize_target(t)]


def _resolve(
    target: str,
    by_slug: dict[str, Path],
    alias_lower_to_slug: dict[str, str],
) -> bool:
    """Does ``target`` resolve to any note in the vault?"""
    if target in by_slug:
        return True
    if target.lower() in alias_lower_to_slug:
        return True
    return False


# ---------------------------------------------------------------------------
# count_broken_wikilinks


def count_broken_wikilinks(
    vault_dir: Path,
) -> tuple[int, list[tuple[str, str]]]:
    """Count wikilinks that don't resolve to any note in the vault.

    Returns ``(count, [(source_relpath, target_slug), ...])``.
    Code spans, fenced code blocks, and HTML comment blocks are
    excluded. Resolution checks slug, filename stem, and aliases (case
    insensitive).

    See :doc:`/reference/structural-link-counting-canonical-source` for
    the canonical definition of structural links and why frontmatter
    wikilinks are counted separately from body wikilinks in downstream
    metrics.
    """
    by_slug, _slugs_to_aliases, alias_lower_to_slug = _build_resolution_index(vault_dir)
    broken: list[tuple[str, str]] = []
    for md in _iter_notes(vault_dir):
        text = _read_text(md)
        _fm, body = split_frontmatter(text)
        # Strict mode: a slug-shaped wikilink that appears only inside a
        # backtick code span is documentation, not a real reference, so we
        # don't rescue it. Otherwise notes that document the wikilink
        # syntax (``[[example-target]]``) would inflate the broken-link
        # count with synthetic targets.
        targets = _extract_targets(body, rescue_inline=False)
        rel = str(md.relative_to(vault_dir))
        for target in targets:
            if not _resolve(target, by_slug, alias_lower_to_slug):
                broken.append((rel, target))
    return len(broken), broken


# ---------------------------------------------------------------------------
# count_orphans


def count_orphans(vault_dir: Path) -> tuple[int, list[str]]:
    """Count notes that aren't referenced by any other note's wikilinks.

    Returns ``(count, [relpath, ...])``. Dailies, ``index.md``,
    ``README.md``, and ``unresolved.md`` are excluded from the orphan
    candidate set. A note is orphan iff none of (slug, aliases,
    filename-stem) appears among the union of referenced targets
    across the whole vault.

    See :doc:`/reference/structural-link-counting-canonical-source` for
    the canonical definition of structural links and the distinction
    between Definition 1 (indexer ``is_structural=1``) and the
    frontmatter+body scanning used here.
    """
    by_slug, slugs_to_aliases, _alias_lower_to_slug = _build_resolution_index(vault_dir)
    # Build the referenced set: every wikilink target seen anywhere,
    # normalized and lowercased so alias-vs-slug matching works.
    # Use _iter_resolution_targets so scaffold files (index.md, README.md,
    # unresolved.md) are scanned for incoming links — they are legitimate
    # reference sources even though they are excluded from the orphan
    # candidate set itself.
    referenced_lower: set[str] = set()
    for md in _iter_resolution_targets(vault_dir):
        text = _read_text(md)
        _fm, body = split_frontmatter(text)
        for target in _extract_targets(body):
            referenced_lower.add(target.lower())
        # Also scan frontmatter for wikilinks (e.g. in `related:` lists).
        # Body-only scanning missed notes that are only referenced from
        # frontmatter, inflating orphan counts. Extract from string values
        # in the frontmatter dict (handles lists like `related: [[foo]]`).
        for val in _fm.values():
            if isinstance(val, str):
                for target in _extract_targets(val):
                    referenced_lower.add(target.lower())
            elif isinstance(val, list):
                for item in val:
                    if isinstance(item, str):
                        for target in _extract_targets(item):
                            referenced_lower.add(target.lower())
        # Fallback: raw frontmatter text catches malformed YAML that
        # structured parsing misses (e.g. broken indentation in `related:`
        # lists that causes the parser to drop items).
        _fm_raw = _extract_frontmatter_text(text)
        if _fm_raw:
            for target in _extract_targets(_fm_raw):
                referenced_lower.add(target.lower())

    orphans: list[str] = []
    for md in _iter_notes(vault_dir):
        rel_parts = md.relative_to(vault_dir).parts
        # Skip non-knowledge folders — see NON_KNOWLEDGE_FOLDERS at module
        # top for the folder-by-folder rationale.
        if rel_parts and rel_parts[0] in NON_KNOWLEDGE_FOLDERS:
            continue
        text = _read_text(md)
        fm, _body = split_frontmatter(text)
        slug = _slug_from_fm(fm, md.stem)
        aliases = _aliases_from_fm(fm)
        # The set of names that, if referenced anywhere, would
        # disqualify this note from being an orphan.
        identities = {slug.lower(), md.stem.lower()}
        for alias in aliases:
            identities.add(alias.lower())
        # Stable check: also register all known aliases for the slug
        # (covers the rare case where a note's slug differs from its
        # stem and aliases were attached to the slug entry).
        for alias in slugs_to_aliases.get(slug, []):
            identities.add(alias.lower())

        if not (identities & referenced_lower):
            orphans.append(str(md.relative_to(vault_dir)))
    return len(orphans), orphans


# ---------------------------------------------------------------------------
# Shadow orphans and truly-dark notes
# Design: [[vault-linking-protocol]]
# Shadow orphan: 0 inbound, ≥1 outbound, ≥1 trigger_keyword — reachable
# via the cue runner but invisible to vault navigation.
# Truly dark: 0 inbound, 0 trigger_keywords — no retrieval path at all.
# ---------------------------------------------------------------------------


def count_shadow_and_dark(vault_dir: Path) -> dict[str, int]:
    """Count shadow orphans and truly-dark notes.

    Returns ``{"shadow_orphan_count": int, "truly_dark_count": int,
    "frontmatter_parse_failures": int}``.
    Dailies, archive, and scaffolding (``index.md``, ``README.md``,
    ``unresolved.md``) are excluded from both categories. Inbound counts
    use the alias-resolved definition from ``count_inbound_links``.

    See :doc:`/reference/structural-link-counting-canonical-source` for
    the canonical definition of structural links and the distinction
    between indexer ``is_structural=1`` and the scanning approach used
    here.

    ``frontmatter_parse_failures`` counts notes whose first line is the
    ``---`` frontmatter fence but ``split_frontmatter`` returned an empty
    dict (unclosed fence or otherwise malformed). Without this counter,
    such notes silently fall into ``truly_dark_count`` because
    ``trigger_keywords`` parses as ``None``. See issue #249.
    """
    inbound = count_inbound_links(vault_dir)
    shadow = 0
    dark = 0
    parse_failures = 0
    for md in _iter_notes(vault_dir):
        rel_parts = md.relative_to(vault_dir).parts
        # Skip non-knowledge folders — see NON_KNOWLEDGE_FOLDERS at module
        # top. Otherwise gh-state (0/0 by design) would dominate the
        # truly_dark_count signal.
        if rel_parts and rel_parts[0] in NON_KNOWLEDGE_FOLDERS:
            continue
        if md.name in EXCLUDED_NAMES:
            continue
        rel = str(md.relative_to(vault_dir))
        if inbound.get(rel, 0) > 0:
            continue
        text = _read_text(md)
        # Redirect stubs are bare-slug wikilink resolvers — by design they
        # carry zero inbound links (they are pointed *at*, not *from*). The
        # ``redirect: <canonical-slug>`` body marker is the structural
        # signature. Counting them as shadow orphans inflates the metric
        # past the real signal — see issue #251.
        if "redirect:" in text:
            continue
        fm, body = split_frontmatter(text)
        # Detect silent frontmatter parse failures: the note opens with a
        # ``---`` fence but parsing returned an empty dict. This is the
        # failure mode from #249 — a missing closing fence or a malformed
        # header silently produces an empty fm, which then makes the note
        # look "truly dark" (no trigger_keywords).
        if not fm and text.lstrip().startswith("---"):
            parse_failures += 1
            logger.warning(
                "frontmatter parse failure (note classified as truly dark "
                "by default): %s",
                rel,
            )
        triggers = fm.get("trigger_keywords")
        trigger_count = len(triggers) if isinstance(triggers, list) else 0
        outbound = _extract_targets(body)
        if trigger_count >= 1 and len(outbound) >= 1:
            shadow += 1
        elif trigger_count == 0:
            dark += 1
    return {
        "shadow_orphan_count": shadow,
        "truly_dark_count": dark,
        "frontmatter_parse_failures": parse_failures,
    }


# ---------------------------------------------------------------------------
# Continuous structural-health checks
# Design: [[2026-05-20-continuous-structural-health-check]] (Task 1).
# Two structural-absence detectors that surface grooming candidates with
# slug lists (the existing shadow/dark counters report only aggregates):
#   - zero_edge_notes: 0 inbound, ≥1 outbound, ≥1 trigger_keyword. The
#     shadow_orphan subset; reachable via the cue runner but invisible to
#     vault navigation.
#   - trigger_gap_notes: research/ notes older than 14 days with 0 trigger
#     keywords and ≥2 outbound wikilinks. Referenced by others but not
#     themselves discoverable via the cue runner — keyword-backfill
#     candidates.
# ---------------------------------------------------------------------------


CONTINUOUS_TRIGGER_GAP_AGE_DAYS = 14
CONTINUOUS_TRIGGER_GAP_MIN_OUTBOUND = 2


def compute_continuous_checks(
    vault_dir: Path,
    today: datetime | None = None,
    trigger_gap_age_days: int = CONTINUOUS_TRIGGER_GAP_AGE_DAYS,
    trigger_gap_min_outbound: int = CONTINUOUS_TRIGGER_GAP_MIN_OUTBOUND,
) -> dict[str, Any]:
    """Continuous structural-absence checks (Task 1 of the design note).

    Returns ``{"zero_edge_notes": {"count": int, "slugs": [str]},
    "trigger_gap_notes": {"count": int, "slugs": [str]}}``.

    Dailies, archive, scaffolding files, and redirect stubs are excluded
    from both buckets (same conventions as :func:`count_shadow_and_dark`).
    Reuses the inbound link graph from :func:`count_inbound_links` and
    the wikilink extractor from :func:`_extract_targets`, so the regex
    walk isn't duplicated.

    See :doc:`/reference/structural-link-counting-canonical-source` for
    the canonical definition of structural links and the distinction
    between Definition 1 (indexer ``is_structural=1``) and the
    body+frontmatter scanning used by :func:`count_inbound_links`.
    """
    if today is None:
        today = _local_now().replace(hour=0, minute=0, second=0, microsecond=0)
    today = today.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
    cutoff = today - timedelta(days=trigger_gap_age_days)

    inbound = count_inbound_links(vault_dir)
    zero_edge: list[str] = []
    trigger_gap: list[str] = []

    for md in _iter_notes(vault_dir):
        rel_parts = md.relative_to(vault_dir).parts
        # Skip non-knowledge folders — see NON_KNOWLEDGE_FOLDERS at module
        # top; same rationale as in count_shadow_and_dark.
        if rel_parts and rel_parts[0] in NON_KNOWLEDGE_FOLDERS:
            continue
        rel = str(md.relative_to(vault_dir))
        text = _read_text(md)
        # Redirect stubs are bare-slug resolvers — by design they have 0
        # inbound + trigger_keywords. Excluding them matches the shadow/dark
        # contract (see issue #251).
        if "redirect:" in text:
            continue
        fm, body = split_frontmatter(text)
        triggers = fm.get("trigger_keywords")
        trigger_count = len(triggers) if isinstance(triggers, list) else 0
        outbound_count = len(_extract_targets(body))
        inbound_count = inbound.get(rel, 0)
        slug = _slug_from_fm(fm, md.stem)

        if inbound_count == 0 and trigger_count >= 1 and outbound_count >= 1:
            zero_edge.append(slug)

        if (
            rel_parts
            and rel_parts[0] == "research"
            and trigger_count == 0
            and outbound_count >= trigger_gap_min_outbound
        ):
            created = _parse_created_date(fm.get("created"))
            if created is not None and created < cutoff:
                trigger_gap.append(slug)

    zero_edge.sort()
    trigger_gap.sort()
    return {
        "zero_edge_notes": {"count": len(zero_edge), "slugs": zero_edge},
        "trigger_gap_notes": {"count": len(trigger_gap), "slugs": trigger_gap},
    }


# ---------------------------------------------------------------------------
# Research note decay
# Design: [[2026-05-09-research-note-decay-metric]]
# Count research/ notes older than 60 days with fewer than 2 inbound links.
# Age determined by the `created:` frontmatter field (immutable), not mtime.
# ---------------------------------------------------------------------------


def count_research_decay(
    vault_dir: Path,
    age_days: int = 60,
    link_threshold: int = 2,
) -> int:
    """Count research/ notes that have fallen out of the vault graph.

    A note *decays* when it is older than ``age_days`` (based on the
    ``created:`` frontmatter field) and has fewer than ``link_threshold``
    inbound wikilinks from other vault notes.

    See :doc:`/reference/structural-link-counting-canonical-source` for
    the canonical definition of structural links. This function uses a
    simplified inbound-count approach (Definition 2: body + frontmatter
    wikilinks from any source) rather than the indexer's
    ``is_structural=1`` (Definition 1).

    Returns the count of decayed notes.

    Notes younger than the age threshold are ignored — they haven't had
    a chance to be referenced.  The threshold prevents flagging the normal
    one-shot nature of research notes before they've had time to
    mature into references.
    """
    research_dir = vault_dir / "research"
    if not research_dir.exists():
        return 0

    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    cutoff = today - timedelta(days=age_days)

    # Build resolution index once.
    by_slug, slugs_to_aliases, alias_lower_to_slug = _build_resolution_index(vault_dir)

    # Count inbound links per research/ note: iterate each source note,
    # resolve its targets, and increment the counter for any research/
    # target that resolves. This counts unique *source notes* per target,
    # not raw link occurrences (a note that links to the same target
    # multiple times still counts as one source).
    research_rel_to_inbound: dict[str, int] = defaultdict(int)
    for md in _iter_resolution_targets(vault_dir):
        text = _read_text(md)
        _fm, body = split_frontmatter(text)
        # Scan body targets.
        targets_body = _extract_targets(body)
        # Scan frontmatter targets (related lists, etc.).
        targets_fm: list[str] = []
        for val in _fm.values():
            if isinstance(val, str):
                targets_fm.extend(_extract_targets(val))
            elif isinstance(val, list):
                for item in val:
                    if isinstance(item, str):
                        targets_fm.extend(_extract_targets(item))
        for target in (*targets_body, *targets_fm):
            resolved = by_slug.get(target) or by_slug.get(target.lower())
            if resolved is None:
                resolved_slug = alias_lower_to_slug.get(target.lower())
                if resolved_slug:
                    resolved = by_slug.get(resolved_slug)
            if resolved is not None:
                rel = str(resolved.relative_to(vault_dir))
                if rel.startswith("research/"):
                    research_rel_to_inbound[rel] += 1

    # Now age each research note and check threshold.
    decay_count = 0
    for md in sorted(research_dir.rglob("*.md")):
        if md.name in EXCLUDED_NAMES:
            continue
        text = _read_text(md)
        fm, _body = split_frontmatter(text)
        # Age from the `created:` frontmatter field.
        created_raw = fm.get("created")
        if created_raw is None:
            # No `created:` field — skip to avoid false positives.
            continue
        created_str = str(created_raw).strip()
        # Parse: expected formats include "YYYY-MM-DD" or "YYYY-MM-DD HH:MM EDT".
        try:
            # Try full timestamp first.
            created_date = datetime.strptime(created_str, "%Y-%m-%d %H:%M %Z")
        except ValueError:
            try:
                created_date = datetime.strptime(created_str, "%Y-%m-%d %H:%M %z")
            except ValueError:
                try:
                    created_date = datetime.strptime(created_str, "%Y-%m-%d")
                except ValueError:
                    # Unparseable date — skip.
                    continue
        if created_date < cutoff:
            rel = str(md.relative_to(vault_dir))
            if research_rel_to_inbound.get(rel, 0) < link_threshold:
                decay_count += 1

    return decay_count


def _count_correction_cascades(vault_dir: Path) -> dict[str, int]:
    """Run correction cascade detection and return summary counts.

    Finds all unpropagated corrections (notes that reference a corrected
    note but not the correction note itself) and returns counts by severity.

    Returns a dict with keys: ``correction_pairs_checked``,
    ``total_unpropagated``, ``high``, ``medium``, ``low``.

    Gated on import failure — if the correction_cascade module isn't
    available, returns zeros silently.
    """
    try:
        report = detect_corrections(vault_dir.parent)
        return {
            "correction_pairs_checked": report.correction_pairs_checked,
            "total_unpropagated": report.total_unpropagated,
            "high": report.high_count,
            "medium": report.medium_count,
            "low": report.low_count,
        }
    except Exception:
        # Module import failure or detection error — don't block the event.
        logger.warning(
            "vault_health: correction_cascade detection failed, returning zeros",
            exc_info=True,
        )
        return {
            "correction_pairs_checked": 0,
            "total_unpropagated": 0,
            "high": 0,
            "medium": 0,
            "low": 0,
        }


# ---------------------------------------------------------------------------
# Phase 2: Continuous decay scoring
# Design: cortex-memory/research/2026-06-10-decay-phase-2-implementation-spec.md
#         cortex-memory/research/2026-06-10-decay-phase-2-file-changes.md
#         cortex-memory/research/2026-06-10-decay-phase-2-sensitivity-analysis.md
# Phase 2.5: all-links degree sub-tier stratification — exempts well-connected
# isolated notes (research notes with body-level wikilinks) from decay.
# Design: cortex-memory/research/2026-06-10-decay-phase-2-5-subtier-stratification.md
#
# Replaces the binary decay flag (access_count <=1 AND last_accessed >7d) with
# a continuous score D in [0.0, 1.0]. Threshold D >= 0.20 = "decayed".
# ---------------------------------------------------------------------------


#: Per-folder protection against decay. Higher = harder to decay. ``archive``
#: at 1.0 is the destination (shouldn't be scored at all); transient folders
#: (``experiments``, ``tools``) get 0.0 so decay flows naturally. See the
#: implementation spec for the rationale behind each constant.
_FOLDER_RESISTANCE: dict[str, float] = {
    "archive": 1.0,
    "dailies": 0.80,
    "gh-state": 0.95,
    "decisions": 0.90,
    "feedback": 0.85,
    "reference": 0.75,
    "projects": 0.30,
    "research": 0.70,
    "conflicts": 0.50,
    "sources": 0.60,
    "people": 0.80,
    "experiments": 0.0,
    "tools": 0.0,
}
_DEFAULT_FOLDER_RESISTANCE = 0.15

#: Per-folder weighting on the access-count protection term. Stable folders
#: (reference, projects, decisions, people, feedback) treat repeated access
#: as a strong stability signal; research gets a smaller weight; transient
#: folders get zero — accessing a daily/gh-state mirror note doesn't make
#: it less decay-eligible.
_ACCESS_WEIGHT: dict[str, float] = {
    # Stable folders — access matters
    "reference": 0.25,
    "projects": 0.25,
    "decisions": 0.25,
    "people": 0.25,
    "feedback": 0.25,
    # Research — mild access benefit
    "research": 0.10,
    "cognitive-science": 0.10,
    "memory-design": 0.10,
    # Transient — access doesn't help
    "dailies": 0.0,
    "gh-state": 0.0,
    "experiments": 0.0,
    "conflicts": 0.0,
}
_DEFAULT_ACCESS_WEIGHT = 0.15

#: in_degree saturation constant. link_resistance = in_degree / (in_degree + k),
#: capped at 0.85 so a single hub with thousands of inbound links can't
#: zero out decay entirely.
_LINK_K = 3
#: Link-resistance saturation cap. Even an extremely well-connected note
#: keeps at least 15% of its decay potential.
_LINK_RESISTANCE_CAP = 0.85

#: Age half-life in days. age_factor = exp(-ln(2) * age_days / tau).
_AGE_TAU = 7

#: Body trigger keywords that proxy-boost a note (cuts decay by 50%).
#: A note whose body literally contains "decay" / "recovery" / "metrics" /
#: "health" / "score" is presumed worth surfacing regardless of access
#: pattern. Trigger detection is case-insensitive substring on the body.
_TRIGGER_KEYWORDS = frozenset({"decay", "recovery", "metrics", "health", "score"})

#: Normalizer for the access term. f(access_count) = log(1 + access_count) /
#: log(1 + 860); 860 is the saturation ceiling from the sensitivity
#: analysis (P99 access_count across the vault, kept fixed so the term
#: doesn't drift as vault-wide reads grow).
_ACCESS_SATURATION = 860
_ACCESS_LOG_BASE = math.log(1 + _ACCESS_SATURATION)

#: Notes whose frontmatter declares ``decay_exempt: true`` are pinned to
#: D = 0.0 regardless of formula inputs. Used for edge cases that folder-
#: based resistance can't cover (e.g. a single archive-bound note inside
#: an otherwise-active folder).
_DECAY_EXEMPT_VALUE = "true"

#: Decay threshold — notes with D >= this are considered "decayed". From
#: the sensitivity analysis: 255 notes (12.1% of vault) at 0.20, matching
#: the binary-flag behavior's intent while protecting stable folders.
DEFAULT_DECAY_SCORE_THRESHOLD = 0.20


def _decay_folder_of(note_path: Path | None, vault_dir: Path) -> str:
    """Top-level folder of ``note_path`` relative to ``vault_dir``. Empty
    string if ``note_path`` is None or doesn't sit under the vault."""
    if note_path is None:
        return ""
    try:
        rel_parts = note_path.relative_to(vault_dir).parts
    except ValueError:
        return ""
    return rel_parts[0] if rel_parts else ""


def compute_decay_score(
    fm: dict[str, Any],
    body: str,
    in_degree: int,
    vault_dir: Path,
    *,
    note_path: Path | None = None,
    today: Any = None,
) -> float:
    """Continuous decay score D in [0.0, 1.0] for one note.

    Formula::

        D = (1 - link_resistance)
            * (1 - folder_resistance)
            * (1 - trigger_proxy)
            * age_factor
            * (1 - access_term)

    Components:

    * ``link_resistance = min(in_degree / (in_degree + 3), 0.85)`` —
      structural connectivity from the wikilink graph.
    * ``folder_resistance`` — folder-based stability (lookup, default 0.15).
    * ``trigger_proxy = 0.5`` if body contains any of {decay, recovery,
      metrics, health, score}; ``0.0`` otherwise.
    * ``age_factor = 1 - exp(-ln(2) * age_days / 7)`` — grows 0→1 with
      age, half-life 7 days against ``fm['created']`` (max value 1.0
      when unparseable, on the assumption undated notes are old).
    * ``access_term = access_weight[folder] * log(1+access_count) /
      log(1+860)`` — folder-weighted access protection.

    Returns ``0.0`` when ``fm['decay_exempt'] == 'true'``.

    ``note_path`` is optional — passing it lets the function derive the
    folder for the per-folder lookups. Without it, both folder lookups
    fall back to the default constants. ``today`` may be a
    ``datetime.date`` or ``datetime.datetime``; defaults to ``_local_now()``.

    The output is clamped to ``[0.0, 1.0]`` and rounded to 6 decimals for
    stable JSON serialization downstream.
    """
    # ── Exemption ────────────────────────────────────────────────
    if str(fm.get("decay_exempt") or "").strip().lower() == _DECAY_EXEMPT_VALUE:
        return 0.0

    # ── today ────────────────────────────────────────────────────
    if today is None:
        today_date = _local_now().date()
    elif isinstance(today, datetime):
        today_date = today.date()
    else:
        today_date = today

    # ── Folder ───────────────────────────────────────────────────
    folder = _decay_folder_of(note_path, vault_dir)
    folder_resistance = _FOLDER_RESISTANCE.get(folder, _DEFAULT_FOLDER_RESISTANCE)

    # ── Link resistance ─────────────────────────────────────────
    try:
        in_deg = max(0, int(in_degree))
    except (TypeError, ValueError):
        in_deg = 0
    link_resistance = min(in_deg / (in_deg + _LINK_K), _LINK_RESISTANCE_CAP)

    # ── Trigger proxy ───────────────────────────────────────────
    body_lower = (body or "").lower()
    trigger_proxy = 0.5 if any(kw in body_lower for kw in _TRIGGER_KEYWORDS) else 0.0

    # ── Age factor ──────────────────────────────────────────────
    # A "decay" score should grow with age — old unaccessed notes are more
    # decayed than fresh ones. Original formula `exp(-ln(2) * age / tau)`
    # decays 1→0 with age, inverting the intended semantic when multiplied
    # INTO the score. Fix (2026-08-11 per thinking's inversion analysis):
    # use `1 - exp(...)` so age_factor grows 0→1 with age. Half-life
    # constant unchanged.
    #
    # No-created-date fallback flips from 1.0 → 1.0 (previously "just-
    # created = no penalty" is now "undated = assume old = max decay
    # eligibility"). Consistent with the semantic fix; no separate change.
    created_dt = _parse_created_date(fm.get("created"))
    if created_dt is None:
        # No created date → assume old (max age_factor).
        age_factor = 1.0
    else:
        created_date = created_dt.date() if isinstance(created_dt, datetime) else created_dt
        age_days = max(0, (today_date - created_date).days)
        age_factor = 1.0 - math.exp(-math.log(2) * age_days / _AGE_TAU)

    # ── Access term ─────────────────────────────────────────────
    access_weight = _ACCESS_WEIGHT.get(folder, _DEFAULT_ACCESS_WEIGHT)
    raw_ac = fm.get("access_count")
    try:
        access_count = max(0, int(raw_ac)) if raw_ac is not None else 0
    except (TypeError, ValueError):
        access_count = 0
    if _ACCESS_LOG_BASE > 0 and access_count > 0:
        access_term = access_weight * (math.log(1 + access_count) / _ACCESS_LOG_BASE)
    else:
        access_term = 0.0
    # f saturates at 1.0 when access_count = 860, so access_term is
    # capped at access_weight by construction; clamp defensively anyway.
    access_term = min(access_term, access_weight)

    # ── Compose ────────────────────────────────────────────────
    score = (
        (1.0 - link_resistance)
        * (1.0 - folder_resistance)
        * (1.0 - trigger_proxy)
        * age_factor
        * (1.0 - access_term)
    )
    return round(max(0.0, min(1.0, score)), 6)


# Internal wikilink-target extraction regex matching the lightweight
# pattern stage_c / stage_d use. We don't pull in
# yaml_lite.extract_wikilinks here because the all-links walk has to be
# fast across thousands of notes — a compiled regex is enough, and we
# only care about the basename target, not full slug normalization.
_ALL_LINKS_WIKILINK_RE = re.compile(
    r"\[\[([^\]|#]+?)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]"
)


def compute_all_links_degree(
    vault_dir: Path,
    target_path: Path,
) -> int:
    """All-links in_degree for ``target_path``: count of other notes that
    wikilink to it via body OR frontmatter values.

    Differs from structural in_degree (which only counts Tier-4 / spec
    links): this captures the organic body-level wikilinks research notes
    use heavily. Phase 2.5 uses this signal to exempt well-connected
    isolated notes from decay — 1D sub-tier in the stratification
    analysis.

    Matches case-insensitively on the basename of the target's filename
    stem; folder qualifiers and section anchors on the source side are
    stripped before comparison. A source note that links to the target
    via multiple shapes (body + frontmatter, or twice in body) still
    counts as ``+1`` — we count source notes, not link occurrences.
    """
    target_stem = target_path.stem.lower()
    try:
        target_resolved = target_path.resolve()
    except OSError:
        target_resolved = target_path
    count = 0
    for md in _iter_resolution_targets(vault_dir):
        try:
            if md.resolve() == target_resolved:
                continue
        except OSError:
            if md == target_path:
                continue
        text = _read_text(md)
        if not text:
            continue
        fm, body = split_frontmatter(text)

        matched = False
        # Body wikilinks
        for m in _ALL_LINKS_WIKILINK_RE.finditer(body):
            raw = m.group(1).strip()
            base = raw.rsplit("/", 1)[-1].lower()
            if base == target_stem:
                matched = True
                break
        # Frontmatter wikilinks (strings or lists of strings)
        if not matched:
            for val in fm.values():
                if isinstance(val, str):
                    for m in _ALL_LINKS_WIKILINK_RE.finditer(val):
                        raw = m.group(1).strip()
                        base = raw.rsplit("/", 1)[-1].lower()
                        if base == target_stem:
                            matched = True
                            break
                elif isinstance(val, list):
                    for item in val:
                        if isinstance(item, str):
                            for m in _ALL_LINKS_WIKILINK_RE.finditer(item):
                                raw = m.group(1).strip()
                                base = raw.rsplit("/", 1)[-1].lower()
                                if base == target_stem:
                                    matched = True
                                    break
                            if matched:
                                break
                if matched:
                    break

        if matched:
            count += 1
    return count


def count_access_decay(
    vault_dir: Path,
    cutoff_days: int = 5,
    access_threshold: int = 0,
) -> int:
    """Count notes with zero (or low) access_count older than cutoff_days.

    This is the **behavioral decay** detector — the dominant decay path
    (99.6% of decayed notes). Unlike ``count_research_decay`` which targets
    structural isolation, this catches notes that are structurally connected
    (have inbound links) but have never been retrieved by the cue runner.

    A note *decays* when:
    - ``created:`` is older than ``cutoff_days``
    - ``access_count:`` <= ``access_threshold`` (default 0)

    Returns the count of decayed notes. Notes younger than the cutoff are
    ignored — they haven't had time to be retrieved.

    Folders excluded: dailies, archive, gh-state, experiments (same as
    ``compute_decay_coverage``).
    """
    vault_dir = vault_dir.resolve()
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    cutoff = today - timedelta(days=cutoff_days)

    decay_count = 0
    for md in vault_dir.rglob("*.md"):
        # Skip non-knowledge folders — see NON_KNOWLEDGE_FOLDERS at module top.
        rel_parts = md.relative_to(vault_dir).parts
        if rel_parts and rel_parts[0] in NON_KNOWLEDGE_FOLDERS:
            continue
        if md.name in EXCLUDED_NAMES:
            continue

        text = _read_text(md)
        fm, _body = split_frontmatter(text)

        created_raw = fm.get("created")
        if created_raw is None:
            continue
        created_date = _parse_created_date(created_raw)
        if created_date is None:
            continue
        if created_date >= cutoff:
            continue

        access_count = _parse_access_count(fm.get("access_count"))
        if access_count is None:
            continue
        if access_count > access_threshold:
            continue

        decay_count += 1

    return decay_count


# ---------------------------------------------------------------------------
# Decay coverage (Layer 1 blind-spot detection)
# Design: [[2026-05-10-decay-blind-spot-detection-design]]
# Pool: notes that were `access_count == 0` and age >= 5 days at the cue
# runner activation date. Coverage: fraction of pool with last_accessed
# inside the window. A note that was in the decayed pool at activation
# and has since been touched (access_count > 0, last_accessed >= activation)
# still counts as part of the pool — that's the whole point: we want to
# see whether the pool is shrinking via access, not just freeze a snapshot.
# ---------------------------------------------------------------------------


# Cue runner went live 2026-05-06. Before that date, no access events
# were generated by the retrieval path, so any `access_count > 0` /
# `last_accessed >= 2026-05-06` is a real post-activation read.
DECAY_COVERAGE_ACTIVATION_DATE = "2026-05-06"

# Folders excluded from the decayed-pool candidate set. Dailies are
# activity logs (not retrievable knowledge); index/README/unresolved are
# vault scaffolding; archive/ is intentionally cold storage. gh-state
# holds GitHub issue/PR state-mirror notes — operational records with
# 0 trigger_keywords by design, so the cue runner is never expected to
# surface them. decisions/ holds ADRs that are read once at the time of
# the decision and then referenced sparsely on revisit; feedback/ holds
# one-time system observations that shape future behavior without
# re-query. All five categories are intentionally low-access, not
# decayed — counting them in the decayed pool would depress the
# coverage signal with notes that nobody is supposed to be reading.
_DECAY_EXCLUDED_FOLDERS = frozenset(
    {"dailies", "archive", "gh-state", "decisions", "feedback"}
)


def _parse_access_count(raw: Any) -> int | None:
    """Best-effort parser for the ``access_count:`` frontmatter field."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return None


def _parse_last_accessed(raw: Any) -> datetime | None:
    """Parse ``last_accessed`` to a naive midnight datetime, or None."""
    return _parse_created_date(raw)


def _parse_speaking_accessed(raw: Any) -> datetime | None:
    """Parse ``speaking_accessed_at`` ISO 8601 frontmatter to a datetime.

    Unlike ``last_accessed`` (date-only, ``YYYY-MM-DD``), the cue runner
    writes ``speaking_accessed_at`` as an ISO 8601 timestamp with second
    precision (e.g. ``2026-07-29T14:38:13`` — see ``cue_runner.py``
    ``_bump_access``). This is the pure behavioral signal: grooming
    passes bump ``last_accessed`` but never touch ``speaking_accessed_at``.

    Returns a naive datetime (tz-aware inputs are converted to UTC and
    stripped) so downstream comparisons against the naive
    ``window_floor``/``activation`` values don't raise ``TypeError``.
    Returns ``None`` for missing, empty, malformed, or unparseable input.
    """
    if raw is None:
        return None
    if isinstance(raw, datetime):
        dt = raw
    else:
        s = str(raw).strip()
        if not s:
            return None
        try:
            dt = datetime.fromisoformat(s)
        except (ValueError, TypeError):
            return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _note_domain(fm: dict[str, Any], rel: str) -> str:
    """Domain bucket for a note: frontmatter ``domain:`` or folder name."""
    raw = fm.get("domain")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    parts = rel.split("/", 1)
    if len(parts) > 1:
        return parts[0]
    return "uncategorized"


def compute_decay_coverage(
    vault_dir: Path,
    window_days: int = 14,
    activation_date: str = DECAY_COVERAGE_ACTIVATION_DATE,
    cutoff_days: int = 5,
    today: datetime | None = None,
) -> dict[str, Any]:
    """Compute Layer 1 decay coverage — see design note for the contract.

    **Definition note:** This function's ``structural_coverage_pct`` field
    uses Definition 3 from :doc:`/reference/structural-link-counting-canonical-source`
    — a link is structural if it comes from a *recently-accessed* note, regardless
    of target folder. This differs from Definition 1 (indexer
    ``is_structural=1``), which requires the *target note's folder* to be in
    ``STRUCTURAL_FOLDERS``. The canonical source note reconciles these definitions
    and recommends Definition 1 for D-sweep verification.

    **Decayed pool** (at activation):
    - ``created`` <= ``activation_date - cutoff_days`` (note was already
      ``cutoff_days`` old at activation; the 5-day cliff had already passed
      so it was eligible to decay)
    - At activation, either still untouched (currently ``access_count == 0``)
      OR read only post-activation by the cue runner
      (``speaking_accessed_at >= activation_date``). That gives us the set
      of notes that *were* in the decayed pool when the cue runner came
      online, regardless of whether they've since been recovered.
    - Excludes ``dailies/`` and ``archive/`` (and the standard scaffolding
      files via :func:`_iter_notes`).

    **Accessed in window**: pool members whose ``speaking_accessed_at``
    is on or after ``max(today - window_days, activation_date)``. The
    activation floor matters in the first weeks post-activation, when
    ``today - window_days`` predates the cue runner and would inflate the
    window. ``speaking_accessed_at`` (not ``last_accessed``) is used
    because grooming passes bump ``last_accessed`` without a read — see
    [[decay-coverage-source-fix-implementation-design]].

    Returns the payload shape documented in the design note:

    ``{total_decayed_notes, decayed_accessed_in_window, decay_coverage_pct,
       window_days, activation_date, by_domain: {domain: {decayed,
       accessed, coverage_pct}}}``.

    When the pool is empty, ``decay_coverage_pct`` is ``1.0`` (vacuously
    healthy — nothing to recover means nothing is stuck).
    """
    if today is None:
        today = _local_now().replace(hour=0, minute=0, second=0, microsecond=0)
    today = today.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)

    activation = _parse_created_date(activation_date)
    if activation is None:
        raise ValueError(f"unparseable activation_date: {activation_date!r}")
    # Notes had to be at least cutoff_days old at activation to count as
    # "decayed at activation". A note created on activation-day is fresh,
    # not decayed.
    age_cutoff = activation - timedelta(days=cutoff_days)

    window_floor_by_days = today - timedelta(days=window_days)
    # Cap the window at the activation date — pre-activation access events
    # didn't exist, so a 7-day window in week 1 should still floor at
    # activation. As the activation date recedes into the past, the
    # window_days bound takes over naturally.
    window_floor = max(window_floor_by_days, activation)

    by_domain: dict[str, dict[str, int]] = defaultdict(
        lambda: {"decayed": 0, "accessed": 0}
    )
    total_decayed = 0
    total_accessed = 0

    # Structural reachability: pre-build resolution index + tracking sets.
    # Indexed once so the post-loop pass can resolve wikilink targets from
    # recently-accessed notes back to decayed-pool slugs.
    by_slug, _slugs_to_aliases, alias_lower_to_slug = _build_resolution_index(
        vault_dir
    )
    decayed_by_slug: dict[str, str] = {}       # slug_lower → domain
    decayed_rel_to_slug: dict[str, str] = {}   # rel_lower → slug_lower
    accessed_decay_slugs: set[str] = set()     # directly-accessed decayed slugs
    # Split the decayed pool by access history so structural recovery can be
    # diagnosed separately for "ever read" vs "never read" notes. Every
    # decayed note lands in exactly one of these two sets.
    ever_accessed_in_pool: set[str] = set()
    zero_access_in_pool: set[str] = set()

    for md in _iter_notes(vault_dir):
        rel_parts = md.relative_to(vault_dir).parts
        if rel_parts and rel_parts[0] in _DECAY_EXCLUDED_FOLDERS:
            continue
        text = _read_text(md)
        fm, _body = split_frontmatter(text)

        # Defer to stage_d's fitness exemption so the two views of the
        # decay pool agree on which notes the intervention actually
        # targets. Fitness-domain notes are fixed-schedule skill-path
        # writes (workouts, meals, weights), not behavioral decay — they
        # never receive cue-runner pressure, so counting them in the
        # denominator only depresses the recovery signal with notes
        # nobody is supposed to be reading.
        if _is_fitness_domain(fm):
            continue

        created = _parse_created_date(fm.get("created"))
        if created is None or created > age_cutoff:
            continue

        access_count = _parse_access_count(fm.get("access_count"))
        if access_count is None:
            continue

        speaking_accessed_at = _parse_speaking_accessed(
            fm.get("speaking_accessed_at")
        )

        # Was this note in the decayed pool at activation?
        # Yes if either: never accessed (count == 0), or every read the cue
        # runner saw happened on/after activation (count > 0 AND
        # ``speaking_accessed_at >= activation``). A note with count > 0
        # and no ``speaking_accessed_at`` (or one before activation) was
        # already in active circulation pre-cue and isn't a decay case.
        #
        # We deliberately use ``speaking_accessed_at`` — not
        # ``last_accessed`` — because grooming passes (atomization,
        # dedupe, recombination) bump ``last_accessed`` without a human
        # or cue-runner ever having read the note, which used to inflate
        # pool membership and coverage by ~5.9x.
        # See [[decay-coverage-source-fix-implementation-design]].
        if access_count == 0:
            in_pool = True
        elif (
            speaking_accessed_at is not None
            and speaking_accessed_at >= activation
        ):
            in_pool = True
        else:
            in_pool = False
        if not in_pool:
            continue

        rel = str(md.relative_to(vault_dir))
        domain = _note_domain(fm, rel)
        total_decayed += 1
        by_domain[domain]["decayed"] += 1

        slug = _slug_from_fm(fm, md.stem) or md.stem
        slug_lower = slug.lower()
        decayed_by_slug[slug_lower] = domain
        decayed_rel_to_slug[rel.lower()] = slug_lower

        # Classify into exactly one of the access-history sets: a note with
        # any access history (access_count > 0) is "ever accessed"; an
        # untouched note is "zero access".
        if access_count > 0:
            ever_accessed_in_pool.add(slug_lower)
        else:
            zero_access_in_pool.add(slug_lower)

        if (
            speaking_accessed_at is not None
            and speaking_accessed_at >= window_floor
        ):
            total_accessed += 1
            by_domain[domain]["accessed"] += 1
            accessed_decay_slugs.add(slug_lower)
            ever_accessed_in_pool.add(slug_lower)

    # ── Structural reachability ──────────────────────────────────
    # A decayed note is "structurally covered" if it was directly
    # accessed in the window OR has ≥ 1 inbound link from a
    # recently-accessed note. Union of direct + structural support.
    #
    # Pass: for each recently-accessed note, follow its wikilink
    # targets to find decayed notes it links to.
    #
    # "Recently accessed" means the cue runner (or a human read via the
    # cue-runner path) touched this note in the window, not that a
    # grooming pass rewrote its frontmatter.
    struct_links_slugs: set[str] = set()
    for md in _iter_notes(vault_dir):
        text = _read_text(md)
        fm, body = split_frontmatter(text)
        speaking_accessed_at = _parse_speaking_accessed(
            fm.get("speaking_accessed_at")
        )
        if (
            speaking_accessed_at is None
            or speaking_accessed_at < window_floor
        ):
            continue
        targets: list[str] = list(_extract_targets(body))
        for val in fm.values():
            if isinstance(val, str):
                targets.extend(_extract_targets(val))
            elif isinstance(val, list):
                for item in val:
                    if isinstance(item, str):
                        targets.extend(_extract_targets(item))
        for target in targets:
            target_lower = target.lower()
            if target_lower in decayed_by_slug:
                struct_links_slugs.add(target_lower)
                continue
            resolved = _resolve_rel(
                target, vault_dir, by_slug, alias_lower_to_slug,
            )
            if resolved is not None:
                if resolved.lower() in decayed_rel_to_slug:
                    struct_links_slugs.add(
                        decayed_rel_to_slug[resolved.lower()],
                    )

    # Union of direct access + structural support, split by access history.
    # ``struct_recovered_accessed`` starts as a copy of the directly-accessed
    # slugs (all of which are "ever accessed" by construction); every
    # structural-link slug not already directly accessed is then routed to the
    # accessed or zero-access bucket. The union of the two buckets is therefore
    # identical to the old ``accessed_decay_slugs | struct_links_slugs``, so
    # ``struct_coverage`` (decay_coverage_structural_pct) is unchanged.
    struct_recovered_accessed: set[str] = set(accessed_decay_slugs)
    struct_recovered_zero_access: set[str] = set()
    for slug in struct_links_slugs:
        if slug in accessed_decay_slugs:
            continue
        if slug in ever_accessed_in_pool:
            struct_recovered_accessed.add(slug)
        elif slug in zero_access_in_pool:
            struct_recovered_zero_access.add(slug)
    struct_recovered_set = struct_recovered_accessed | struct_recovered_zero_access
    struct_coverage = (
        round(100.0 * len(struct_recovered_set) / total_decayed, 2)
        if total_decayed > 0
        else 100.0
    )
    n_accessed = len(ever_accessed_in_pool)
    n_zero = len(zero_access_in_pool)
    struct_recovery_accessed = (
        round(100.0 * len(struct_recovered_accessed) / n_accessed, 2)
        if n_accessed > 0
        else 100.0
    )
    struct_recovery_zero_access = (
        round(100.0 * len(struct_recovered_zero_access) / n_zero, 2)
        if n_zero > 0
        else 0.0
    )

    # Per-domain structural counts
    struct_by_domain: dict[str, int] = defaultdict(int)
    for slug_lower in struct_recovered_set:
        struct_by_domain[decayed_by_slug[slug_lower]] += 1

    # Per-domain access-history split: numerators (recovered) and
    # denominators (pool members) for the accessed / zero-access buckets.
    accessed_recovered_by_domain: dict[str, int] = defaultdict(int)
    for slug_lower in struct_recovered_accessed:
        accessed_recovered_by_domain[decayed_by_slug[slug_lower]] += 1
    zero_recovered_by_domain: dict[str, int] = defaultdict(int)
    for slug_lower in struct_recovered_zero_access:
        zero_recovered_by_domain[decayed_by_slug[slug_lower]] += 1
    accessed_pool_by_domain: dict[str, int] = defaultdict(int)
    for slug_lower in ever_accessed_in_pool:
        accessed_pool_by_domain[decayed_by_slug[slug_lower]] += 1
    zero_pool_by_domain: dict[str, int] = defaultdict(int)
    for slug_lower in zero_access_in_pool:
        zero_pool_by_domain[decayed_by_slug[slug_lower]] += 1

    coverage_pct = (
        round(100.0 * total_accessed / total_decayed, 2)
        if total_decayed > 0
        else 100.0
    )
    domain_payload: dict[str, dict[str, float | int]] = {}
    for domain, counts in sorted(by_domain.items()):
        d_total = counts["decayed"]
        d_acc = counts["accessed"]
        d_pct = round(100.0 * d_acc / d_total, 2) if d_total > 0 else 0.0
        d_struct = struct_by_domain.get(domain, 0)
        d_struct_pct = (
            round(100.0 * d_struct / d_total, 2) if d_total > 0 else 0.0
        )
        d_acc_pool = accessed_pool_by_domain.get(domain, 0)
        d_zero_pool = zero_pool_by_domain.get(domain, 0)
        d_acc_recovered = accessed_recovered_by_domain.get(domain, 0)
        d_zero_recovered = zero_recovered_by_domain.get(domain, 0)
        d_struct_recovery_accessed = (
            round(100.0 * d_acc_recovered / d_acc_pool, 2)
            if d_acc_pool > 0
            else 100.0
        )
        d_struct_recovery_zero_access = (
            round(100.0 * d_zero_recovered / d_zero_pool, 2)
            if d_zero_pool > 0
            else 0.0
        )
        domain_payload[domain] = {
            "decayed": d_total,
            "accessed": d_acc,
            "coverage_pct": d_pct,
            "struct_recovered": d_struct,
            "structural_coverage_pct": d_struct_pct,
            "structural_recovery_for_accessed_notes": d_struct_recovery_accessed,
            "structural_recovery_for_zero_access_notes": (
                d_struct_recovery_zero_access
            ),
            # Raw pool sizes + recovered counts disambiguate 0.0% recovery:
            # "zero recovered out of a real pool" (problem) vs "zero
            # recovered out of an empty pool" (vacuous). Design:
            # cortex-memory/research/
            # 2026-08-03-decay-coverage-access-history-fields.md.
            "accessed_pool_size": d_acc_pool,
            "zero_access_pool_size": d_zero_pool,
            "accessed_recovered": d_acc_recovered,
            "zero_access_recovered": d_zero_recovered,
        }

    return {
        "total_decayed_notes": total_decayed,
        "decayed_accessed_in_window": total_accessed,
        "decay_coverage_pct": coverage_pct,
        "decay_coverage_structural_pct": struct_coverage,
        "structural_recovery_for_accessed_notes": struct_recovery_accessed,
        "structural_recovery_for_zero_access_notes": struct_recovery_zero_access,
        "window_days": window_days,
        "activation_date": activation_date,
        "by_domain": domain_payload,
    }


# ---------------------------------------------------------------------------
# Rolling decay pool
# Design: [[decay-pool-rollover-design]]
# A 90-day window of notes that have entered decay, complementing the
# static activation pool. Provides real-time visibility into current
# decay state.
# ---------------------------------------------------------------------------

_ROLLING_POOL_WINDOW_DAYS = 90
_ROLLING_POOL_AGE_CLIFF_DAYS = 11


def compute_rolling_pool_coverage(
    vault_dir: Path,
    window_days: int = _ROLLING_POOL_WINDOW_DAYS,
    age_cliff_days: int = _ROLLING_POOL_AGE_CLIFF_DAYS,
    today: datetime | None = None,
) -> dict[str, Any]:
    """Compute rolling decay pool coverage.

    **Rolling pool** (90-day window):
    - ``created`` between ``today - window_days`` and ``today - age_cliff_days``
    - ``access_count == 0`` (never accessed)
    - Excludes dailies, archive, gh-state, decisions, feedback, fitness-domain
    - Disjoint from the static pool by construction (creation date filter)

    **Structural coverage:** Same algorithm as the static pool — a note is
    "structurally covered" if it has ≥ 1 inbound link from a recently-accessed
    note (last_accessed within 7-day window).

    Returns ``{"rolling_decay_count", "rolling_structural_recovered",
    "rolling_decay_structural_pct", "by_domain"}``.
    """
    if today is None:
        today = _local_now().replace(hour=0, minute=0, second=0, microsecond=0)
    today = today.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)

    # Creation date bounds
    window_start = today - timedelta(days=window_days)
    age_cutoff = today - timedelta(days=age_cliff_days)

    # 7-day access window for structural coverage
    window_floor = today - timedelta(days=7)

    # Excluded folders (same as static pool, plus decisions/feedback)
    excluded = frozenset(
        {"dailies", "archive", "gh-state", "decisions", "feedback"}
    )

    by_domain: dict[str, dict[str, int]] = defaultdict(
        lambda: {"decayed": 0, "struct_recovered": 0}
    )
    total_rolling = 0
    total_struct_recovered = 0

    # Structural reachability: pre-build resolution index + tracking sets.
    by_slug, _slugs_to_aliases, alias_lower_to_slug = _build_resolution_index(
        vault_dir
    )
    rolling_by_slug: dict[str, str] = {}      # slug_lower → domain
    rolling_rel_to_slug: dict[str, str] = {}   # rel_lower → slug_lower
    accessed_slugs: set[str] = set()           # recently-accessed slugs

    # First pass: identify recently-accessed notes (for structural links)
    # and collect the rolling pool.
    for md in _iter_notes(vault_dir):
        rel_parts = md.relative_to(vault_dir).parts
        if rel_parts and rel_parts[0] in excluded:
            continue
        text = _read_text(md)
        fm, body = split_frontmatter(text)

        if _is_fitness_domain(fm):
            continue

        created = _parse_created_date(fm.get("created"))
        if created is None:
            continue

        # Creation date bounds for rolling pool
        if created < window_start or created >= age_cutoff:
            # Still check if this is a recently-accessed note (for structural
            # link scanning from outside the rolling pool)
            last_accessed = _parse_last_accessed(fm.get("last_accessed"))
            if last_accessed is not None and last_accessed >= window_floor:
                # Collect its targets for structural link scanning
                targets: list[str] = list(_extract_targets(body))
                for val in fm.values():
                    if isinstance(val, str):
                        targets.extend(_extract_targets(val))
                    elif isinstance(val, list):
                        for item in val:
                            if isinstance(item, str):
                                targets.extend(_extract_targets(item))
                for target in targets:
                    target_lower = target.lower()
                    if target_lower in rolling_by_slug:
                        accessed_slugs.add(target_lower)
            continue

        # This note is in the rolling pool. Check access_count.
        access_count = _parse_access_count(fm.get("access_count"))
        if access_count is None or access_count > 0:
            continue

        rel = str(md.relative_to(vault_dir))
        domain = _note_domain(fm, rel)
        total_rolling += 1
        by_domain[domain]["decayed"] += 1

        slug = _slug_from_fm(fm, md.stem) or md.stem
        slug_lower = slug.lower()
        rolling_by_slug[slug_lower] = domain
        rolling_rel_to_slug[rel.lower()] = slug_lower

    # Structural reachability: for each recently-accessed note, follow its
    # wikilink targets to find rolling pool notes it links to.
    for md in _iter_notes(vault_dir):
        text = _read_text(md)
        fm, body = split_frontmatter(text)
        last_accessed = _parse_last_accessed(fm.get("last_accessed"))
        if last_accessed is None or last_accessed < window_floor:
            continue
        targets: list[str] = list(_extract_targets(body))
        for val in fm.values():
            if isinstance(val, str):
                targets.extend(_extract_targets(val))
            elif isinstance(val, list):
                for item in val:
                    if isinstance(item, str):
                        targets.extend(_extract_targets(item))
        for target in targets:
            target_lower = target.lower()
            if target_lower in rolling_by_slug:
                accessed_slugs.add(target_lower)
                continue
            resolved = _resolve_rel(
                target, vault_dir, by_slug, alias_lower_to_slug,
            )
            if resolved is not None:
                if resolved.lower() in rolling_rel_to_slug:
                    accessed_slugs.add(
                        rolling_rel_to_slug[resolved.lower()],
                    )

    # Compute per-domain structural counts
    struct_by_domain: dict[str, int] = defaultdict(int)
    for slug_lower in accessed_slugs:
        struct_by_domain[rolling_by_slug[slug_lower]] += 1

    total_struct_recovered = len(accessed_slugs)
    struct_coverage = (
        round(100.0 * total_struct_recovered / total_rolling, 2)
        if total_rolling > 0
        else 100.0
    )

    domain_payload: dict[str, dict[str, float | int]] = {}
    for domain, counts in sorted(by_domain.items()):
        d_total = counts["decayed"]
        d_struct = struct_by_domain.get(domain, 0)
        d_struct_pct = (
            round(100.0 * d_struct / d_total, 2) if d_total > 0 else 0.0
        )
        domain_payload[domain] = {
            "decayed": d_total,
            "struct_recovered": d_struct,
            "structural_coverage_pct": d_struct_pct,
        }

    return {
        "rolling_decay_count": total_rolling,
        "rolling_structural_recovered": total_struct_recovered,
        "rolling_decay_structural_pct": struct_coverage,
        "by_domain": domain_payload,
    }


def compute_template_adherence(note_path: Path, schema: list[str]) -> float:
    """Score a note against a list of expected ``##`` section headings.

    Returns a value in ``[0.0, 1.0]``: the fraction of ``schema`` sections
    that are BOTH structurally present (a ``## <name>`` heading exists)
    AND have at least ``_TEMPLATE_ADHERENCE_MIN_WORDS`` words of body
    content between that heading and the next ``##`` heading (or EOF).

    The two-gate design is deliberate. Counting "heading exists" alone
    would reward stubs — a note can drop the five canonical ADR headings
    and leave each body blank. The content gate is the second axis of
    the structural-monitoring design (structure × content).

    Edge cases:
    - Empty schema → ``1.0`` (vacuously adherent).
    - File unreadable → ``0.0`` (treat the same as fully non-adherent).
    - Frontmatter is stripped before scanning, so a ``##`` heading inside
      the frontmatter block can't false-positive.
    """
    if not schema:
        return 1.0

    try:
        text = note_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return 0.0

    _fm, body = split_frontmatter(text)

    found = 0
    for section in schema:
        heading_re = re.compile(
            rf"^##\s+{re.escape(section)}\s*$", re.MULTILINE
        )
        heading_match = heading_re.search(body)
        if heading_match is None:
            continue
        # Find the next top-level ``##`` heading after this one (or EOF).
        # ``##`` matches both ``## Foo`` and ``### Foo``; require a word
        # boundary so subsections don't terminate the parent body.
        next_heading_re = re.compile(r"^##\s+\S", re.MULTILINE)
        next_match = next_heading_re.search(body, heading_match.end())
        section_body = body[heading_match.end(): next_match.start() if next_match else len(body)]
        if len(section_body.split()) >= _TEMPLATE_ADHERENCE_MIN_WORDS:
            found += 1

    return found / len(schema)


def _aggregate_adr_template_adherence(vault_dir: Path) -> dict[str, Any]:
    """Aggregate ``compute_template_adherence`` over every ADR-typed note.

    Filters by frontmatter ``note_type == "adr"`` using the same parsing
    style as the rest of the module. Returns a strictly-additive payload
    for the ``vault_health`` event:

    ``{avg, count, below_threshold}`` where ``avg`` is the mean adherence
    across all ADR notes (``0.0`` when count is zero — explicit instead of
    NaN so downstream consumers don't crash), and ``below_threshold`` is
    the count of ADRs scoring under ``_ADR_ADHERENCE_THRESHOLD``.

    Phase 1 of the structural-monitoring design: ADR-only on purpose.
    """
    scores: list[float] = []
    for md in _iter_notes(vault_dir):
        text = _read_text(md)
        if not text:
            continue
        fm, _body = split_frontmatter(text)
        note_type = str(fm.get("note_type") or "").strip().lower()
        if note_type != "adr":
            continue
        scores.append(compute_template_adherence(md, ADR_SCHEMA))

    count = len(scores)
    if count == 0:
        return {"avg": 0.0, "count": 0, "below_threshold": 0}
    avg = sum(scores) / count
    below = sum(1 for s in scores if s <= _ADR_ADHERENCE_THRESHOLD)
    return {"avg": avg, "count": count, "below_threshold": below}


# ---------------------------------------------------------------------------
# Recovery state: post-burst recovery tracking
# Design: [[2026-05-09-post-burst-recovery-tracking]]
# Three signals over a 14-day rolling window:
#   1. Tier 1 ratio (% of research notes with ≥ 10 inbound links)
#   2. Output rate trend (slope of daily research note creation)
#   3. Structural debt delta (change in orphan+broken over window)
# ---------------------------------------------------------------------------


def count_inbound_links(
    vault_dir: Path,
    exclude: frozenset[str] | None = None,
) -> dict[str, int]:
    """Count how many inbound links each note receives from the vault.

    Returns ``{relpath: count}`` where *relpath* is relative to ``vault_dir``
    and *count* is the number of other notes that reference this note via
    a wikilink (in body or frontmatter).

    See :doc:`/reference/structural-link-counting-canonical-source` for
    the canonical definition of structural links and why this function
    counts body + frontmatter wikilinks (Definition 2) rather than the
    indexer's ``is_structural=1`` (Definition 1).

    ``exclude`` is an optional set of relpaths to ignore as both sources
    and targets (useful for ignoring dailies when computing hub ratios).
    """
    if exclude is None:
        exclude = frozenset()

    by_slug, slugs_to_aliases, alias_lower_to_slug = _build_resolution_index(
        vault_dir,
    )

    def _resolve(target: str) -> str | None:
        lower = target.lower()
        resolved = by_slug.get(lower)
        if resolved is None:
            resolved_slug = alias_lower_to_slug.get(lower)
            if resolved_slug:
                resolved = by_slug.get(resolved_slug)
        if resolved is None:
            return None
        return str(resolved.relative_to(vault_dir))

    # Count one inbound per wikilink occurrence per source file. Two links
    # from different sources to the same target → 2 inbound. Multiple links
    # from a single source to the same target collapse to 1 (a note that
    # references hub three times shouldn't triple-count itself as a hub fan).
    inbound: dict[str, int] = defaultdict(int)
    for md in _iter_resolution_targets(vault_dir):
        if str(md.relative_to(vault_dir)) in exclude:
            continue
        text = _read_text(md)
        _fm, body = split_frontmatter(text)
        per_source_targets: set[str] = set()
        for target in _extract_targets(body):
            per_source_targets.add(target.lower())
        for val in _fm.values():
            if isinstance(val, str):
                for target in _extract_targets(val):
                    per_source_targets.add(target.lower())
            elif isinstance(val, list):
                for item in val:
                    if isinstance(item, str):
                        for target in _extract_targets(item):
                            per_source_targets.add(target.lower())
        for target in per_source_targets:
            rel = _resolve(target)
            if rel is not None and rel not in exclude:
                inbound[rel] += 1
    return dict(inbound)


def count_tier1_ratio(
    vault_dir: Path,
    notes_7d_cutoff: datetime | None = None,
) -> dict[str, float | int]:
    """Compute the Tier 1 ratio for research/ notes ≥ 7 days old.

    **Tier 1 ratio** = fraction of 7-day-old research/ notes that have
    ≥ 10 inbound links from other vault notes.

    Only notes in the ``research/`` subdirectory count toward the metric.
    Notes younger than 7 days are excluded (they haven't had time to
    accumulate inbound links).

    Returns ``{"ratio": float, "hubs": int, "total": int}`` where
    *hubs* is the count of notes with ≥ 10 inbound links and *total*
    is the count of research/ notes ≥ 7 days old.
    """
    if notes_7d_cutoff is None:
        notes_7d_cutoff = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)

    # Collect research/ notes created ≥ 7 days ago. Uses `created:` frontmatter,
    # not mtime — bulk backfills (e.g. trigger_keyword) rewrite every file and
    # would zero out the mtime-based age signal.
    old_notes: list[Path] = []
    research_dir = vault_dir / "research"
    if not research_dir.exists():
        return {"ratio": 0.0, "hubs": 0, "total": 0}
    for md in sorted(research_dir.rglob("*.md")):
        if md.name in EXCLUDED_NAMES:
            continue
        text = _read_text(md)
        fm, _body = split_frontmatter(text)
        created = _parse_created_date(fm.get("created"))
        if created is None or created >= notes_7d_cutoff:
            continue  # too recent or no created: field
        old_notes.append(md)

    if not old_notes:
        return {"ratio": 0.0, "hubs": 0, "total": 0}

    # Count inbound links (excluding dailies as sources to avoid
    # inflating counts with activity-log references).
    inbound = count_inbound_links(vault_dir, exclude=frozenset(
        str(d.relative_to(vault_dir))
        for d in (vault_dir / "dailies").rglob("*.md")
        if d.is_file()
    ) if (vault_dir / "dailies").exists() else frozenset())

    hubs = 0
    for md in old_notes:
        rel = str(md.relative_to(vault_dir))
        count = inbound.get(rel, 0)
        if count >= 10:
            hubs += 1

    ratio = hubs / len(old_notes) if old_notes else 0.0
    return {"ratio": round(ratio, 4), "hubs": hubs, "total": len(old_notes)}


def _linear_regression_slope(x: list[float], y: list[float]) -> float:
    """Ordinary least-squares slope for paired (x, y) data.

    Returns 0.0 if fewer than 2 points or all x values are identical.
    """
    n = len(x)
    if n < 2:
        return 0.0
    mean_x = sum(x) / n
    # Check for zero variance in x.
    if all(xi == mean_x for xi in x):
        return 0.0
    numerator = sum((xi - mean_x) * (yi - sum(y) / n) for xi, yi in zip(x, y))
    denominator = sum((xi - mean_x) ** 2 for xi in x)
    if denominator == 0:
        return 0.0
    return numerator / denominator


def count_output_rate_slope(
    vault_dir: Path,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
) -> dict[str, float | int]:
    """Compute the slope of daily research/ note creation over a window.

    Counts notes in ``research/*.md`` by `created:` frontmatter date (in
    calendar-day buckets), fits an OLS line, and returns the slope
    (notes/day/day). Frontmatter is used rather than mtime so bulk
    backfills don't masquerade as a creation burst.

    Positive slope = output accelerating (burst).  Negative = output
    declining (recovery).  Near-zero = stable.

    Returns ``{"slope": float, "days": int, "counts": list[int]}``.
    """
    if window_start is None:
        window_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=14)
    if window_end is None:
        window_end = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)

    ws = window_start.replace(tzinfo=None)
    we = window_end.replace(tzinfo=None)

    # Bucket notes by calendar day of `created:` frontmatter date.
    daily: dict[datetime, int] = defaultdict(int)
    research_dir = vault_dir / "research"
    if research_dir.exists():
        for md in research_dir.rglob("*.md"):
            if md.name in EXCLUDED_NAMES:
                continue
            text = _read_text(md)
            fm, _body = split_frontmatter(text)
            created = _parse_created_date(fm.get("created"))
            if created is None:
                continue
            day = created.replace(hour=0, minute=0, second=0, microsecond=0)
            if ws <= day < we:
                daily[day] += 1

    if not daily:
        return {"slope": 0.0, "days": 0, "counts": []}

    # Create a full day sequence so gaps (zero-creation days) are
    # counted — this matters for the slope.
    days: list[datetime] = []
    counts: list[int] = []
    current = ws.replace(hour=0, minute=0, second=0, microsecond=0)
    while current <= we:
        days.append(current)
        counts.append(daily.get(current, 0))
        current += timedelta(days=1)

    x_vals = [float(i) for i in range(len(days))]
    y_vals = [float(c) for c in counts]
    slope = _linear_regression_slope(x_vals, y_vals)
    return {"slope": round(slope, 4), "days": len(days), "counts": counts}


def _read_events_jsonl(path: Path) -> list[dict[str, Any]]:
    """Read and return all events from a JSONL event file."""
    events: list[dict[str, Any]] = []
    if not path.exists():
        return events
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    except OSError:
        pass
    return events


def _event_structural_debt(event: dict[str, Any]) -> int:
    """Structural debt from a single vault_health event: orphans + broken."""
    return event.get("orphan_notes", 0) + event.get("broken_wikilinks", 0)


# Default lookback for the observation-only trend fields introduced by
# [[recovery-classification-improvement]]. N=10 vault_health events is
# ~3-4 days of active-mode data. The pre-dispatch baseline analysis
# [[2026-06-30-tier1-trend-observation-baseline]] found R² is often
# negative at this window size; that's expected — the observation-only
# rollout exists precisely to collect the data needed to tune this.
_TREND_LOOKBACK_EVENTS = 10

# R² threshold above which a ``structural_debt_trend`` slope is considered
# "actionable" — i.e. the linear fit explains enough of the variance for
# downstream consumers (recovery classification, thinking heuristics) to
# treat the slope as signal rather than noise. 0.7 is the standard
# social-science / engineering convention for a moderate-to-strong linear
# fit; below it, the slope carries too much noise to base decisions on.
# See [[research/2026-07-27-structural-debt-trend-actionability]] for the
# threshold rationale and the 2026-07-26 spike that motivated the fix.
# Kept as a module-level constant so future tuning is a one-line change.
_STRUCTURAL_DEBT_TREND_R2_THRESHOLD = 0.7


def _linear_regression_r_squared(x: list[float], y: list[float]) -> float:
    """Coefficient of determination for the OLS fit of y on x.

    Returns 0.0 for pathological inputs (fewer than 2 points, zero
    variance in x, or zero variance in y). Values in [0, 1] indicate
    the fraction of variance in ``y`` explained by the linear fit.
    Values below 0 are clipped to 0 — negative R² means the fit is
    worse than the mean, which for the significance question is the
    same signal as "no linear structure" (i.e., 0).

    Paired with :func:`_linear_regression_slope` as the significance
    indicator for the observation-only trend fields (see
    [[recovery-classification-improvement]]). Prefer this over a
    Student-t p-value because the vault_health series is short (N=10)
    and non-independent; a proper p-value would require assumptions
    we can't validate, while R² is a defensible descriptive statistic
    that matches the pre-dispatch baseline analysis.
    """
    n = len(x)
    if n < 2 or len(y) != n:
        return 0.0
    mean_x = sum(x) / n
    mean_y = sum(y) / n
    ss_xx = sum((xi - mean_x) ** 2 for xi in x)
    ss_yy = sum((yi - mean_y) ** 2 for yi in y)
    if ss_xx == 0.0 or ss_yy == 0.0:
        return 0.0
    ss_xy = sum((xi - mean_x) * (yi - mean_y) for xi, yi in zip(x, y))
    slope = ss_xy / ss_xx
    intercept = mean_y - slope * mean_x
    ss_res = sum((yi - (slope * xi + intercept)) ** 2 for xi, yi in zip(x, y))
    r_squared = 1.0 - (ss_res / ss_yy)
    if r_squared < 0.0:
        return 0.0
    if r_squared > 1.0:
        return 1.0
    return r_squared


def _extract_recovery_tier1_ratio(event: dict[str, Any]) -> float | None:
    """Pull ``tier_1_ratio`` out of a vault_health event.

    Production events nest recovery fields under ``recovery_state``
    (per ``memory/EVENTS-SCHEMA.md §vault_health``). Older or
    test-synthesized events may inline the field at the top level;
    accept both shapes so the trend series survives event-format
    drift.
    """
    rs = event.get("recovery_state")
    if isinstance(rs, dict) and "tier_1_ratio" in rs:
        return rs.get("tier_1_ratio")
    return event.get("tier_1_ratio")


def _extract_recovery_debt_delta(event: dict[str, Any]) -> float | None:
    """Pull ``structural_debt_delta`` out of a vault_health event.

    See :func:`_extract_recovery_tier1_ratio` for shape rationale.
    """
    rs = event.get("recovery_state")
    if isinstance(rs, dict) and "structural_debt_delta" in rs:
        return rs.get("structural_debt_delta")
    return event.get("structural_debt_delta")


def _trend_over_last_events(
    events: list[dict[str, Any]],
    field_extractor: Any,
    n: int = _TREND_LOOKBACK_EVENTS,
) -> tuple[float | None, float | None]:
    """Slope + R² over the last ``n`` vault_health events for one field.

    ``field_extractor`` is a callable that receives a vault_health
    event dict and returns a ``float | int | None`` value. ``None``
    (missing or explicitly null — active_burst events carry
    ``tier_1_ratio: null``) causes the event to be skipped, matching
    the baseline analysis which excludes burst events from the trend
    window.

    Returns ``(slope, r_squared)``. Both are ``None`` if fewer than 3
    usable events are available — the slope of a 2-point line is
    trivially defined but carries no meaningful trend information, and
    R² is undefined for N<3.

    The ``x`` axis is the event's sequence index in the tail (0, 1,
    2, ...) — units are "per event," not "per day." At N=10 events and
    ~3 vault_health events per day, 1 unit ≈ 8 hours. The
    ``recovery-classification-improvement`` design note is explicit
    about this units convention.
    """
    values: list[float] = []
    for evt in events:
        if evt.get("type") != "vault_health":
            continue
        raw = field_extractor(evt)
        if raw is None:
            continue
        try:
            values.append(float(raw))
        except (TypeError, ValueError):
            continue
    # events.jsonl is oldest-first; take the last N usable values.
    tail = values[-n:]
    if len(tail) < 3:
        return None, None
    x_vals = [float(i) for i in range(len(tail))]
    slope = _linear_regression_slope(x_vals, tail)
    r_squared = _linear_regression_r_squared(x_vals, tail)
    return slope, r_squared


def _trend_over_last_events_by_date(
    events: list[dict[str, Any]],
    field_extractor: Callable[[dict[str, Any]], float | None],
    n_days: int = _TREND_LOOKBACK_EVENTS,
) -> tuple[float | None, float | None]:
    """Slope + R² over the last ``n_days`` daily means.

    Groups vault_health events by date, computes the mean of the
    extracted field per date, then computes OLS slope + R² over
    the daily means. This smooths intra-day rapid-fire event
    clusters (e.g. state-machine transitions or scan retries)
    that would otherwise dominate an event-indexed regression
    and yield noisy structural-debt trend signals.

    Returns ``(slope, r_squared)``. Both are ``None`` if fewer
    than 3 daily means are available. R² is ``0.0`` for the
    zero-variance case (all daily means identical).

    See ``[[research/2026-07-28-structural-debt-trend-daily-mean-aggregation]]``
    for the design rationale.
    """
    # Step 1: group by date
    daily: dict[str, list[float]] = {}
    for evt in events:
        if evt.get("type") != "vault_health":
            continue
        evt_date = evt.get("date")
        if not evt_date:
            continue
        raw = field_extractor(evt)
        if raw is None:
            continue
        try:
            daily.setdefault(evt_date, []).append(float(raw))
        except (TypeError, ValueError):
            continue

    # Step 2: compute daily means
    means: list[tuple[str, float]] = []
    for date in sorted(daily.keys()):
        vals = daily[date]
        means.append((date, sum(vals) / len(vals)))

    # Step 3: take last n_days
    means = means[-n_days:]

    # Step 4: OLS slope + R² over daily means
    if len(means) < 3:
        return None, None

    x = list(range(len(means)))  # 0, 1, 2, ...
    y = [m[1] for m in means]

    n = len(x)
    sum_x = sum(x)
    sum_y = sum(y)
    sum_xy = sum(xi * yi for xi, yi in zip(x, y))
    sum_x2 = sum(xi * xi for xi in x)

    denom = n * sum_x2 - sum_x * sum_x
    if denom == 0:
        return None, None

    slope = (n * sum_xy - sum_x * sum_y) / denom
    intercept = (sum_y - slope * sum_x) / n

    ss_res = sum((yi - slope * xi - intercept) ** 2 for xi, yi in zip(x, y))
    ss_tot = sum((yi - sum_y / n) ** 2 for yi in y)

    r_squared = 1.0 - ss_res / ss_tot if ss_tot != 0 else 0.0

    return slope, r_squared


def compute_recovery_state(
    vault_dir: Path,
    thoughts_dir: Path,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
    events_path: Path | None = None,
) -> dict[str, Any]:
    """Compute the full recovery_state sub-object for a vault_health event.

    The 14-day rolling window metric determines whether the thinking
    system is in recovery, stable, or deteriorating state after a
    research burst.

    **Signals:**
    1. Tier 1 ratio (% of 7-day-old research/ notes with ≥ 10 inbound links)
    2. Output rate slope (OLS slope of daily research note creation)
    3. Structural debt delta (change in orphan+broken over window)

    **Decision rules:**
    - 2+ green signals → ``recovering`` (can accept more work)
    - 2+ yellow signals → ``consolidating`` (self-correcting)
    - 2+ red signals   → ``deteriorating`` (trigger consolidation)

    **Burst detection:** If ``research_notes_last_night`` > 20 for
    2+ consecutive days in the events log, status is ``active_burst``.
    Events are deduplicated by date (one event per day counts). If
    14+ consecutive burst days are found, the window is capped at 14
    and the function falls through to recovery-state computation
    instead of returning ``active_burst``.

    Default when no burst is active and no window data available:
    ``{"status": "baseline", "window": "N/A"}``.

    **Observation-only trend fields:** ``tier_1_trend``,
    ``tier_1_trend_significance``, and ``structural_debt_trend`` are
    additive data-collection fields introduced by
    [[recovery-classification-improvement]]. They are computed from
    the last :data:`_TREND_LOOKBACK_EVENTS` vault_health events read
    from ``events.jsonl`` and do NOT influence the classification
    (``status`` or ``estimated_recovery_tier``). All three are
    ``None`` when insufficient history is available.
    """
    if window_start is None:
        window_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=14)
    if window_end is None:
        window_end = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)

    ws = window_start.replace(tzinfo=None)
    we = window_end.replace(tzinfo=None)

    # --- Check for active burst via events.jsonl ---
    if events_path and events_path.exists():
        events = _read_events_jsonl(events_path)
        last_night_counts: list[int] = []
        last_night_dates: list[str] = []
        seen_dates: set[str] = set()
        for evt in reversed(events):
            if evt.get("type") != "vault_health":
                continue
            rnl = evt.get("research_notes_last_night", 0)
            if isinstance(rnl, (int, float)) and rnl > 20:
                date = evt.get("date") or evt.get("ts", "")[:10]
                if date in seen_dates:
                    continue  # skip duplicate event for same day
                seen_dates.add(date)
                last_night_counts.append(int(rnl))
                last_night_dates.append(date)
            elif len(last_night_counts) > 0:
                date = evt.get("date") or evt.get("ts", "")[:10]
                if date not in seen_dates:
                    break  # new date, not a burst day — streak ends
                # else: non-burst event for a date already counted as burst; skip
        if len(last_night_dates) >= 14:
            # 14-day window cap reached — fall through to recovery computation.
            # last_night_dates is newest-first; cap keeps the 14 most recent.
            last_night_dates = last_night_dates[-14:]
            last_night_counts = last_night_counts[-14:]
        elif len(last_night_counts) >= 2:
            # last_night_dates is newest-first (we iterate reversed events),
            # so the oldest streak day — the burst start — is the last entry.
            # Trend fields still computed from prior (pre-burst) vault_health
            # events — they observe the recovery signal, not the burst itself.
            # Fields live under event['recovery_state'] in production events
            # (see EVENTS-SCHEMA.md §vault_health); older/test-shaped events
            # may inline them at the top level, so fall back accordingly.
            burst_t1_trend, burst_t1_sig = _trend_over_last_events(
                events, _extract_recovery_tier1_ratio
            )
            # ``burst_debt_r2`` gates the ``structural_debt_trend_actionable``
            # flag below. R² ≥ _STRUCTURAL_DEBT_TREND_R2_THRESHOLD (0.7) marks
            # the slope as signal; anything below is dominated by noise and
            # consumers should ignore the direction. This separates a real
            # trend from an artifact of 10-event window composition — see
            # [[research/2026-07-27-structural-debt-trend-actionability]] for
            # the 2026-07-26 spike (slope 6.27 at R²=0.57) that motivated it.
            burst_debt_trend, burst_debt_r2 = _trend_over_last_events_by_date(
                events, _extract_recovery_debt_delta
            )
            # Compute structural_debt_delta during burst using the same
            # logic as the non-burst path so the observation-only
            # structural_debt_trend field reflects actual vault health
            # movement during bursts (see
            # [[research/2026-07-21-structural-debt-trend-blind-spot-fix-design]]).
            # `events` is already loaded above; reuse it directly.
            debt_delta = 0
            debt_at_start_pre = None
            debt_at_start_in = None
            debt_at_end = None
            for evt in events:
                if evt.get("type") != "vault_health":
                    continue
                evt_date_str = evt.get("date")
                if not evt_date_str:
                    continue
                try:
                    evt_date = datetime.strptime(evt_date_str, "%Y-%m-%d")
                except ValueError:
                    continue
                evt_naive = evt_date.replace(hour=0, minute=0, second=0, microsecond=0)
                if evt_naive <= ws and (debt_at_start_pre is None or evt_date > debt_at_start_pre):
                    debt_at_start_pre = evt_date
                if evt_naive > ws and (debt_at_start_in is None or evt_date < debt_at_start_in):
                    debt_at_start_in = evt_date
                if debt_at_end is None or evt_date > debt_at_end:
                    debt_at_end = evt_date
            debt_at_start = debt_at_start_pre or debt_at_start_in
            if (
                debt_at_start is not None
                and debt_at_end is not None
                and debt_at_start != debt_at_end
            ):
                start_evt = next(
                    (e for e in events if e.get("date") == debt_at_start.strftime("%Y-%m-%d")),
                    None,
                )
                end_evt = next(
                    (e for e in events if e.get("date") == debt_at_end.strftime("%Y-%m-%d")),
                    None,
                )
                if start_evt and end_evt:
                    debt_delta = _event_structural_debt(end_evt) - _event_structural_debt(
                        start_evt
                    )
            return {
                "status": "active_burst",
                "tier_1_ratio": None,
                "output_rate_slope": None,
                "structural_debt_delta": debt_delta,
                "estimated_recovery_tier": "R0",
                "burst_start_date": last_night_dates[-1] if last_night_dates else None,
                "day_in_window": len(last_night_dates),
                "tier_1_trend": burst_t1_trend,
                "tier_1_trend_significance": burst_t1_sig,
                "structural_debt_trend": burst_debt_trend,
                "structural_debt_trend_actionable": (
                    burst_debt_r2 is not None
                    and burst_debt_r2 >= _STRUCTURAL_DEBT_TREND_R2_THRESHOLD
                ),
            }

    # --- Compute three signals ---
    # 1. Tier 1 ratio
    tier1 = count_tier1_ratio(vault_dir, notes_7d_cutoff=ws)
    tier1_ratio = tier1.get("ratio", 0.0)

    # 2. Output rate slope
    output = count_output_rate_slope(vault_dir, window_start=ws, window_end=we)
    slope = output.get("slope", 0.0)
    slope_total_notes = sum(output.get("counts", []) or [])
    # R² significance gate — mirrors the threshold convention used by
    # structural_debt_trend and tier_1_trend. If the slope's fit is noisy
    # (R² < 0.7), treat as zero rather than propagating a meaningless direction
    # into recovery classification.
    counts = output.get("counts", [])
    if len(counts) >= 3:
        x_vals = [float(i) for i in range(len(counts))]
        slope_r2 = _linear_regression_r_squared(x_vals, [float(c) for c in counts])
        if slope_r2 < _STRUCTURAL_DEBT_TREND_R2_THRESHOLD:
            slope = 0.0

    # 3. Structural debt delta
    debt_delta = 0
    debt_has_data = bool(events_path and events_path.exists())
    if events_path and events_path.exists():
        events = _read_events_jsonl(events_path)
        # Find vault_health events near window boundaries.
        # Start debt: most recent event at or before window_start, or
        #             oldest event inside the window if none precedes it.
        # End debt: most recent event overall.
        debt_at_start_pre = None
        debt_at_start_in = None
        debt_at_end = None
        for evt in events:
            if evt.get("type") != "vault_health":
                continue
            evt_date_str = evt.get("date")
            if not evt_date_str:
                continue
            try:
                evt_date = datetime.strptime(evt_date_str, "%Y-%m-%d")
            except ValueError:
                continue
            evt_naive = evt_date.replace(hour=0, minute=0, second=0, microsecond=0)
            # Pre-window candidate: most recent event <= window_start.
            if evt_naive <= ws and (debt_at_start_pre is None or evt_date > debt_at_start_pre):
                debt_at_start_pre = evt_date
            # In-window candidate: oldest event > window_start.
            if evt_naive > ws and (debt_at_start_in is None or evt_date < debt_at_start_in):
                debt_at_start_in = evt_date
            # End debt: most recent event overall.
            if debt_at_end is None or evt_date > debt_at_end:
                debt_at_end = evt_date
        debt_at_start = debt_at_start_pre or debt_at_start_in
        # Compute delta using the event dicts directly.
        # Need at least two distinct events (start ≠ end) for a meaningful delta.
        if (
            debt_at_start is not None
            and debt_at_end is not None
            and debt_at_start != debt_at_end
        ):
            start_evt = next(
                (e for e in events if e.get("date") == debt_at_start.strftime("%Y-%m-%d")),
                None,
            )
            end_evt = next(
                (e for e in events if e.get("date") == debt_at_end.strftime("%Y-%m-%d")),
                None,
            )
            if start_evt and end_evt:
                debt_delta = _event_structural_debt(end_evt) - _event_structural_debt(
                    start_evt
                )
        # Single event in/around window → can't compute a delta. debt_has_data
        # stays True (events.jsonl exists), but classifier treats delta=0 as
        # green which is fine here since we genuinely have no signal of decline.

    # --- Classify each signal ---
    def _tier1_color(ratio: float) -> str:
        if ratio >= 0.15:
            return "green"
        if ratio >= 0.05:
            return "yellow"
        return "red"

    def _slope_color(s: float, total_notes: int) -> str:
        # Positive slope = recovering (output declining from burst)
        # Negative slope = deteriorating (output accelerating)
        # Fewer than 3 notes total in the window → yellow (cautious unknown):
        # OLS over a series of zeros gives a small slope that the green band
        # would swallow, masking a genuine "no data" state.
        if total_notes < 3:
            return "yellow"
        if s <= 15:
            return "green"
        if s <= 25:
            return "yellow"
        return "red"

    def _debt_color(delta: int, has_data: bool) -> str:
        # No events.jsonl available → yellow (cautious unknown).
        if not has_data:
            return "yellow"
        if delta <= 5:
            return "green"
        if delta <= 20:
            return "yellow"
        return "red"

    colors = {
        "tier_1_ratio": _tier1_color(tier1_ratio),
        "output_rate_slope": _slope_color(slope, slope_total_notes),
        "structural_debt_delta": _debt_color(debt_delta, debt_has_data),
    }

    # --- Aggregate: 2+ green → recovering, 2+ yellow → consolidating,
    #    2+ red → deteriorating ---
    color_counts = defaultdict(int)
    for c in colors.values():
        color_counts[c] += 1

    if color_counts["green"] >= 2:
        status = "recovering"
    elif color_counts["yellow"] >= 2:
        status = "consolidating"
    elif color_counts["red"] >= 2:
        status = "deteriorating"
    else:
        # Mixed signals — default to consolidating (cautious).
        status = "consolidating"

    # --- Estimated recovery tier ---
    if status == "recovering":
        if tier1_ratio >= 0.25 and debt_delta <= 5 and slope <= 10:
            tier_label = "R5-R6"
        else:
            tier_label = "R3-R4"
    elif status == "consolidating":
        if tier1_ratio >= 0.05:
            tier_label = "R3-R4"
        else:
            tier_label = "R1-R2"
    elif status == "deteriorating":
        tier_label = "R0"
    else:
        tier_label = "N/A"

    # --- Observation-only trend fields ---
    # Compute directional trends over the last N vault_health events.
    # These are ADDITIVE data-collection fields (see
    # [[recovery-classification-improvement]]) — they do NOT influence
    # the classification decisions above. Empty/no-history →
    # (None, None, None). Reads events.jsonl fresh; classification
    # path may not have loaded events (no events_path passed).
    tier1_trend: float | None = None
    tier1_trend_sig: float | None = None
    debt_trend: float | None = None
    debt_r2: float | None = None
    if events_path and events_path.exists():
        trend_events = _read_events_jsonl(events_path)
        tier1_trend, tier1_trend_sig = _trend_over_last_events(
            trend_events, _extract_recovery_tier1_ratio
        )
        debt_trend, debt_r2 = _trend_over_last_events_by_date(
            trend_events, _extract_recovery_debt_delta
        )

    return {
        "status": status,
        "tier_1_ratio": tier1_ratio,
        "output_rate_slope": slope,
        "structural_debt_delta": debt_delta,
        "estimated_recovery_tier": tier_label,
        "burst_start_date": None,
        "day_in_window": None,
        "tier_1_trend": tier1_trend,
        "tier_1_trend_significance": tier1_trend_sig,
        "structural_debt_trend": debt_trend,
        "structural_debt_trend_actionable": (
            debt_r2 is not None
            and debt_r2 >= _STRUCTURAL_DEBT_TREND_R2_THRESHOLD
        ),
    }


# ---------------------------------------------------------------------------
# count_wakes_by_stage

# Filename formats accepted, in order of preference.
# 1. ``HHMMSS-wake.md``
# 2. ``YYYYMMDD-HHMMSS-wake.md``
# 3. ``YYYYMMDDHHMMSS-wake.md``
_WAKE_FILENAME_FORMATS: list[re.Pattern[str]] = [
    re.compile(r"^(?P<H>\d{2})(?P<M>\d{2})(?P<S>\d{2})-wake\.md$"),
    re.compile(
        r"^(?P<Y>\d{4})(?P<MO>\d{2})(?P<D>\d{2})-"
        r"(?P<H>\d{2})(?P<M>\d{2})(?P<S>\d{2})-wake\.md$"
    ),
    re.compile(
        r"^(?P<Y>\d{4})(?P<MO>\d{2})(?P<D>\d{2})"
        r"(?P<H>\d{2})(?P<M>\d{2})(?P<S>\d{2})-wake\.md$"
    ),
]


def _parse_wake_filename(name: str, dir_date: datetime | None) -> datetime | None:
    """Parse a wake-file name; return a naive ``datetime`` or ``None``.

    The HHMMSS-only format takes its date from the parent directory.
    The longer formats embed their own date and ignore the directory
    date.
    """
    for idx, pat in enumerate(_WAKE_FILENAME_FORMATS):
        m = pat.match(name)
        if not m:
            continue
        gd = m.groupdict()
        try:
            if idx == 0:
                if dir_date is None:
                    return None
                return dir_date.replace(
                    hour=int(gd["H"]),
                    minute=int(gd["M"]),
                    second=int(gd["S"]),
                    microsecond=0,
                )
            return datetime(
                year=int(gd["Y"]),
                month=int(gd["MO"]),
                day=int(gd["D"]),
                hour=int(gd["H"]),
                minute=int(gd["M"]),
                second=int(gd["S"]),
            )
        except ValueError:
            return None
    return None


def _parse_wake_ts_eastern(name: str, dir_date: datetime | None) -> datetime | None:
    """Parse wake filename to naive Eastern-time datetime.

    Wake files are written by thinking's prelude template with UTC date
    and UTC HHMMSS components (see ``alice_thinking/prompts/prelude.md``
    which dictates ``date -u +%Y-%m-%d`` and ``date -u +%H%M%S``). Metric
    windows are computed in Eastern via :func:`_morning_window` (which
    reads :func:`_local_now`, itself ``datetime.now(_EASTERN)``).
    Comparing the raw parsed UTC timestamp against the Eastern window
    bounds treats both as naive and does not apply the offset — a wake
    at ``10:06 UTC`` (``06:06 EDT``, inside the 23:00-07:00 Eastern
    sleep window) fails ``10:06 < 07:00`` and is silently excluded.

    This helper closes that gap: parse the filename as naive UTC,
    localize to UTC, convert to Eastern, then strip tzinfo to match the
    naive-Eastern contract the callers already use for window bounds.
    """
    ts_utc = _parse_wake_filename(name, dir_date)
    if ts_utc is None:
        return None
    return (
        ts_utc.replace(tzinfo=timezone.utc)
        .astimezone(_EASTERN)
        .replace(tzinfo=None)
    )


def _intersecting_date_dirs(
    thoughts_dir: Path, window_start: datetime, window_end: datetime
) -> list[Path]:
    """Subdirectories of ``thoughts_dir`` whose date intersects the window.

    Date dir names are ``YYYY-MM-DD``. A date dir D intersects the
    window if D's [00:00, 24:00) span overlaps [window_start,
    window_end). We over-include rather than under-include — a wake
    inside the window is dropped if its parsed timestamp falls outside
    the window anyway.
    """
    if not thoughts_dir.exists():
        return []
    out: list[Path] = []
    for child in sorted(thoughts_dir.iterdir()):
        if not child.is_dir():
            continue
        try:
            dir_date = datetime.strptime(child.name, "%Y-%m-%d")
        except ValueError:
            continue
        dir_start = dir_date
        dir_end = dir_date.replace(hour=23, minute=59, second=59)
        # Intersection check on naive datetimes (window_*'s tz is
        # whatever the caller used — we compare like-for-like).
        if dir_end < _strip_tz(window_start):
            continue
        if dir_start > _strip_tz(window_end):
            continue
        out.append(child)
    return out


def _strip_tz(dt: datetime) -> datetime:
    return dt.replace(tzinfo=None) if dt.tzinfo is not None else dt


def _read_stage(path: Path) -> str | None:
    text = _read_text(path)
    fm, _body = split_frontmatter(text)
    stage = fm.get("stage")
    if isinstance(stage, str):
        s = stage.strip().upper()
        # Production wake frontmatter uses ``sleep_b``/``sleep_c``/
        # ``sleep_d``; older tests/fixtures use the bare ``B``/``C``/
        # ``D``. Accept both so the metric reflects reality.
        if s.startswith("SLEEP_"):
            s = s[len("SLEEP_"):]
        if s in {"B", "C", "D"}:
            return s
    return None


def count_wakes_by_stage(
    thoughts_dir: Path, window_start: datetime, window_end: datetime
) -> dict[str, int | None]:
    """Count wake files whose parsed start time falls in the window,
    bucketed by stage frontmatter.

    The window is half-open: ``[window_start, window_end)``. The
    function scans every date subdirectory whose calendar date
    intersects the window — this is the bug fix for wakes that landed
    in tomorrow's dir after midnight.

    **Single-mode guard:** If the window contains wake files but NONE
    of them carry a ``stage:`` frontmatter (i.e. all are active-mode
    after Phase 5), return ``{"stage_b": None, "stage_c": None,
    "stage_d": None}`` instead of zeros. Downstream consumers
    (``compute_stage_d_drought``, low-wake-count detector) treat
    ``None`` as "metric not applicable" and skip the check.

    Returns ``int | None`` per value; ``None`` signals single-mode
    thinking where sleep-stage buckets are N/A.
    """
    counts = {"stage_b": 0, "stage_c": 0, "stage_d": 0}
    wakes_with_stage = 0
    wakes_in_window = 0
    ws = _strip_tz(window_start)
    we = _strip_tz(window_end)
    for date_dir in _intersecting_date_dirs(thoughts_dir, ws, we):
        try:
            dir_date = datetime.strptime(date_dir.name, "%Y-%m-%d")
        except ValueError:
            continue
        for md in sorted(date_dir.glob("*.md")):
            ts = _parse_wake_ts_eastern(md.name, dir_date)
            if ts is None:
                continue
            if not (ws <= ts < we):
                continue
            wakes_in_window += 1
            stage = _read_stage(md)
            if stage is None:
                continue
            counts[f"stage_{stage.lower()}"] += 1
            wakes_with_stage += 1
    # Single-mode guard: wakes exist but none have stage frontmatter.
    # This happens when thinking is always ``mode: active`` (Phase 5+).
    # Return nulls so downstream knows the metric is N/A, not zero.
    if wakes_in_window > 0 and wakes_with_stage == 0:
        return {"stage_b": None, "stage_c": None, "stage_d": None}
    return counts


# ---------------------------------------------------------------------------
# Stage C candidates: bloated notes + stale dailies
# Previously computed inline in the wake template via `find | wc -l` bash.
# Moved into Python so the morning vault scan collapses to a single command
# (the manual JSON-assembly step kept dropping fields).
#
# 2026-07-24: atomization-candidate filter tightened to the ARS criteria
# (line_count > 300 AND heading_count > 25 AND structural_inbound <= 2 AND
# created > 7 days ago). See the ``[[2026-07-22-improved-atomization-criteria]]``
# design note — the previous 250-line-only heuristic produced ~62 candidates
# against the live vault when only ~1 was a genuine atomization target
# (false-positive rate confirmed 100% against the 4 verified D-3 samples).
# When ``index_db_path`` is not supplied the function falls back to a
# conservative line+heading check so unit tests and non-indexed callers
# still get a stable answer.
# ---------------------------------------------------------------------------


# H2 heading pattern used by the atomization filter. Matches ``## `` at the
# start of a line but NOT ``### `` or deeper — subsections don't count
# toward topic-sprawl signal.
_H2_HEADING_RE = re.compile(r"^##\s+\S", re.MULTILINE)

# ARS filter tunables. Named constants (not magic numbers) so the design
# note ↔ code correspondence is auditable.
_ARS_MIN_HEADINGS = 25
_ARS_MAX_STRUCTURAL_INBOUND = 2
_ARS_MIN_AGE_DAYS = 7


def _count_structural_inbound(slug: str, index_db_path: Path) -> int:
    """Return the count of structural inbound links to ``slug``.

    Queries the ``links`` table of the cortex-index DB for rows where
    ``target_slug = ? AND is_structural = 1``. Returns 0 on any error
    (missing table, corrupt DB, missing file) so a broken index degrades
    to "conservative: don't filter" rather than crashing the scan.

    Because ``count_stage_c_candidates`` doesn't know which of the two
    slug forms (bare stem vs. qualified ``<parent>/<stem>``) the indexer
    used for a given note (see ``indexer.build_index.slug_for``), the
    caller may pass a bare stem and this helper will match either form
    that reduces to the same file. Callers that already know the exact
    slug can pass it directly; the ``OR`` clause is safe either way.
    """
    if not index_db_path.exists():
        return 0
    try:
        conn = sqlite3.connect(str(index_db_path))
    except sqlite3.Error:
        return 0
    try:
        # Match either the exact slug OR any qualified form ending in
        # ``/<slug>`` — covers the rare stem-collision case where the
        # indexer qualified the note as ``<parent>/<stem>``.
        row = conn.execute(
            "SELECT COUNT(*) FROM links "
            "WHERE (target_slug = ? OR target_slug LIKE ?) "
            "AND is_structural = 1",
            (slug, f"%/{slug}"),
        ).fetchone()
    except sqlite3.Error:
        # Missing ``links`` table on a freshly-built or partial index.
        return 0
    finally:
        conn.close()
    if row is None:
        return 0
    return int(row[0])


def _parse_created_date_frontmatter(md_path: Path) -> datetime | None:
    """Extract the ``created:`` frontmatter field from ``md_path``.

    Returns a naive midnight-of-day ``datetime`` when parseable, ``None``
    otherwise. Malformed frontmatter, missing ``created:``, or an
    unreadable file all yield ``None`` — callers should treat unknown
    ages as "cannot age → exclude" (see ARS filter below).
    """
    try:
        text = md_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    try:
        fm, _body = split_frontmatter(text)
    except Exception:  # noqa: BLE001 — best-effort frontmatter parse
        return None
    if not isinstance(fm, dict):
        return None
    return _parse_created_date(fm.get("created"))


def _count_h2_headings(text: str) -> int:
    """Count ``## `` (H2) headings in ``text``. ``### `` and deeper skip."""
    return len(_H2_HEADING_RE.findall(text))


def _slug_for_path(md: Path, vault_dir: Path) -> str:
    """Best-effort slug for ``md`` relative to ``vault_dir``.

    Mirrors ``indexer.build_index.slug_for``'s common case: bare stem.
    Stem collisions across the vault are rare enough that
    ``_count_structural_inbound`` covers them separately with an
    ``OR target_slug LIKE '%/<stem>'`` clause; passing the bare stem
    here is correct for both the collision and non-collision paths.
    """
    del vault_dir  # kept in the signature for future qualified-slug logic
    return md.stem


def count_stage_c_candidates(
    vault_dir: Path,
    bloated_min_lines: int = 300,
    stale_days: int = 90,
    today: datetime | None = None,
    index_db_path: Path | None = None,
) -> dict[str, int]:
    """Stage C workload snapshot.

    - ``bloated_notes``: vault ``.md`` files that pass the atomization
      filter. When ``index_db_path`` is supplied and exists, the full
      ARS criteria apply (line_count > ``bloated_min_lines`` AND
      H2-heading count > 25 AND structural_inbound <= 2 AND
      created > 7 days ago). When it isn't supplied, a conservative
      line+heading check runs (line_count > ``bloated_min_lines`` AND
      H2-heading count > 25) — the ARS gates that depend on the index
      are skipped so unit tests and non-indexed callers still get a
      stable answer. Notes without a parseable ``created:`` field are
      excluded from the ARS path (can't age → don't flag).
    - ``stale_dailies``: dailies whose filename date is older than
      ``stale_days``. Archive-eligible.
    - ``total``: sum.

    ``dailies/``, ``archive/``, and vault-scaffolding files
    (``index.md``, ``README.md``, ``unresolved.md``) are always
    excluded from the atomization scan.
    """
    use_ars = index_db_path is not None and index_db_path.exists()

    if today is None:
        today_dt = datetime.now().replace(
            hour=0, minute=0, second=0, microsecond=0
        )
    else:
        today_dt = today.replace(hour=0, minute=0, second=0, microsecond=0)
    age_cutoff = today_dt - timedelta(days=_ARS_MIN_AGE_DAYS)

    bloated = 0
    if vault_dir.exists():
        for md in vault_dir.rglob("*.md"):
            rel_parts = md.relative_to(vault_dir).parts
            # Intentionally narrower than NON_KNOWLEDGE_FOLDERS: this is a
            # bloat / atomization-candidate scan, not a knowledge-orphan scan.
            # gh-state / experiments / thinking-replies can still legitimately
            # be bloat targets worth flagging (a fat auto-generated dump or a
            # runaway experiment log is a real atomization signal), so they
            # are intentionally NOT excluded here.
            if rel_parts and rel_parts[0] in {"dailies", "archive"}:
                continue
            if md.name in EXCLUDED_NAMES:
                continue
            try:
                text = md.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            line_count = text.count("\n") + (
                0 if text.endswith("\n") or not text else 1
            )
            if line_count <= bloated_min_lines:
                continue
            heading_count = _count_h2_headings(text)
            if heading_count <= _ARS_MIN_HEADINGS:
                continue
            if use_ars:
                # Full ARS: also require low structural inbound AND age gate.
                slug = _slug_for_path(md, vault_dir)
                inbound = _count_structural_inbound(slug, index_db_path)
                if inbound > _ARS_MAX_STRUCTURAL_INBOUND:
                    continue
                # ``_parse_created_date_frontmatter`` re-reads the file; the
                # extra IO is fine because we only reach this branch for the
                # small set of notes past the line+heading gates.
                created = _parse_created_date_frontmatter(md)
                if created is None:
                    # Can't age the note — be conservative, don't flag.
                    continue
                if created > age_cutoff:
                    # created > cutoff means the note is younger than the
                    # ``_ARS_MIN_AGE_DAYS`` window — recent enough that a
                    # low inbound count could just mean "hasn't accumulated
                    # links yet", not "genuine topic sprawl".
                    continue
            bloated += 1

    cutoff = today_dt - timedelta(days=stale_days)
    cutoff_str = cutoff.strftime("%Y-%m-%d")

    stale = 0
    dailies_dir = vault_dir / "dailies"
    if dailies_dir.exists():
        for md in dailies_dir.glob("*.md"):
            stem = md.stem
            # Filename date: dailies are named YYYY-MM-DD.md.
            # Lexicographic compare works because of ISO format.
            if len(stem) >= 10 and stem[:10] < cutoff_str:
                stale += 1

    return {"bloated_notes": bloated, "stale_dailies": stale, "total": bloated + stale}


# ---------------------------------------------------------------------------
# research_notes_last_night: research/ notes whose `created:` frontmatter
# date equals yesterday. (mtime-based variants drift when notes are touched.)
# ---------------------------------------------------------------------------


def _parse_created_date(raw: Any) -> datetime | None:
    """Best-effort parser for the ``created:`` frontmatter field.

    Accepts ``YYYY-MM-DD``, ``YYYY-MM-DD HH:MM TZ``, or a ``datetime``
    object already parsed by the YAML loader. Returns a naive datetime
    at midnight on the created day, or ``None`` if unparseable.
    """
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
    s = str(raw).strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M %Z", "%Y-%m-%d %H:%M %z", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s, fmt)
        except ValueError:
            continue
        return dt.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
    # Last resort: take first 10 chars and try ISO.
    if len(s) >= 10:
        try:
            dt = datetime.strptime(s[:10], "%Y-%m-%d")
        except ValueError:
            return None
        return dt
    return None


def count_research_notes_created_on(vault_dir: Path, day: datetime) -> int:
    """Count research/ notes whose `created:` frontmatter equals ``day``."""
    research_dir = vault_dir / "research"
    if not research_dir.exists():
        return 0
    target = day.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
    count = 0
    for md in research_dir.rglob("*.md"):
        if md.name in EXCLUDED_NAMES:
            continue
        text = _read_text(md)
        fm, _body = split_frontmatter(text)
        created = _parse_created_date(fm.get("created"))
        if created is not None and created == target:
            count += 1
    return count


# ---------------------------------------------------------------------------
# Surface counts (written / handled)
# ---------------------------------------------------------------------------


def count_surfaces_in_window(
    surface_dir: Path,
    window_start: datetime,
    window_end: datetime,
) -> int:
    """Count files under ``surface_dir`` (non-recursive into ``.handled``)
    with mtime in ``[window_start, window_end)``.

    Surface dir layout: ``inner/surface/<date>/<file>.md`` plus the
    ``.handled/`` archive. We scan every ``YYYY-MM-DD`` date dir whose
    name could plausibly contain a file in the window, and filter by
    mtime.
    """
    if not surface_dir.exists():
        return 0
    ws_ts = _strip_tz(window_start).timestamp()
    we_ts = _strip_tz(window_end).timestamp()
    count = 0
    for child in surface_dir.iterdir():
        if not child.is_dir():
            continue
        # Skip the .handled archive and any other dotfile dirs.
        if child.name.startswith("."):
            continue
        # Only YYYY-MM-DD date dirs are valid sources.
        try:
            datetime.strptime(child.name, "%Y-%m-%d")
        except ValueError:
            continue
        for f in child.rglob("*"):
            if not f.is_file():
                continue
            try:
                mtime = f.stat().st_mtime
            except OSError:
                continue
            if ws_ts <= mtime < we_ts:
                count += 1
    return count


def count_surfaces_handled_today(surface_dir: Path, today: datetime) -> int:
    """Count files in ``surface_dir/.handled/<today>/``."""
    handled = surface_dir / ".handled" / today.strftime("%Y-%m-%d")
    if not handled.exists():
        return 0
    return sum(1 for f in handled.rglob("*") if f.is_file())


# ---------------------------------------------------------------------------
# Productive wakes last night
# A wake file is "productive" when its frontmatter has did_work: true.
# Filename-based timestamp puts the file in the [23:00, 07:00) window;
# we reuse the wake-filename parser from count_wakes_by_stage.
# ---------------------------------------------------------------------------


def _read_did_work(path: Path) -> bool:
    text = _read_text(path)
    fm, _body = split_frontmatter(text)
    val = fm.get("did_work")
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in {"true", "yes", "1"}
    return False


# Retained for backward compat; build_vault_health_event no longer calls this.
def count_productive_wakes(
    thoughts_dir: Path, window_start: datetime, window_end: datetime
) -> int:
    """Count wake files in the window whose frontmatter has ``did_work: true``."""
    if not thoughts_dir.exists():
        return 0
    ws = _strip_tz(window_start)
    we = _strip_tz(window_end)
    count = 0
    for date_dir in _intersecting_date_dirs(thoughts_dir, ws, we):
        try:
            dir_date = datetime.strptime(date_dir.name, "%Y-%m-%d")
        except ValueError:
            continue
        for md in date_dir.glob("*.md"):
            ts = _parse_wake_ts_eastern(md.name, dir_date)
            if ts is None:
                continue
            if not (ws <= ts < we):
                continue
            if _read_did_work(md):
                count += 1
    return count


def count_all_wakes_in_window(
    thoughts_dir: Path, window_start: datetime, window_end: datetime
) -> int:
    """Count every wake file whose parsed start time falls in the window.

    Same scanning logic as :func:`count_productive_wakes` but without the
    ``did_work`` filter — useful for "how many wakes fired last night"
    regardless of whether each wake produced work.
    """
    if not thoughts_dir.exists():
        return 0
    ws = _strip_tz(window_start)
    we = _strip_tz(window_end)
    count = 0
    for date_dir in _intersecting_date_dirs(thoughts_dir, ws, we):
        try:
            dir_date = datetime.strptime(date_dir.name, "%Y-%m-%d")
        except ValueError:
            continue
        for md in date_dir.glob("*.md"):
            ts = _parse_wake_ts_eastern(md.name, dir_date)
            if ts is None:
                continue
            if not (ws <= ts < we):
                continue
            count += 1
    return count


# ---------------------------------------------------------------------------
# Event-stream helpers: dedup + atomic append
# ---------------------------------------------------------------------------


def vault_health_event_exists_for_date(events_path: Path, date_str: str) -> bool:
    """True iff ``events.jsonl`` already has a ``vault_health`` event whose
    ``date`` field equals ``date_str``."""
    if not events_path.exists():
        return False
    try:
        with events_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    evt = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if evt.get("type") == "vault_health" and evt.get("date") == date_str:
                    return True
    except OSError:
        return False
    return False


def _append_event(events_path: Path, event: dict[str, Any]) -> None:
    """Append ``event`` as a single JSON line. Creates parent dir if needed."""
    events_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(event)
    with events_path.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def _read_last_vault_health_event(events_path: Path) -> dict[str, Any] | None:
    """Return the most recent ``vault_health`` event dict, or ``None``.

    Reads ``events.jsonl`` end-to-end and returns the last line whose
    ``type`` is ``"vault_health"``. Malformed / non-JSON lines are
    silently skipped. Missing file or ``OSError`` returns ``None``.

    Shared by both:
      - ``_last_event_has_same_state`` — for rapid-fire dedup.
      - ``_check_decay_coverage_spike`` — for spike-warning attachment
        (task-0611, ``cortex-memory/research/
        2026-07-29-decay-coverage-spike-warning-implementation.md``).

    Consolidating the read into one helper means ``main()`` can call it
    once per cycle and thread the result into both consumers, avoiding
    a second full-file scan.
    """
    if not events_path.exists():
        return None
    try:
        with events_path.open("r", encoding="utf-8") as fh:
            last = None
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    evt = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if evt.get("type") == "vault_health":
                    last = evt
            return last
    except OSError:
        return None


def _last_event_has_same_state(
    events_path: Path,
    new_event: dict,
    today_str: str,
    *,
    last_event: dict[str, Any] | None = None,
) -> bool:
    """True if the last vault_health event is same-day *and* identical state.

    Guards against rapid-fire invocations (same wake thread, concurrent
    calls) that produce identical structural health snapshots.  The
    date-based ``check_existing`` only catches same-day events; it misses
    rapid-fire clusters where the vault state hasn't changed between
    scans.

    Precondition — same-day only: the suppression fires ONLY when the
    last event's ``date`` field equals ``today_str``.  Rapid-fire dedup
    is a *same-scan-cluster* concern; state that happens to match an
    event from a prior day is not a duplicate — it's a fresh daily
    snapshot that must be recorded so downstream slope / drought /
    stage-D counters see a real event for today.  Without this check a
    day whose structural state is unchanged from yesterday would be
    silently skipped, corrupting date-indexed metrics.

    Compares three core state fields:
      - orphan_notes          — structural isolation count
      - broken_wikilinks      — link integrity count
      - structural_debt_delta — net debt change (inside recovery_state)

    ``last_event`` is an optional pre-read record — supplied by callers
    that already loaded the last vault_health event via
    ``_read_last_vault_health_event`` — so this function can skip its own
    file scan. When ``None``, the function reads the file itself
    (backwards-compatible with existing callers and tests).

    See: 2026-07-28-intraday-rapid-fire-cluster-impact (29.8 % slope
    distortion from 11 same-state events across 6 clusters).
    """
    if last_event is None:
        last = _read_last_vault_health_event(events_path)
    else:
        last = last_event
    if last is None:
        return False
    # Same-day precondition: dedup applies only to today's cluster.
    # A same-state match against a prior-day event is a fresh daily
    # snapshot, not a duplicate — record it.
    if last.get("date") != today_str:
        return False
    new_rs = new_event.get("recovery_state", {})
    old_rs = last.get("recovery_state", {})
    return (
        last.get("orphan_notes") == new_event.get("orphan_notes")
        and last.get("broken_wikilinks") == new_event.get("broken_wikilinks")
        and old_rs.get("structural_debt_delta") == new_rs.get("structural_debt_delta")
    )


def _check_decay_coverage_spike(
    last_event: dict[str, Any] | None,
    new_event: dict[str, Any],
    threshold_pct_points: float = 5.0,
) -> dict[str, Any] | None:
    """Return a warning dict if ``decay_coverage_pct`` spiked ≥ threshold.

    ``decay_coverage_pct`` — the percentage of the decayed pool touched
    within the 14-day access window — is emitted inside the
    ``decay_coverage`` sub-dict of every ``vault_health`` event. It is
    known to be noisy: a small window-position shift can cause a large
    swing (e.g. 4.51 % → 17.93 % on 2026-07-29 from a 2 h 40 min window
    boundary drift; see ``cortex-memory/research/
    2026-07-29-decay-coverage-spike-analysis.md``).

    When the absolute point-difference between the previous and new
    events' ``decay_coverage_pct`` values crosses ``threshold_pct_points``
    (default 5.0 — chosen to catch the 13.42 pt historical spike while
    ignoring the ±1–2 pt day-to-day noise; empirically ~6.7 % of adjacent
    event pairs trip this bar), return a warning dict so downstream
    consumers (active-ideas task generator, dashboards) can treat the
    metric as suspect. Otherwise return ``None``.

    Returns ``None`` (never raises) when:
      - ``last_event`` is ``None`` (first-ever vault_health event),
      - either side lacks a ``decay_coverage.decay_coverage_pct`` field.

    The warning does not suppress or otherwise alter the event; it is
    attached as an additive ``decay_coverage_warning`` field by
    ``main()``. See ``cortex-memory/research/
    2026-07-29-decay-coverage-spike-warning-implementation.md`` for the
    full design.
    """
    if last_event is None:
        return None
    new_dc = new_event.get("decay_coverage") or {}
    old_dc = last_event.get("decay_coverage") or {}
    new_pct = new_dc.get("decay_coverage_pct")
    old_pct = old_dc.get("decay_coverage_pct")
    if new_pct is None or old_pct is None:
        return None
    try:
        delta = abs(float(new_pct) - float(old_pct))
    except (TypeError, ValueError):
        return None
    if delta < threshold_pct_points:
        return None
    direction = "up" if new_pct > old_pct else "down"
    structural_pct = new_dc.get("decay_coverage_structural_pct")
    return {
        "decay_coverage_pct_spike": True,
        "spike_direction": direction,
        "old_pct": old_pct,
        "new_pct": new_pct,
        "delta_pct_points": round(delta, 2),
        "note": (
            f"decay_coverage_pct changed {delta:.1f}pts "
            f"({old_pct}% → {new_pct}%) — likely window-position artifact. "
            f"Use decay_coverage_structural_pct ({structural_pct}%) "
            f"as the primary health indicator."
        ),
    }


# ---------------------------------------------------------------------------
# Cross-process serialization for the events.jsonl write path.
#
# Replaces the previous ``fcntl.flock`` guard, which failed to prevent
# the vault_health duplicate-entry regression documented in
# ``cortex-memory/research/2026-07-28-vault-health-duplicate-entry-bug.md``
# (cluster size 2 → 5 duplicates over 15 days, all inside single
# 3-minute windows). ``flock(LOCK_EX)`` is recursive per open file
# description on Linux: if the same process (or a subprocess sharing
# fd state) re-enters the critical section, it re-acquires the lock
# instantly instead of blocking, so check-existing + append can
# happen against a partially-flushed events.jsonl and both writers
# see ``vault_health_event_exists_for_date == False``.
#
# ``os.mkdir`` is atomic on every POSIX filesystem and is NOT
# recursive — a second ``mkdir`` on the same path raises
# ``FileExistsError`` regardless of the caller. That gives us a
# true mutex across every invoker, including thread + subprocess
# fan-outs from the same parent.
# ---------------------------------------------------------------------------


# Module-level constants so tests can monkeypatch a shorter timeout to
# exercise the fallback path without waiting 30 real seconds.
_LOCK_ACQUIRE_TIMEOUT_SECONDS = 30.0
_LOCK_POLL_INTERVAL_SECONDS = 0.1
_LOCK_STALE_SECONDS = 300.0  # 5 minutes — beyond any real critical section


def _acquire_events_lock(lock_dir: str) -> bool:
    """Acquire ``lock_dir`` atomically via ``os.mkdir``.

    Returns True on success. Returns False if the lock cannot be
    acquired within ``_LOCK_ACQUIRE_TIMEOUT_SECONDS``; callers must
    treat this as "someone is stuck holding the lock" and skip the
    write rather than proceed unlocked (which would reintroduce the
    duplicate-entry race).

    Includes a stale-lock recovery hop: if the lock dir's mtime is
    older than ``_LOCK_STALE_SECONDS`` (default 5 minutes), we assume
    the previous holder crashed mid-critical-section, log a warning,
    ``rmdir`` the stale lock, and try once more. The retry is bounded
    (a single attempt) so a legitimately-held lock cannot be stolen
    just because the caller thought it was stale.
    """
    deadline = time.monotonic() + _LOCK_ACQUIRE_TIMEOUT_SECONDS
    stale_retry_done = False
    while True:
        try:
            os.mkdir(lock_dir)
            return True
        except FileExistsError:
            if not stale_retry_done:
                try:
                    lock_age = time.time() - os.stat(lock_dir).st_mtime
                except FileNotFoundError:
                    # Holder released between our mkdir and stat — loop.
                    continue
                if lock_age > _LOCK_STALE_SECONDS:
                    sys.stderr.write(
                        f"vault_health: stale lock at {lock_dir} "
                        f"(age {lock_age:.0f}s > {_LOCK_STALE_SECONDS:.0f}s) "
                        f"— cleaning up and retrying once\n"
                    )
                    try:
                        os.rmdir(lock_dir)
                    except (FileNotFoundError, OSError):
                        # Another cleaner won the race; that's fine —
                        # try mkdir again next iteration.
                        pass
                    stale_retry_done = True
                    continue
            if time.monotonic() >= deadline:
                return False
            time.sleep(_LOCK_POLL_INTERVAL_SECONDS)


def _release_events_lock(lock_dir: str) -> None:
    """Best-effort ``rmdir`` — never raises. Used inside ``finally``.

    A missing lock dir means the stale-lock cleanup already removed it,
    or the process is unwinding after a partial acquire. Neither is a
    programming error worth propagating out of the ``finally`` block.
    """
    try:
        os.rmdir(lock_dir)
    except (FileNotFoundError, OSError):
        pass


# ---------------------------------------------------------------------------
# Local-time helpers for the morning window
# ---------------------------------------------------------------------------


# ``America/New_York`` resolves to EDT or EST depending on the calendar
# date — zoneinfo handles DST without us tracking the schedule. Used by
# ``_local_now`` and ``_sleep_window_closed`` so the wall-clock semantics
# are correct regardless of the container's system timezone (the alice
# container runs in UTC; the sleep schedule is Eastern).
_EASTERN = ZoneInfo("America/New_York")


def _local_now() -> datetime:
    """Naive Eastern wall-clock datetime.

    The morning scan owns Eastern semantics (sleep window 23:00→07:00
    Eastern), and the alice container runs in UTC — so a bare
    ``datetime.now()`` would read the UTC wall clock and silently
    mis-align every comparison against the ``today_07`` boundary by 4–5
    hours. Constructing through ``zoneinfo`` gives us the Eastern wall
    clock regardless of the container's system timezone, then stripping
    ``tzinfo`` preserves the naive-datetime contract every downstream
    caller (``_morning_window``, ``count_*_in_window``) already expects.
    """
    return datetime.now(_EASTERN).replace(tzinfo=None)


def _morning_window(now: datetime | None = None) -> tuple[datetime, datetime, datetime]:
    """Return ``(yesterday_23, today_07, today_midnight)`` as naive datetimes.

    The wake scan window is yesterday 23:00 through today 07:00. Both
    endpoints are needed for surface counts and productive-wake counts.
    """
    if now is None:
        now = _local_now()
    today_midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday_23 = today_midnight - timedelta(hours=1)
    today_07 = today_midnight + timedelta(hours=7)
    return yesterday_23, today_07, today_midnight


def _sleep_window_closed(scan_dt: datetime) -> bool:
    """Return True iff ``scan_dt``'s wall time in America/New_York is >= 07:00.

    The overnight sleep window runs 23:00 → 07:00 Eastern. A vault_health
    scan that fires inside that window sees a *partial* wake distribution
    — Stage D wakes cluster 00:27–02:20 Eastern, so an early-morning scan
    at, say, 00:14 reports ``stage_d: 0`` even though six Stage D wakes
    are queued for later in the night. The downstream thinker prompt
    treats ``stage_d == 0`` as evidence of a Stage D drought and raises
    ``stage_d_drought: true`` on the event; firing that flag against
    partial-window data produces a false positive every night.

    This helper is the single source of truth for "is it safe to draw
    drought conclusions from the wake distribution yet?". The check is
    explicitly timezone-aware (the alice container runs in UTC; the
    sleep schedule is Eastern) and DST-correct.

    ``scan_dt`` may be naive (interpreted as Eastern wall-clock — this
    matches the ``_local_now()`` contract and the legacy ``_morning_window``
    semantics, both of which represent time in Eastern naive form) or
    timezone-aware (converted to Eastern explicitly).

    Originally surfaced 2026-05-08, re-surfaced 2026-06-04 and 2026-06-05.
    """
    if scan_dt.tzinfo is None:
        # Naive: caller has already committed to Eastern wall-clock
        # semantics (see ``_local_now``). Attach the zone without
        # shifting the clock so ``.hour`` reads the Eastern hour.
        eastern = scan_dt.replace(tzinfo=_EASTERN)
    else:
        eastern = scan_dt.astimezone(_EASTERN)
    return eastern.hour >= 7


# ---------------------------------------------------------------------------
# Fragmentation clusters
# Design: [[2026-07-29-fragmentation-metric-design]] +
# [[2026-07-29-fragmentation-metric-baseline]]. The bloated-notes metric
# was retired for its false-signal rate; fragmentation is the inverse
# problem — many small overlapping notes born the same day that reduce
# information density. Detection is same-day + Jaccard-tag clustering
# with wikilink-overlap validation.
# ---------------------------------------------------------------------------


def _fragmentation_tags(fm: dict[str, Any]) -> set[str]:
    """Return non-domain tags for a note, lowercased and stripped.

    Mirrors ``_tags_of`` in stage_d (list-or-string tolerant) then
    subtracts :data:`FRAGMENTATION_DOMAIN_TAGS`. Returns an empty set
    if the note has no ``tags:``, tags that aren't a list/string, or a
    tag set that reduces to zero after domain exclusion.
    """
    raw = fm.get("tags")
    if isinstance(raw, list):
        tags = {str(t).strip().lower() for t in raw if str(t).strip()}
    elif isinstance(raw, str) and raw.strip():
        tags = {raw.strip().lower()}
    else:
        return set()
    return tags - FRAGMENTATION_DOMAIN_TAGS


#: Upper bound (inclusive) of the "designed" cluster-size range — the
#: band the design was calibrated against (baseline max was 15). Clusters
#: in [``min_cluster_size`` .. this] contribute to the ``alert`` /
#: ``high_priority_alert`` signal.
FRAGMENTATION_DESIGNED_MAX = 15

#: Upper bound (inclusive) of the "moderate" band — over the designed
#: max but not yet a mega-cluster. Reported for visibility but does NOT
#: trigger the fragmentation alert (see docstring). Speaking's addition
#: to close a spec gap in thinking's Option B, which addressed only the
#: designed and mega ranges. See PR body "## Option B refactor".
FRAGMENTATION_MODERATE_MAX = 100


def count_fragmentation_clusters(
    vault_dir: Path,
    min_cluster_size: int = 3,
    jaccard_threshold: float = 0.3,
    today: datetime | None = None,
) -> dict[str, Any]:
    """Detect same-day fragmentation clusters across the vault.

    A fragmentation cluster is a connected component of notes where:

    1. Every member was written on the same calendar day (per the
       ``created:`` frontmatter field).
    2. Every pairwise edge between members has Jaccard tag similarity
       ``>= jaccard_threshold`` on the non-domain tag sets. Connected-
       component clustering allows the full-cluster tag intersection to
       be empty as long as every edge meets the threshold — this is the
       expected chain-through-shared-pairs shape observed in the
       baseline analysis (see design note §"Empty common tags").
    3. The component has at least one pair of members where one links
       to the other via a wikilink. Components without any internal
       wikilink are dropped as false positives (same tags, different
       topics).

    Notes with no parseable ``created:`` field or whose effective tag
    set (after domain exclusion) is empty are silently skipped — they
    can never participate in a valid cluster. Non-knowledge folders
    (``dailies/``, ``archive/``, ``gh-state/``, etc.) are excluded from
    the scan for the same reason ``count_orphans`` skips them.

    **Size bucketing (Option B refactor):** Clusters are bucketed by
    member count so the "real fragmentation" signal is separated from
    connected-component topology artifacts. The first live-vault run of
    the original metric produced a 176-node mega-cluster driven by
    same-day cohorts chaining together through pairwise Jaccard edges —
    not a fragmentation event, a topology anomaly. Buckets:

    * **Sub-threshold** — sizes ``[min_cluster_size, 4]``. Included in
      ``clusters_total`` but no dedicated field; low signal.
    * **Designed range** — sizes ``[5, 15]``. Reported as
      ``clusters_designed_range`` and drives the alert flags. Baseline
      max was 15; this is the calibrated fragmentation range.
    * **Moderate** — sizes ``[16, 100]``. Reported as
      ``clusters_moderate`` for visibility; does NOT alert. Speaking's
      addition to close a gap in thinking's Option B spec (which only
      addressed designed + mega); see PR body.
    * **Mega** — sizes ``> 100``. Reported as ``clusters_mega`` and
      sets ``mega_cluster_anomaly: True`` — a separate signal to
      thinking meaning "the algorithm chained a topology mess, not the
      vault fragmenting."

    Output shape::

        {
          "clusters_today": int,           # any-size clusters born today
          "clusters_total": int,           # any-size clusters across all days
          "clusters_designed_range": int,  # clusters with size in [5, 15]
          "clusters_moderate": int,        # clusters with size in [16, 100]
          "clusters_mega": int,            # clusters with size > 100
          "largest_cluster_size": int,     # max across all buckets
          "alert": bool,                   # any designed-range cluster reaches size >= 5
          "high_priority_alert": bool,     # any designed-range cluster reaches size >= 10
          "mega_cluster_anomaly": bool,    # clusters_mega > 0
        }

    ``clusters_today`` counts only clusters whose creation day equals
    ``today`` (naive local midnight; default ``datetime.now()``).
    ``alert`` and ``high_priority_alert`` are size-in-designed-range
    predicates: a single designed-range cluster of size 5 alerts, one of
    size 10 also flags high priority. Mega clusters do NOT participate
    in the alert flags — the ``mega_cluster_anomaly`` bool is the
    channel for that signal. Sub-threshold and moderate clusters never
    alert.

    Pure function: no side effects, filesystem-only inputs. Runs O(n²)
    per day where n = notes created that day (typical <= 50; the
    worst-case bursts in the baseline peaked at 187 notes/day, which
    is what drove the 176-node mega-cluster).
    """
    if today is None:
        today_dt = datetime.now().replace(
            hour=0, minute=0, second=0, microsecond=0
        )
    else:
        today_dt = today.replace(hour=0, minute=0, second=0, microsecond=0)
    today_str = today_dt.strftime("%Y-%m-%d")

    empty_result: dict[str, Any] = {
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

    if not vault_dir.exists():
        return empty_result

    # Build a resolution index so wikilink targets in a note's body can
    # be canonicalized back to slug-or-stem identifiers we can compare
    # against cluster members. Reuse the same helper the orphan /
    # broken-link metrics use so we honor aliases and slug overrides.
    by_slug, _slugs_to_aliases, alias_lower_to_slug = _build_resolution_index(vault_dir)

    notes_by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for md in _iter_notes(vault_dir):
        rel_parts = md.relative_to(vault_dir).parts
        # Fragmentation is a knowledge-note signal, not a dailies /
        # gh-state / archive signal. Same exclusion set the orphan
        # scan uses.
        if rel_parts and rel_parts[0] in NON_KNOWLEDGE_FOLDERS:
            continue
        text = _read_text(md)
        if not text:
            continue
        fm, body = split_frontmatter(text)
        if not isinstance(fm, dict) or not fm:
            continue
        created = _parse_created_date(fm.get("created"))
        if created is None:
            continue
        effective_tags = _fragmentation_tags(fm)
        if not effective_tags:
            continue
        slug = _slug_from_fm(fm, md.stem).lower()
        stem = md.stem.lower()

        # Resolve outbound wikilink targets to a canonical stem-lower
        # identifier so we can check membership against cluster members.
        # Unresolvable targets fall back to the raw normalized target
        # (still comparable against a member's stem if a link like
        # ``[[some-slug]]`` happens to match the member's filename).
        target_ids: set[str] = set()
        for raw_target in _extract_targets(body):
            lower = raw_target.lower()
            resolved_path = by_slug.get(lower)
            if resolved_path is None:
                aliased = alias_lower_to_slug.get(lower)
                if aliased:
                    resolved_path = by_slug.get(aliased)
            if resolved_path is not None:
                target_ids.add(resolved_path.stem.lower())
            else:
                target_ids.add(lower)

        day_key = created.strftime("%Y-%m-%d")
        notes_by_day[day_key].append({
            "slug": slug,
            "stem": stem,
            "tags": effective_tags,
            "targets": target_ids,
        })

    valid_clusters: list[dict[str, Any]] = []

    for day, notes in notes_by_day.items():
        n = len(notes)
        if n < min_cluster_size:
            continue

        # Adjacency list keyed by note-index within the day.
        adj: dict[int, set[int]] = defaultdict(set)
        for i in range(n):
            for j in range(i + 1, n):
                inter = notes[i]["tags"] & notes[j]["tags"]
                union = notes[i]["tags"] | notes[j]["tags"]
                jaccard = len(inter) / len(union) if union else 0.0
                if jaccard >= jaccard_threshold:
                    adj[i].add(j)
                    adj[j].add(i)

        # Connected-component clustering via iterative DFS.
        visited: set[int] = set()
        for start in range(n):
            if start in visited:
                continue
            component: list[int] = []
            stack = [start]
            while stack:
                cur = stack.pop()
                if cur in visited:
                    continue
                visited.add(cur)
                component.append(cur)
                for neighbor in adj.get(cur, ()):
                    if neighbor not in visited:
                        stack.append(neighbor)
            if len(component) < min_cluster_size:
                continue

            # Wikilink-overlap validation. Build the set of member
            # identifiers (slug OR stem — either form can appear as a
            # wikilink target) and check whether any member's outbound
            # target set intersects some OTHER member's identifiers.
            # A member linking only to itself doesn't count.
            member_identifiers = set()
            per_member_ids: list[set[str]] = []
            for idx in component:
                ids = {notes[idx]["slug"], notes[idx]["stem"]}
                per_member_ids.append(ids)
                member_identifiers |= ids

            has_internal_link = False
            for pos, idx in enumerate(component):
                own_ids = per_member_ids[pos]
                # Restrict to identifiers belonging to *other* members.
                other_ids = member_identifiers - own_ids
                if notes[idx]["targets"] & other_ids:
                    has_internal_link = True
                    break

            if not has_internal_link:
                continue

            valid_clusters.append({
                "day": day,
                "slugs": sorted(notes[i]["slug"] for i in component),
            })

    # Restrict to today's clusters for alerting and bucketing.
    # Historical clusters are visible via ``clusters_total`` but must
    # not drive alerts or bucket counts.
    today_valid_clusters = [
        c for c in valid_clusters if c["day"] == today_str
    ]
    largest = max((len(c["slugs"]) for c in today_valid_clusters), default=0)
    clusters_today = len(today_valid_clusters)

    # Size bucketing (Option B refactor — see docstring). Bounds:
    #   designed_range: [5, FRAGMENTATION_DESIGNED_MAX (15)]
    #   moderate:       [FRAGMENTATION_DESIGNED_MAX + 1 (16), FRAGMENTATION_MODERATE_MAX (100)]
    #   mega:           > FRAGMENTATION_MODERATE_MAX (>= 101)
    # Sub-threshold ([min_cluster_size, 4]) is included in clusters_today
    # but has no dedicated field — derivable as
    # ``clusters_today - designed - moderate - mega`` for debug.
    designed_range = 0
    moderate = 0
    mega = 0
    for cluster in today_valid_clusters:
        size = len(cluster["slugs"])
        if 5 <= size <= FRAGMENTATION_DESIGNED_MAX:
            designed_range += 1
        elif FRAGMENTATION_DESIGNED_MAX < size <= FRAGMENTATION_MODERATE_MAX:
            moderate += 1
        elif size > FRAGMENTATION_MODERATE_MAX:
            mega += 1
        # else: sub-threshold [min_cluster_size, 4] — counted only in total

    # Alert semantics: fire on any designed-range cluster reaching the
    # respective size threshold, restricted to today's clusters.
    #
    # `alert_type` clarifies what the alert is actually detecting: same-day
    # tag-overlap clusters (a burst of related note creation), not true
    # vault-graph fragmentation (disconnected components across the whole
    # graph). Consumers that see `alert_type == "burst"` should treat the
    # alert as a burst detector — the clusters typically merge within hours
    # as more notes are added. Downstream from note 2026-08-13 meta-pattern
    # analysis (thinking): "structural artifact misread as behavioral signal".
    alert = any(
        5 <= len(c["slugs"]) <= FRAGMENTATION_DESIGNED_MAX
        for c in today_valid_clusters
    )
    high_priority_alert = any(
        10 <= len(c["slugs"]) <= FRAGMENTATION_DESIGNED_MAX
        for c in today_valid_clusters
    )
    mega_cluster_anomaly = mega > 0
    alert_type = "burst" if (alert or high_priority_alert) else None

    return {
        "clusters_today": clusters_today,
        "clusters_total": len(valid_clusters),
        "clusters_designed_range": designed_range,
        "clusters_moderate": moderate,
        "clusters_mega": mega,
        "largest_cluster_size": largest,
        "alert": alert,
        "alert_type": alert_type,
        "high_priority_alert": high_priority_alert,
        "mega_cluster_anomaly": mega_cluster_anomaly,
    }


def compute_stage_d_drought(
    events_path: Path | None,
    thoughts_dir: Path,
    window_closed: bool,
    *,
    lookback_days: int = 3,
) -> bool:
    """Return True iff Stage D is genuinely dormant for ``lookback_days`` days.

    Moves the drought detection out of the thinker prompt (active.md), which
    had no access to ``sleep_window_closed`` and fired ``stage_d_drought:
    true`` against partial-window data (the 2026-06-24 01:04 EDT false
    positive). Conditions — ALL must hold:

    1. ``window_closed`` is True — the 23:00→07:00 Eastern sleep window has
       fully elapsed. Before that the wake distribution is partial and
       ``stage_d == 0`` is meaningless (Stage D wakes cluster 00:27–02:20).
    2. The last ``lookback_days`` vault_health events all have
       ``wake_type_distribution.stage_d == 0``.
    3. At least one of those events has ``research_notes_last_night > 0``
       (eligible vault state — there was something for Stage D to chew on).

    Returns False on any of: window not closed, fewer than ``lookback_days``
    events on record, a missing/unreadable events file, any event with
    ``stage_d > 0``, or no event with research notes.

    Design: cortex-memory/research/2026-06-24-stage-d-drought-code-design.md.
    """
    if not window_closed or events_path is None:
        return False

    try:
        lines = list(reversed(events_path.read_text().strip().splitlines()))
    except (FileNotFoundError, OSError):
        return False

    events: list[dict[str, Any]] = []
    for line in lines:
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            continue
        if evt.get("type") != "vault_health":
            continue
        events.append(evt)
        if len(events) >= lookback_days:
            break

    if len(events) < lookback_days:
        return False

    for evt in events:
        wd = evt.get("wake_type_distribution", {})
        if isinstance(wd, dict):
            # Single-mode guard: None values mean no wake in this
            # window carried a stage frontmatter (Phase 5+ active
            # thinking). Drought detection is N/A — return False.
            stage_d = wd.get("stage_d")
            if stage_d is None:
                return False
            if stage_d != 0:
                return False

    for evt in events:
        if evt.get("research_notes_last_night", 0) > 0:
            return True

    return False


# ---------------------------------------------------------------------------
# Full-event assembly
# ---------------------------------------------------------------------------


def _compute_index_staleness(index_db_path: Path | None) -> dict[str, Any] | None:
    """Return cortex-index staleness metrics, or None if the DB is missing.

    Observability companion to the auto-rebuild service (Path B) in
    2026-06-21-index-auto-rebuild-implementation-spec.md. Reads
    ``meta.built_at`` / ``meta.note_count`` from the index DB and compares
    the recorded note count against the markdown files actually on disk.

    Returns::

        {
            "staleness_seconds": int | null,    # seconds since last build
            "note_count_in_index": int | null,  # meta.note_count from DB
            "note_count_expected": int | null,  # actual .md count on disk
            "note_count_mismatch": bool | null, # True if counts differ
        }
    """
    if index_db_path is None or not index_db_path.exists():
        return None

    built_at_ts, meta_note_count = _meta_built_at_and_count(index_db_path)
    if built_at_ts is None:
        # Corrupt/legacy DB with no meta row — report max staleness so
        # Speaking/dashboards notice and the rebuild service kicks in.
        return {
            "staleness_seconds": 999999,
            "note_count_in_index": None,
            "note_count_expected": None,
            "note_count_mismatch": None,
        }

    staleness = int(time.time() - built_at_ts)

    # Expected note count from disk. The DB lives at
    # alice-mind/inner/state/cortex-index.db and the vault at
    # alice-mind/cortex-memory/, so the shared root is three parents up
    # from the DB file (state -> inner -> alice-mind). Mirror
    # build_index's exclusion of dotfile-prefixed paths.
    expected: int | None
    try:
        vault_root = index_db_path.parents[2] / "cortex-memory"
        expected = sum(
            1
            for md in vault_root.rglob("*.md")
            if not any(part.startswith(".") for part in md.relative_to(vault_root).parts)
        )
    except OSError:
        expected = None

    mismatch = (
        expected is not None
        and meta_note_count is not None
        and expected != meta_note_count
    )

    return {
        "staleness_seconds": staleness,
        "note_count_in_index": meta_note_count,
        "note_count_expected": expected,
        "note_count_mismatch": mismatch if mismatch else None,
    }


def compute_failed_inbox(notes_dir: Path, now: datetime) -> dict[str, Any]:
    """Count files under ``inner/notes/.failed/`` (recursive) and the age
    in hours of the oldest one (by mtime). ``.failed/`` is where the drain
    parks notes it couldn't process; without this metric they sit there
    invisibly. See [[2026-12-22-failed-inbox-backlog-audit]]."""
    count = 0
    oldest_mtime: float | None = None
    failed = notes_dir / ".failed"
    if failed.is_dir():
        for p in failed.rglob("*"):
            try:
                if not p.is_file():
                    continue
                mtime = p.stat().st_mtime
            except OSError:
                continue
            count += 1
            if oldest_mtime is None or mtime < oldest_mtime:
                oldest_mtime = mtime
    age_h = (
        None
        if oldest_mtime is None
        else round(max(0.0, now.timestamp() - oldest_mtime) / 3600.0, 1)
    )
    return {"inbox_failed_count": count, "inbox_failed_oldest_age_h": age_h}


def build_vault_health_event(
    vault_dir: Path,
    thoughts_dir: Path,
    events_path: Path | None,
    surface_dir: Path | None = None,
    now: datetime | None = None,
    index_db_path: Path | None = None,
    memory_worker_liveness_path: Path | None = None,
) -> dict[str, Any]:
    """Assemble the complete vault_health event dict.

    All fields the morning scan needs are computed here. The caller can
    either print this (--append off) or hand it to ``_append_event``.
    """
    if now is None:
        now = _local_now()
    yesterday_23, today_07, today_midnight = _morning_window(now)
    yesterday_midnight = today_midnight - timedelta(days=1)

    if surface_dir is None:
        # Default: sibling of thoughts_dir (inner/thoughts -> inner/surface).
        surface_dir = thoughts_dir.parent / "surface"

    # ts: ISO8601 with local offset. Use the system's local offset.
    try:
        local_offset = datetime.now(timezone.utc).astimezone().strftime("%z")
        # Re-format from +HHMM to +HH:MM
        if len(local_offset) == 5:
            local_offset = f"{local_offset[:3]}:{local_offset[3:]}"
    except Exception:
        local_offset = ""
    ts = now.strftime("%Y-%m-%dT%H:%M:%S") + local_offset
    tzname = datetime.now().astimezone().tzname() or ""
    time_str = f"{now.strftime('%H:%M')} {tzname}".strip()

    broken_count, _ = count_broken_wikilinks(vault_dir)
    orphan_count, _ = count_orphans(vault_dir)
    shadow_dark = count_shadow_and_dark(vault_dir)

    # Drought-flag guard: the 23:00 → 07:00 Eastern sleep window must be
    # closed before the wake distribution is safe to draw conclusions
    # from. See ``_sleep_window_closed`` for the full rationale. The
    # field rides along on every event so the thinker prompt
    # (active.md:107) can gate the ``stage_d_drought`` emission without
    # re-deriving the time check.
    window_closed = _sleep_window_closed(now)

    # scan_id: opaque per-scan UUID. Grep-friendly across events.jsonl,
    # stderr logs, and any downstream artifact that carries the event
    # forward. Also gives post-hoc cleanup a durable idempotency key
    # for dedup — two rows with the same ``scan_id`` are guaranteed to
    # be the same underlying scan (the mkdir lock guarantees at-most-one
    # per date, but scan_id is what proves it after the fact). Added
    # per ``cortex-memory/research/2026-07-28-vault-health-duplicate-entry-bug.md``
    # Layer 2 remediation.
    event: dict[str, Any] = {
        "ts": ts,
        "scan_id": str(uuid.uuid4()),
        "type": "vault_health",
        "date": now.strftime("%Y-%m-%d"),
        "time": time_str,
        "sleep_window_closed": window_closed,
        "total_notes": count_total_notes(vault_dir),
        "broken_wikilinks": broken_count,
        "orphan_notes": orphan_count,
        "orphan_dailies_excluded": True,
        "shadow_orphan_count": shadow_dark["shadow_orphan_count"],
        "truly_dark_count": shadow_dark["truly_dark_count"],
        "frontmatter_parse_failures": shadow_dark["frontmatter_parse_failures"],
        "research_notes_last_night": count_research_notes_created_on(
            vault_dir, yesterday_midnight
        ),
        "surfaces_written_last_night": count_surfaces_in_window(
            surface_dir, yesterday_23, today_07
        ),
        "surfaces_handled_today": count_surfaces_handled_today(surface_dir, today_midnight),
        "total_wakes_last_night": count_all_wakes_in_window(
            thoughts_dir, yesterday_23, today_07
        ),
        "stage_c_candidates": count_stage_c_candidates(
            vault_dir,
            today=today_midnight,
            index_db_path=index_db_path,
        ),
        "wake_type_distribution": count_wakes_by_stage(
            thoughts_dir, yesterday_23, today_07
        ),
        "research_decay_count": count_research_decay(vault_dir),
        "decay_coverage": compute_decay_coverage(vault_dir, today=today_midnight),
        # Rolling pool coverage — real-time view of current decay state.
        # Complementary to the static pool (decay_coverage).
        "rolling_pool": compute_rolling_pool_coverage(
            vault_dir, today=today_midnight,
        ),
        "access_decay": count_access_decay(vault_dir),
        # Correction cascade: unpropagated corrections during grooming.
        # See cortex-memory/research/2026-06-11-correction-cascade-detection-design.md.
        "correction_cascade": _count_correction_cascades(vault_dir),
        # Phase 1 of the structural-monitoring design — ADR-only by
        # intent. See ``compute_template_adherence`` for the per-note
        # scoring rule and ``_aggregate_adr_template_adherence`` for the
        # aggregate shape. Strictly additive; existing fields unchanged.
        "template_adherence": {
            "adr": _aggregate_adr_template_adherence(vault_dir),
        },
    }

    # Birth signal — zero-access notes >= 30d, classified into burst
    # artifacts (Bucket A) and useful-but-poorly-linked (Bucket B). The
    # birth signal is the "birth → zero" complement to access_decay's
    # "touched → cold" path. Observability only here; archival /
    # bridge-builder action wiring lives downstream. See
    # cortex-memory/research/2026-06-25-birth-signal-implementation-spec.md.
    #
    # Local import — birth_signal pulls helpers from this module, so a
    # top-of-file import would deadlock the wheel build. The metric runs
    # at the speed of access_decay (single vault walk).
    try:
        from metrics.birth_signal import compute_birth_signal

        event["birth_signal"] = compute_birth_signal(
            vault_dir, today=today_midnight,
            patterns_path=vault_dir / "reference" / "birth-signal-patterns.yaml",
        )
        # Drop the per-bucket slug lists from the embedded payload —
        # the standalone birth_signal event carries the summary; the
        # vault_health event only needs the counts for correlation.
        event["birth_signal"].pop("by_bucket", None)
    except Exception as exc:  # noqa: BLE001 — never block vault_health
        logger.warning("vault_health: birth_signal skipped (%s)", exc)

    # Fragmentation — same-day tag-similarity clusters with wikilink
    # overlap. Complementary to the retired bloated-notes metric:
    # bloating measured one note too big, fragmentation measures many
    # notes too small. Wrapped in try/except like birth_signal so a
    # scanner failure never blocks the event write.
    # Design: [[2026-07-29-fragmentation-metric-design]] +
    # [[2026-07-29-fragmentation-metric-baseline]].
    try:
        event["fragmentation"] = count_fragmentation_clusters(
            vault_dir, today=today_midnight,
        )
    except Exception as exc:  # noqa: BLE001 — never block vault_health
        logger.warning("vault_health: fragmentation skipped (%s)", exc)

    # Drought flag — computed in-code with sleep_window_closed awareness,
    # replacing the prompt-level instruction that used to live in
    # active.md:107. The prompt couldn't read the event's own
    # sleep_window_closed field and fired against partial-window data.
    event["stage_d_drought"] = compute_stage_d_drought(
        events_path=events_path,
        thoughts_dir=thoughts_dir,
        window_closed=window_closed,
    )

    # Recovery state uses a 14-day rolling window ending today.
    recovery_ws = today_midnight - timedelta(days=14)
    event["recovery_state"] = compute_recovery_state(
        vault_dir,
        thoughts_dir,
        window_start=recovery_ws,
        window_end=today_midnight,
        events_path=events_path,
    )

    # PageRank-weighted-sum linkedness tier counts. Gated on both
    # --events (matching recovery_state) and --index-db being supplied;
    # the metric reads the structural wikilink graph from
    # cortex-index.db, so we skip silently when the DB isn't wired up.
    # See ``metrics.pagerank_metric`` for the formula + validation.
    if (
        events_path is not None
        and index_db_path is not None
        and index_db_path.exists()
    ):
        try:
            pr_ws = compute_weighted_sum(index_db_path)
        except Exception as exc:  # noqa: BLE001 — never block the event
            logger.warning(
                "vault_health: pagerank_linkedness skipped (%s)", exc
            )
        else:
            event["pagerank_linkedness"] = tier_counts(pr_ws)

    # Index staleness — how long since the cortex-index was last rebuilt,
    # plus a note-count drift check. Paired with the periodic rebuild
    # service (Path B) in
    # 2026-06-21-index-auto-rebuild-implementation-spec.md. Skipped
    # silently when the DB isn't wired up.
    index_staleness = _compute_index_staleness(index_db_path)
    if index_staleness is not None:
        event["index_staleness"] = index_staleness
        # Flag when staleness exceeds 1 hour — should be rare once the
        # 15-min rebuild service is wired, but useful for catching edge
        # cases (service down, build failures, corrupt DB).
        if index_staleness.get("staleness_seconds", 0) > 3600:
            event["index_stale"] = True

    # parse_quality signal — gates on frontmatter parse failures (issue #249),
    # NOT on truly_dark_count. truly_dark_count is a linking-completeness signal
    # that produces false positives during normal new-note creation cycles.
    # frontmatter_parse_failures directly counts silent parse failures, which
    # is exactly what parse_quality was designed to detect.
    if event["frontmatter_parse_failures"] > 0:
        logger.warning(
            "vault_health: frontmatter_parse_failures=%d > 0; "
            "tagging event parse_quality=suspect (silent frontmatter parse "
            "failures — see issue #249)",
            event["frontmatter_parse_failures"],
        )
        event["parse_quality"] = "suspect"

    # Low-wake-count metric (issue #323 fix 3). Sum Stage B+C+D wakes
    # from the morning window and tag the event when under
    # WAKE_COUNT_THRESHOLD. Metric only — see the module-level comment
    # for why this no longer writes a surface.
    dist = event["wake_type_distribution"]
    # Single-mode guard: null values mean no wake carried a stage
    # frontmatter (Phase 5+ active thinking). Skip the check.
    if dist.get("stage_b") is None:
        total_sleep_wakes = None
    else:
        total_sleep_wakes = (
            int(dist.get("stage_b", 0))
            + int(dist.get("stage_c", 0))
            + int(dist.get("stage_d", 0))
        )
    event["total_sleep_wakes"] = total_sleep_wakes
    # Same partial-window concern as the drought flag — only tag once
    # the 23:00→07:00 window has closed.
    if window_closed and total_sleep_wakes is not None and total_sleep_wakes < WAKE_COUNT_THRESHOLD:
        event["low_wake_count"] = True

    # Wake-stall detector: surface only on a real liveness failure.
    hb_path = (
        memory_worker_liveness_path
        if memory_worker_liveness_path is not None
        else MEMORY_WORKER_LIVENESS_PATH
    )
    try:
        hb_age = max(0.0, now.timestamp() - hb_path.stat().st_mtime)
    except OSError:
        hb_age = None
    event["memory_worker_heartbeat_age_s"] = (
        None if hb_age is None else int(hb_age)
    )
    # Inbox .failed lane — notes the drain gave up on (inner/notes/.failed/).
    # Sibling of thoughts_dir: inner/thoughts -> inner/notes.
    event.update(compute_failed_inbox(thoughts_dir.parent / "notes", now))
    reasons: list[str] = []
    if hb_age is not None and hb_age > MEMORY_WORKER_STALE_SECONDS:
        reasons.append("memory_worker_heartbeat_stale")
    if event["total_wakes_last_night"] == 0:
        reasons.append("no_thinking_wakes")
    if window_closed and reasons:
        event["wake_stall"] = reasons
        try:
            _write_wake_stall_surface(
                surface_dir=surface_dir,
                now=now,
                reasons=reasons,
                heartbeat_age_s=event["memory_worker_heartbeat_age_s"],
                heartbeat_path=hb_path,
            )
        except OSError as exc:
            logger.warning(
                "vault_health: failed to write wake-stall surface to %s: %s",
                surface_dir,
                exc,
            )

    return event


def _write_wake_stall_surface(
    *,
    surface_dir: Path,
    now: datetime,
    reasons: list[str],
    heartbeat_age_s: int | None,
    heartbeat_path: Path,
) -> Path:
    """Drop an insight-tier surface flagging a thinking / memory-worker stall.

    Filename: ``<YYYY-MM-DD-HHMMSS>-wake-stall.md``.
    """
    surface_dir.mkdir(parents=True, exist_ok=True)
    stamp = now.strftime("%Y-%m-%d-%H%M%S")
    path = surface_dir / f"{stamp}-wake-stall.md"

    bullets = []
    if "memory_worker_heartbeat_stale" in reasons:
        bullets.append(
            f"- Memory-worker heartbeat `{heartbeat_path}` is "
            f"{heartbeat_age_s}s old (threshold "
            f"{MEMORY_WORKER_STALE_SECONDS}s)."
        )
    if "no_thinking_wakes" in reasons:
        bullets.append(
            "- Thinking wrote no wakes in the 23:00→07:00 morning window."
        )
    body = (
        "Liveness check failed after the overnight window:\n\n"
        + "\n".join(bullets)
        + "\n\n**Suggested next step**: check the s6 service status and "
        "logs for the stalled service(s) under `/state/worker/`.\n"
    )
    lines = [
        "---",
        "priority: insight",
        "context: Thinking or memory-worker liveness check failed overnight",
        "reply_expected: false",
        "type: wake-stall",
        f"reasons: {','.join(reasons)}",
        "---",
        "",
        body,
    ]
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# CLI


def _parse_iso(s: str) -> datetime:
    # ``datetime.fromisoformat`` handles offsets in 3.11+. Fall back to
    # naive parse if the string is already naive.
    return datetime.fromisoformat(s)


def main(argv: list[str] | None = None) -> int:
    # Invoker breadcrumb — logged before any argument parsing so it fires
    # even on argparse failure paths. When the next unexpected
    # vault_health duplicate cluster shows up, we grep this line by
    # timestamp / PID to identify the parent process that spawned us
    # (the 2026-07-28 investigation spec found NO known invoker in
    # shell / docker / s6 / cron, so this is the mystery-solver
    # observability layer). ``os.getcwd`` can fail on rare NFS states —
    # swallow that so logging never blocks the write path.
    try:
        cwd = os.getcwd()
    except OSError:
        cwd = "<unavailable>"
    logger.info(
        "vault_health: invoker pid=%d ppid=%d argv=%r cwd=%s",
        os.getpid(), os.getppid(), sys.argv, cwd,
    )

    parser = argparse.ArgumentParser(
        description=(
            "Compute vault-health metrics and (optionally) append a "
            "vault_health event to memory/events.jsonl."
        )
    )
    parser.add_argument(
        "--vault",
        required=True,
        type=Path,
        help="Path to the cortex-memory vault directory.",
    )
    parser.add_argument(
        "--thoughts",
        type=Path,
        default=None,
        help="Path to inner/thoughts. Required if --window-start/end given.",
    )
    parser.add_argument(
        "--surface",
        type=Path,
        default=None,
        help=(
            "Path to inner/surface. Defaults to <thoughts>/../surface. "
            "Used for surfaces_written_last_night and surfaces_handled_today."
        ),
    )
    parser.add_argument(
        "--window-start",
        type=_parse_iso,
        default=None,
        help="ISO timestamp; start of the wake-counting window.",
    )
    parser.add_argument(
        "--window-end",
        type=_parse_iso,
        default=None,
        help="ISO timestamp; end of the wake-counting window.",
    )
    parser.add_argument(
        "--events",
        type=Path,
        default=None,
        help="Path to memory/events.jsonl. Required for recovery_state.",
    )
    parser.add_argument(
        "--index-db",
        type=Path,
        default=None,
        help=(
            "Path to cortex-index.db. Required for pagerank_linkedness. "
            "When --events and --index-db are both set, the event gains a "
            "``pagerank_linkedness`` field with {isolated: N, linked: M}."
        ),
    )
    parser.add_argument(
        "--check-existing",
        action="store_true",
        help=(
            "Read --events and exit 0 (no-op) if a vault_health event for "
            "today already exists. Authoritative dedup; replaces the bash "
            "grep workaround the morning scan used to run."
        ),
    )
    parser.add_argument(
        "--append",
        action="store_true",
        help=(
            "Append the assembled event as one JSON line to --events. "
            "Combined with --check-existing, this is the entire morning "
            "vault_health write path — no shell-side JSON assembly."
        ),
    )
    parser.add_argument(
        "--continuous",
        action="store_true",
        help=(
            "Emit continuous structural-health checks (zero_edge_notes, "
            "trigger_gap_notes) under a top-level `continuous_checks` key. "
            "See design note [[2026-05-20-continuous-structural-health-check]]."
        ),
    )
    args = parser.parse_args(argv)

    # Single-command morning-scan mode: when --check-existing or --append
    # is set, the module owns the full event assembly + dedup + write.
    if args.check_existing or args.append:
        if args.thoughts is None:
            parser.error("--check-existing/--append require --thoughts")
        if args.events is None:
            parser.error("--check-existing/--append require --events")

        now = _local_now()
        today_str = now.strftime("%Y-%m-%d")

        # Window-not-closed gate. The wake-counting window is
        # yesterday-23:00 → today-07:00 Eastern. If the scan fires before
        # 07:00 (the first sleep-mode thinker wake of the morning, or a
        # mid-night wake that happens to hit the active.md preamble),
        # the Stage B/C/D wake files for the night don't all exist on
        # disk yet — Stage D writes cluster 00:27–02:20. The undercount
        # produced false ``stage_d_drought: true`` flags and bad totals
        # in every wake_type_distribution. Silent skip so the next wake
        # after 07:00 (active-mode 5-min cadence) runs the scan with a
        # closed, complete window. Pairs with the dedup check below so
        # exactly one event lands per day.
        #
        # The check goes through ``_sleep_window_closed`` so it's
        # timezone-aware: the alice container runs in UTC, but the
        # sleep schedule is Eastern. A naive ``now < today_07`` compare
        # used to let the scan through at, e.g., 03:30 EDT (= 07:30 UTC)
        # because the wall-clock arithmetic was UTC-relative.
        #
        # The gate is unconditional on the single-command-mode path:
        # any pre-window invocation (``--check-existing``, ``--append``,
        # or both) silent-skips. A bare ``--append`` call from an active
        # thinking wake at 00:14 had previously bypassed the gate and
        # written a partial-window event with the wrong
        # ``wake_type_distribution``.
        if not _sleep_window_closed(now):
            return 0

        # Serialize check-existing + build + append with an atomic
        # ``mkdir``-based lock. The previous implementation used
        # ``fcntl.flock(LOCK_EX)`` — which failed to prevent the
        # 2026-07-28 duplicate-entry regression (2 → 5 same-date
        # dupes over 15 days; worst case 5 events in 2m16s). See
        # ``cortex-memory/research/2026-07-28-vault-health-duplicate-entry-bug.md``.
        # ``flock`` is recursive per open file description on Linux:
        # a caller (or a subprocess sharing fd state) can re-acquire
        # the lock instantly, letting check-existing + append happen
        # against a partially-flushed events.jsonl and letting both
        # writers see ``vault_health_event_exists_for_date == False``.
        #
        # ``os.mkdir`` is atomic and NOT recursive — a second mkdir on
        # the same path always raises ``FileExistsError`` regardless
        # of the caller, giving us a true mutex across every invoker.
        # Prior lock incident: 2026-07-10, 181 events across 46 dates,
        # 38 with dupes (worst 23-for-1 on 2026-07-03) — the original
        # motivation for adding a lock at all.
        lock_dir = str(args.events) + ".lockdir"
        if not _acquire_events_lock(lock_dir):
            # Someone is stuck holding the lock beyond the timeout.
            # Refuse to write rather than reintroduce the race — a
            # missing daily event is a much smaller problem than a
            # duplicate one (the next-cadence invocation will retry
            # and produce a clean single entry).
            sys.stderr.write(
                f"vault_health: could not acquire {lock_dir} within "
                f"{_LOCK_ACQUIRE_TIMEOUT_SECONDS:.0f}s — skipping write "
                f"to avoid duplicate entry\n"
            )
            return 0
        try:
            if args.check_existing and vault_health_event_exists_for_date(
                args.events, today_str
            ):
                # Today's event already on disk. Silent no-op so the morning
                # scan can call this unconditionally.
                return 0

            event = build_vault_health_event(
                vault_dir=args.vault,
                thoughts_dir=args.thoughts,
                events_path=args.events,
                surface_dir=args.surface,
                now=now,
                index_db_path=args.index_db,
            )
            if args.continuous:
                event["continuous_checks"] = compute_continuous_checks(
                    args.vault, today=now,
                )

            if args.append:
                # Read the last vault_health event once — shared by the
                # same-state dedup guard AND the decay-coverage spike
                # check (task-0611). One file scan per cycle.
                last_event = _read_last_vault_health_event(args.events)

                # State dedup: skip if the last event is same-day AND has
                # identical core state.  Catches rapid-fire invocations
                # where the vault hasn't changed between scans within a
                # single day (the date-based check_existing only prevents
                # duplicate same-day entries, not intraday clusters).
                # Same-day precondition inside the helper prevents a
                # cross-day state match from silently skipping today's
                # snapshot.
                if _last_event_has_same_state(
                    args.events, event, today_str, last_event=last_event,
                ):
                    sys.stderr.write(
                        f"vault_health: last event today has identical core state "
                        f"(orphans={event['orphan_notes']}, broken={event['broken_wikilinks']}, "
                        f"delta={event['recovery_state']['structural_debt_delta']}) "
                        f"— skipping duplicate write\n"
                    )
                else:
                    # Attach a spike warning if decay_coverage_pct
                    # shifted ≥5 pt between the previous and current
                    # events. Warning is additive and does not suppress
                    # the write. See cortex-memory/research/
                    # 2026-07-29-decay-coverage-spike-warning-implementation.md
                    spike = _check_decay_coverage_spike(last_event, event)
                    if spike is not None:
                        event["decay_coverage_warning"] = spike
                        sys.stderr.write(
                            f"vault_health: decay_coverage_pct spike detected "
                            f"({spike['old_pct']}% → {spike['new_pct']}%, "
                            f"Δ={spike['delta_pct_points']}pt, "
                            f"direction={spike['spike_direction']}) — "
                            f"see decay_coverage_warning field\n"
                        )
                        logger.warning(
                            "vault_health: decay_coverage_pct spike: %s",
                            spike["note"],
                        )
                    _append_event(args.events, event)

                # Standalone birth_signal event — per spec
                # (cortex-memory/research/2026-06-25-birth-signal-implementation-spec.md
                # §"Future enhancements" item 4). vault_health embeds the
                # metrics for correlation; the standalone event is the
                # canonical record consumed by downstream tooling. Honor
                # --check-existing so the daily scan can call this
                # unconditionally without producing duplicates.
                try:
                    from metrics.birth_signal import (
                        birth_signal_event_exists_for_date,
                        build_birth_signal_event,
                    )

                    if not (
                        args.check_existing
                        and birth_signal_event_exists_for_date(
                            args.events, today_str,
                        )
                    ):
                        bs_event = build_birth_signal_event(
                            args.vault, now=now,
                            patterns_path=args.vault / "reference" / "birth-signal-patterns.yaml",
                        )
                        _append_event(args.events, bs_event)
                except Exception as exc:  # noqa: BLE001 — never block vault_health
                    logger.warning(
                        "vault_health: birth_signal standalone event skipped (%s)",
                        exc,
                    )
            else:
                print(json.dumps(event))
            return 0
        finally:
            _release_events_lock(lock_dir)

    # Legacy mode: emit partial-metric JSON for ad-hoc inspection.
    out: dict[str, Any] = {
        "total_notes": count_total_notes(args.vault),
    }
    broken_count, _broken = count_broken_wikilinks(args.vault)
    out["broken_wikilinks"] = broken_count
    orphan_count, _orphans = count_orphans(args.vault)
    out["orphan_notes"] = orphan_count

    shadow_dark = count_shadow_and_dark(args.vault)
    out["shadow_orphan_count"] = shadow_dark["shadow_orphan_count"]
    out["truly_dark_count"] = shadow_dark["truly_dark_count"]
    out["frontmatter_parse_failures"] = shadow_dark["frontmatter_parse_failures"]

    # Research note decay: notes older than 60 days with < 2 inbound links.
    out["research_decay_count"] = count_research_decay(args.vault)

    # Decay coverage (Layer 1 blind-spot detection): % of activation-era
    # decayed pool that has been accessed since the cue runner came online.
    out["decay_coverage"] = compute_decay_coverage(args.vault)

    # Rolling pool coverage — real-time view of current decay state.
    # Complementary to the static pool (decay_coverage).
    out["rolling_pool"] = compute_rolling_pool_coverage(args.vault)

    # Behavioral decay: notes with zero access older than 5 days.
    out["access_decay"] = count_access_decay(args.vault)

    # ADR template-adherence (Phase 1 of the structural-monitoring
    # design). Strictly additive; existing fields are unchanged.
    out["template_adherence"] = {
        "adr": _aggregate_adr_template_adherence(args.vault),
    }

    # Fragmentation — same-day Jaccard-tag clusters with wikilink
    # overlap. Design: [[2026-07-29-fragmentation-metric-design]].
    out["fragmentation"] = count_fragmentation_clusters(args.vault)

    if args.thoughts and args.window_start and args.window_end:
        out["wake_type_distribution"] = count_wakes_by_stage(
            args.thoughts, args.window_start, args.window_end
        )
        # Recovery state always uses a full 14-day rolling window,
        # regardless of the short wake window used for wake counting.
        _we = _strip_tz(args.window_end)
        _recovery_ws = _we - timedelta(days=14)
        _recovery_we = _we
        out["recovery_state"] = compute_recovery_state(
            args.vault,
            args.thoughts,
            window_start=_recovery_ws,
            window_end=_recovery_we,
            events_path=args.events,
        )
        if args.index_db is not None and args.index_db.exists():
            try:
                _pr_ws = compute_weighted_sum(args.index_db)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "vault_health: pagerank_linkedness skipped (%s)", exc
                )
            else:
                out["pagerank_linkedness"] = tier_counts(_pr_ws)
    if args.continuous:
        out["continuous_checks"] = compute_continuous_checks(args.vault)
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
