"""Stage C — vault grooming.

Deterministic, model-free maintenance of ``cortex-memory/``. Each
tick performs up to four operations in order:

1. **atomize**     — split notes longer than :data:`BLOATED_LINE_THRESHOLD`
   lines on top-level ``## `` heading boundaries.
2. **archive**     — move dailies older than :data:`STALE_DAILY_DAYS`
   into ``archive/dailies/<year>/``.
3. **dedupe-merge** — collapse pairs of notes that share a slug or whose
   titles are within :data:`FUZZY_TITLE_DISTANCE` Levenshtein edits.
4. **orphan-resolve** — auto-link zero-inbound notes to a single matching
   parent (by frontmatter ``tags:``); queue ambiguous ones to
   ``inner/orphans-pending.md`` for human/thinking review.

Design contract — see
``cortex-memory/research/2026-06-01-memory-worker-extraction-design.md``
§ "Phase 3: Stage C Grooming — Design Input (2026-06-02)" for the
UNION trigger rationale and incremental-cap design.

NO LLM CALLS. All four operations are mechanical and reversible from
the journal. Per-op verifiers (registered with the journal module)
back replay on crash recovery.

Trigger
-------

Stage C runs when ANY of the following is true (UNION, not AND):

  * ``bloated_notes > 0``                   — structural debt
  * ``stale_dailies > 0``                   — structural debt
  * ``decayed_notes_in_window > threshold`` — decay backlog (NEW)
  * ``orphans > 0``                         — graph islands
  * ``broken_wikilinks > 0``                — graph debt

This is the fix for the 82-sleep Stage C drought: the old structural
trigger missed the ~570-note decay backlog accumulating in the vault.

Incremental cap
---------------

Each operation processes at most :data:`DEFAULT_MAX_ITEMS_PER_CATEGORY`
items per tick. The cap keeps wake budget bounded; a 600-item backlog
drains over the next dozen wakes instead of dominating one.

Path conventions
----------------

Like :mod:`stage_b`, all paths resolve relative to the *mind root*
(``~/alice-mind``). The vault lives at ``<mind>/cortex-memory/`` and
the inbox at ``<mind>/inner/notes/``. Helpers from
:mod:`metrics.vault_health` operate on the vault root directly — we
pass ``mind / "cortex-memory"`` when calling into them.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import difflib
import hashlib
import json
import logging
import pathlib
import re
import time
from collections import defaultdict
from typing import Any, Optional

from indexer.yaml_lite import split_frontmatter

from alice_thinking import vault_lock
from core import note_fields
from alice_thinking._frontmatter import (
    render_frontmatter as _fm_render_frontmatter,
    render_kv as _fm_render_kv,
    with_fields,
)

from . import journal as journal_mod
from . import correction_cascade as cascade_mod
from . import correction_cascade_auto_propagate as autoprop_mod
from . import today as today_mod
from . import vault_index
from .vault_index import WIKILINK_RE, Note, VaultIndex


logger = logging.getLogger(__name__)


#: Vault-lock timeout (seconds) for every Stage C mutation. Stage C
#: writes are short — if a holder is sitting on the sidecar for more
#: than this, the lock acquirer raises :class:`vault_lock.VaultLockTimeout`
#: and the per-op loop logs + skips the file. The next cadence tick
#: retries.
#:
#: Tuned to be a little longer than a typical Stage B inbox-drain
#: write (~200 ms) but well under the 30-min cadence so a hung peer
#: doesn't wedge a whole tick.
_LOCK_TIMEOUT_SECONDS = 5.0


# ---------- tunables ----------

#: Default decay-backlog threshold above which Stage C is allowed to
#: run for decay reasons alone. Configurable via
#: ``memory_worker.stage_c.decay_threshold`` in ``alice.config.json``.
DEFAULT_DECAY_THRESHOLD = 50

#: Default per-category processing cap per cycle. Configurable via
#: ``memory_worker.stage_c.max_items_per_category``.
DEFAULT_MAX_ITEMS_PER_CATEGORY = 20

#: A note above this length (in lines) is an atomize candidate. Matches
#: :func:`metrics.vault_health.count_stage_c_candidates`'s default.
BLOATED_LINE_THRESHOLD = 250

#: What a section needs to become a note of its own.
MIN_CHILD_LINES = 15

#: Sections that belong to their note, however long they are.
_STAY_IN_PARENT = frozenset(
    {"abstract", "backlinks", "changelog", "linked notes", "references", "related", "related notes", "see also",
     "sources", "status", "sub-notes", "summary", "tl;dr", "tldr"}
)

#: A file name has 255 bytes, and ``.md``, a number and the lock's name have to fit in too.
_MAX_SLUG = 200

#: Daily older than this many days is an archive candidate.
STALE_DAILY_DAYS = 90

#: A note with ``status: open`` and zero access count older than this
#: many days is a stale-open archive candidate. See the 2026-06-06
#: validation sample (19/20 confirmed genuinely abandoned).
STALE_OPEN_AGE_DAYS = 30

#: Default for :class:`StageCConfig.archive_stale_open_dry_run`. Ships
#: dry-run so the first production run logs the ~69 expected candidates
#: without modifying the vault — Speaking reviews the log before
#: flipping to apply. Flip via
#: ``memory_worker.stage_c.archive_stale_open_dry_run`` in
#: ``alice.config.json``.
DEFAULT_ARCHIVE_STALE_OPEN_DRY_RUN = True

#: Default for :class:`StageCConfig.atomize_disambiguate_on_collision`.
#: When a proposed child slug already exists somewhere in the vault,
#: ships SKIP-on-collision (False): the colliding section is left
#: inline in the parent and a warning is logged. Flip to True to
#: instead generate disambiguated slugs (``{slug}-2``, ``{slug}-3``,
#: …) and force-create the child.
#:
#: Default is SKIP because a cross-vault slug collision is usually a
#: signal that the source was already atomized in a previous run (or
#: by an older path) and re-atomizing would manufacture a *shadow
#: orphan* — two notes with the same slug, where wikilinks only
#: resolve to one. See the 2026-06-07 slug-dedup-recurrence analysis.
#: Flip via ``memory_worker.stage_c.atomize_disambiguate_on_collision``
#: in ``alice.config.json``.
DEFAULT_ATOMIZE_DISAMBIGUATE_ON_COLLISION = False

#: Fuzzy title-match distance for dedupe. A pair of notes whose titles
#: are within this Levenshtein distance (case-insensitive) is treated as
#: a duplicate group. Slug-equality is checked independently and always
#: dedupes regardless of distance.
FUZZY_TITLE_DISTANCE = 3

#: So much of the text has to be the same as well, word for word, before two
#: notes are merged. On a vault of 7,700 notes the real copy had 0.99, and
#: every other pair with a near title 0.41 or less.
SAME_TEXT = 0.9

#: Decay window in days. Matches the design's "7-day window" callout.
DECAY_WINDOW_DAYS = 7

#: Folders within ``cortex-memory/`` that are excluded from grooming
#: candidate sets. Phase 2 expansion (cortex-memory/research/
#: 2026-06-10-decay-phase-2-implementation-spec.md): ``decisions/`` and
#: ``feedback/`` are read-once-referenced — intentionally low-access by
#: design — and shouldn't be groomed for decay. Same as
#: :data:`alice_thinking.memory_worker.stage_d._DECAY_EXCLUDED_TOP_DIRS`
#: so the two passes see the same population.
_EXCLUDED_TOP_DIRS = frozenset(
    {"dailies", "archive", "gh-state", "decisions", "feedback"}
)

#: Files that aren't real notes — mirrors
#: :data:`metrics.vault_health.EXCLUDED_NAMES`.
_EXCLUDED_NAMES = frozenset({"index.md", "README.md", "unresolved.md"})


# ---------- reports + state ----------


@dataclasses.dataclass
class StageCState:
    """Trigger inputs computed before deciding whether to run."""

    bloated_notes: int = 0
    stale_dailies: int = 0
    decayed_notes_in_window: int = 0
    orphans: int = 0
    broken_wikilinks: int = 0


@dataclasses.dataclass
class StageCReport:
    """Counts of mutations performed this tick."""

    atomize: int = 0
    archive: int = 0
    archive_stale_open: int = 0
    dedupe_merge: int = 0
    orphan_resolve: int = 0
    correction_pairs_checked: int = 0
    unpropagated_corrections: int = 0
    auto_propagate_added: int = 0
    auto_propagate_pairs: int = 0
    ran: bool = False

    def to_dict(self) -> dict[str, int]:
        # Mypy/json-friendly: only return the int fields the heartbeat
        # cares about. ``ran`` is exposed separately via :func:`run`.
        return {
            "atomize": self.atomize,
            "archive": self.archive,
            "archive_stale_open": self.archive_stale_open,
            "dedupe_merge": self.dedupe_merge,
            "orphan_resolve": self.orphan_resolve,
            "correction_pairs_checked": self.correction_pairs_checked,
            "unpropagated_corrections": self.unpropagated_corrections,
            "auto_propagate_added": self.auto_propagate_added,
            "auto_propagate_pairs": self.auto_propagate_pairs,
        }


# ---------- path helpers ----------


def _vault_dir(mind: pathlib.Path) -> pathlib.Path:
    return mind / "cortex-memory"


def _archive_dailies_dir(mind: pathlib.Path) -> pathlib.Path:
    return _vault_dir(mind) / "archive" / "dailies"


def _orphans_pending_path(mind: pathlib.Path) -> pathlib.Path:
    return mind / "inner" / "orphans-pending.md"


def _events_jsonl_path(mind: pathlib.Path) -> pathlib.Path:
    return mind / "memory" / "events.jsonl"


def _is_groomable(rel_parts: tuple[str, ...], name: str) -> bool:
    """True if a note under ``cortex-memory/<rel_parts>`` is a
    candidate for atomize / dedupe / orphan operations.

    Mirrors the exclusion rules used by
    :func:`metrics.vault_health.count_stage_c_candidates` — top-level
    dailies/archive/gh-state are off-limits; scaffolding files
    (``index.md`` etc.) are skipped. Hidden directories (``.``) are
    skipped too so ``.obsidian/`` doesn't bleed in.
    """
    if not rel_parts:
        return False
    if rel_parts[0] in _EXCLUDED_TOP_DIRS:
        return False
    if any(part.startswith(".") for part in rel_parts):
        return False
    if name in _EXCLUDED_NAMES:
        return False
    return True


def _groomable(note: Note) -> bool:
    return _is_groomable(note.parts, note.path.name)


def _inbound_from_groomable(index: VaultIndex) -> dict[str, set[str]]:
    """``{slug in lower case: {who links to it}}``, of the notes that are groomed."""
    return index.inbound("groomable", lambda n: (t.lower() for t in n.links), _groomable)


def _inbound(index: VaultIndex) -> dict[str, set[str]]:
    """The same of all notes, dailies and archive too. A slug is there as written and in lower case."""
    return index.inbound("everywhere", lambda n: (x for t in n.links for x in (t, t.lower())))


def _today() -> datetime.date:
    return datetime.date.today()


def _now() -> datetime.datetime:
    return datetime.datetime.now()


def _utc_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_of_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------- vault state collection ----------


def _line_count(note: Note) -> int:
    return note.raw.count(b"\n") + (0 if note.raw.endswith(b"\n") or not note.raw else 1)


def _count_bloated(vault: pathlib.Path, mind: pathlib.Path | None = None) -> int:
    """Count atomization candidates.

    Delegates to :func:`metrics.vault_health.count_stage_c_candidates`
    so ``state.bloated_notes`` and the morning vault-health snapshot
    use the same ARS filter (line > 300 AND heading > 25 AND
    structural_inbound <= 2 AND created > 7 days ago). When ``mind``
    is supplied the cortex-index DB at ``mind/inner/state/cortex-index.db``
    is passed through for the inbound + age gates; otherwise
    ``count_stage_c_candidates`` falls back to its conservative
    line+heading heuristic.
    """
    # Lazy import to avoid a hard dependency at module load — the
    # memory worker starts up in contexts where ``metrics`` may not
    # be on the path.
    from metrics.vault_health import count_stage_c_candidates

    index_db: pathlib.Path | None = None
    if mind is not None:
        candidate = mind / "inner" / "state" / "cortex-index.db"
        if candidate.exists():
            index_db = candidate
    try:
        result = count_stage_c_candidates(vault, index_db_path=index_db)
    except OSError:
        return 0
    return int(result.get("bloated_notes", 0))


def _count_stale_dailies(vault: pathlib.Path, today: datetime.date) -> int:
    dailies = vault / "dailies"
    if not dailies.is_dir():
        return 0
    cutoff = today - datetime.timedelta(days=STALE_DAILY_DAYS)
    cutoff_str = cutoff.isoformat()
    n = 0
    for md in dailies.glob("*.md"):
        stem = md.stem
        if len(stem) >= 10 and stem[:10] < cutoff_str:
            n += 1
    return n


def _count_orphans(index: VaultIndex) -> int:
    """Notes with zero inbound wikilinks, excluding dailies/archive/gh-state.

    This is a Stage C-specific orphan count (matching what
    :func:`orphan_resolve` will iterate over) — we don't use
    :func:`metrics.vault_health.count_orphans` because that one also
    considers aliases, which inflates the count above what Stage C can
    actually resolve via tags."""
    return sum(1 for n in index if _groomable(n) and _is_orphan(n, index))


def _is_orphan(note: Note, index: VaultIndex) -> bool:
    inbound = _inbound(index)
    return note.stem not in inbound and note.stem.lower() not in inbound


def _count_broken_wikilinks(index: VaultIndex) -> int:
    """Wikilink targets that no vault file goes by.

    A file goes by its name, its ``slug:`` and its ``aliases:``, as in
    :func:`metrics.vault_health.count_broken_wikilinks`. We resolve
    case-insensitively and only count
    targets coming from groomable source files — broken links inside
    archived dailies aren't Stage C's problem."""
    names = index.names()
    return sum(1 for n in index if _groomable(n) for t in n.links if t and t.lower() not in names)


def _decay(note: Note, in_degree: int, index: VaultIndex, today: datetime.date) -> float:
    """The note's decay score, 0.0 if it is under the threshold or exempt (phase 2.5: isolated by
    structure, but linked from many notes)."""
    # Lazy import — :mod:`metrics.vault_health` imports stage_d at module load.
    from metrics.vault_health import DEFAULT_DECAY_SCORE_THRESHOLD, compute_decay_score
    from alice_thinking.memory_worker.stage_d import _phase_2_5_exempt

    score = compute_decay_score(
        fm=note.fm, body=note.body, in_degree=in_degree, vault_dir=index.vault, note_path=note.path, today=today
    )
    if score < DEFAULT_DECAY_SCORE_THRESHOLD:
        return 0.0
    if in_degree < 10 and _phase_2_5_exempt(in_degree, index.all_links_degree(note.path)):
        return 0.0
    return score


def _count_decayed_in_window(index: VaultIndex, today: datetime.date) -> int:
    """Phase 2: count groomable notes with continuous decay score
    ``D >= 0.20`` (cortex-memory/research/2026-06-10-decay-phase-2-
    implementation-spec.md).

    Excludes ``dailies/``, ``archive/``, ``gh-state/``, ``decisions/``,
    ``feedback/`` per :data:`_EXCLUDED_TOP_DIRS`.
    """
    inbound = _inbound_from_groomable(index)
    return sum(
        1 for n in index
        if _groomable(n) and _decay(n, len(inbound.get(n.stem.lower(), ())), index, today) > 0
    )


def compute_state(mind: pathlib.Path, index: Optional[VaultIndex] = None) -> StageCState:
    """Snapshot the five trigger signals."""
    vault = _vault_dir(mind)
    index = vault_index.of(vault, index)
    today = _today()
    return StageCState(
        bloated_notes=_count_bloated(vault, mind),
        stale_dailies=_count_stale_dailies(vault, today),
        decayed_notes_in_window=_count_decayed_in_window(index, today),
        orphans=_count_orphans(index),
        broken_wikilinks=_count_broken_wikilinks(index),
    )


@dataclasses.dataclass
class StageCConfig:
    decay_threshold: int = DEFAULT_DECAY_THRESHOLD
    max_items_per_category: int = DEFAULT_MAX_ITEMS_PER_CATEGORY
    #: A cap of its own for some of :data:`STEPS`; the others go by ``max_items_per_category``. 0: not at all.
    max_items: dict[str, int] = dataclasses.field(default_factory=dict)
    #: Dry-run gate for :func:`archive_stale_open`. Ships True; flip to
    #: False to enable real archival after Speaking reviews the dry-run
    #: log of candidate slugs.
    archive_stale_open_dry_run: bool = DEFAULT_ARCHIVE_STALE_OPEN_DRY_RUN
    #: Behavior when :func:`atomize` would create a child note whose
    #: slug already exists anywhere in the vault. False (default) =
    #: SKIP that child, preserve its section inline in the parent,
    #: log a warning. True = generate a disambiguated slug
    #: (``{slug}-2``, etc.) and force-create the child.
    atomize_disambiguate_on_collision: bool = (
        DEFAULT_ATOMIZE_DISAMBIGUATE_ON_COLLISION
    )


    def cap(self, step: str) -> int:
        return max(0, self.max_items.get(step, self.max_items_per_category))


#: What Stage C does, each with a cap in ``memory_worker.stage_c.max_items``.
STEPS = ("atomize", "archive", "corrections", "archive_stale_open", "dedupe_merge", "orphan_resolve")


def should_run_c(state: StageCState, config: StageCConfig) -> bool:
    """UNION trigger: any single non-zero signal is enough."""
    return (
        state.bloated_notes > 0
        or state.stale_dailies > 0
        or state.decayed_notes_in_window > config.decay_threshold
        or state.orphans > 0
        or state.broken_wikilinks > 0
    )


# ---------- atomize ----------


#: What a page says of itself for finding it. A part keeps them all, a merged page its own.
LABELS = ("topics", "kind", "state", "replaced_by", "summary")


def _labels(fm: dict[str, Any]) -> dict[str, Any]:
    """The :data:`LABELS` in ``fm``. The parser leaves the backslash of an escaped quote standing."""
    return {key: v.replace('\\"', '"') if isinstance(v, str) else v for key in LABELS if (v := fm.get(key))}


def _labels_together(pages: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    """What has to change in the :data:`LABELS` of the first of ``pages`` (name, frontmatter) when the others
    become part of it. It gets what it doesn't say itself, and all topics; if it was replaced by one of them,
    it is now what that one is. ``None``: the line goes."""
    names = {name.lower() for name, _fm in pages}
    out: dict[str, Any] = {}
    topics: list[Any] = []
    for _name, fm in pages:
        labels = _labels(fm)
        if str(labels.get("replaced_by") or "").strip("[]").rsplit("/", 1)[-1].lower() in names:
            del labels["replaced_by"]
            labels.pop("state", None)
        if "state" in out:                        # by whom, belongs to it
            labels.pop("replaced_by", None)
        said = labels.pop("topics", [])
        topics += said if isinstance(said, list) else [said]
        out = {**labels, **out}
    if topics:
        out["topics"] = list(dict.fromkeys(topics))
    before = _labels(pages[0][1])
    return {key: out.get(key) for key in LABELS if out.get(key) != before.get(key)}


#: Fitness domain notes are fixed-schedule skill-path writes, not
#: behavioral decay. Exempt from the decay-priority boost so a weekly
#: workout log doesn't get atomized just for sitting at access_count=0.
FITNESS_TAGS = frozenset({"fitness", "workout", "nutrition", "weight"})

#: Cap on the age component of :func:`_decay_priority_score`. A 6-month
#: old decayed note maxes out the age bonus; older notes don't keep
#: climbing.
_DECAY_AGE_CAP = 0.5

#: Atomize threshold relaxation for decay-boosted notes. A decayed note
#: at 0.8 × :data:`BLOATED_LINE_THRESHOLD` lines is still a viable
#: atomization target — recovering its content into hub sections is
#: usually worth a shorter parent. Non-decayed notes still need the
#: full threshold to qualify.
_DECAY_ATOMIZE_FRACTION = 0.8


def _decay_priority_score(
    path: pathlib.Path,
    *,
    vault: pathlib.Path | None = None,
    index: VaultIndex | None = None,
) -> float:
    """Phase 2: priority boost for a decayed note in :func:`atomize`
    selection: its decay score, scaled to ``[0.0, 10.0]`` so that decayed
    notes sort before regular bloated ones (which score 0).

    ``0.0`` for fitness-domain notes (fixed-schedule writes, not
    behavioral decay — see :data:`FITNESS_TAGS`), below the decay
    threshold, and for the well-connected (phase 2.5).

    Without ``vault`` nothing is known of who links to it (worst case for
    the candidate; the folder still dominates for stable folders).
    """
    note = index.get(path) if index is not None else None
    if note is None:
        try:
            note = Note(path, path.relative_to(vault or path.parent).as_posix(), path.read_bytes())
        except OSError:
            return 0.0
    if set(_tags_of(note.fm)) & FITNESS_TAGS:
        return 0.0
    if vault is None and index is None:
        index = VaultIndex(path.parent / ".nothing")
    index = index if index is not None else VaultIndex(vault)
    linked_from = _inbound_from_groomable(index).get(note.stem.lower(), set()) - {note.rel}
    return round(_decay(note, len(linked_from), index, _today()) * 10.0, 4)


def _own_note(title: str, section: str) -> bool:
    return title.strip().lower() not in _STAY_IN_PARENT and section.count("\n") + 1 >= MIN_CHILD_LINES


def _heading_lines(lines: list[str]) -> set[int]:
    """Which lines are ``## `` headings. Not those in a code block: a note split there falls apart."""
    out: set[int] = set()
    fence = ""
    for i, line in enumerate(lines):
        mark = line.lstrip()[:3]
        if fence:
            fence = "" if mark == fence else fence
        elif mark in ("```", "~~~"):
            fence = mark
        elif line.startswith("## "):
            out.add(i)
    return out


def _split_on_headings(body: str) -> list[tuple[str, str]]:
    """Split ``body`` on top-level ``## `` headings.

    Returns a list of ``(heading_title, section_text)`` pairs. The
    pre-heading prologue (if any) is dropped — it stays in the parent.
    ``heading_title`` is the heading line with ``## `` stripped and
    whitespace normalized; ``section_text`` includes the heading line
    itself so the child note preserves its top-level header.
    """
    lines = body.splitlines(keepends=False)
    sections: list[tuple[str, str]] = []
    cur_title: Optional[str] = None
    cur_lines: list[str] = []
    headings = _heading_lines(lines)
    for i, line in enumerate(lines):
        if i in headings:
            if cur_title is not None:
                sections.append((cur_title, "\n".join(cur_lines)))
            cur_title = line[3:].strip()
            cur_lines = [line]
        else:
            if cur_title is not None:
                cur_lines.append(line)
    if cur_title is not None:
        sections.append((cur_title, "\n".join(cur_lines)))
    return sections


def _slugify(title: str) -> str:
    """Turn a heading title into a filesystem-safe slug suffix.

    Lowercase, ASCII alphanumerics + hyphens; runs of non-alphanumerics
    collapse to a single hyphen.
    """
    s = title.lower()
    s = re.sub(r"[^a-z0-9]+", "-", s)
    return s.strip("-") or "section"


def vault_has_slug(vault: pathlib.Path, slug: str) -> bool:
    """Best-effort check: does any ``.md`` file under ``vault`` have a
    stem that matches ``slug`` case-insensitively?

    The check is O(vault): inside a run, ask :meth:`VaultIndex.stems`.
    """
    if not vault.is_dir():
        return False
    target = slug.lower()
    for md in vault.rglob("*.md"):
        if md.stem.lower() == target:
            return True
    return False


def _frontmatter_render(fm: dict[str, Any]) -> str:
    """Render a frontmatter dict back into YAML-ish lines.

    Same flat key/value shape :mod:`indexer.yaml_lite` parses. Order:
    the keys we care about most come first (title/tags/created/updated),
    then everything else in insertion order. We intentionally don't
    re-parse the original YAML — Stage C only writes flat keys.

    Lint-safe: scalar values containing an internal ``:`` are quoted;
    empty list items filtered; newline always emitted before closing
    fence. See :mod:`alice_thinking._frontmatter` and task-0617.
    """
    return _fm_render_frontmatter(
        fm,
        preferred_keys=(
            "title",
            "tags",
            "created",
            "updated",
            "last_accessed",
            "access_count",
        ),
    )


def _render_kv(key: str, val: Any) -> str:
    """Legacy single-line renderer kept for callers outside the render pipeline.

    New code should use :func:`_frontmatter_render`. This shim preserves
    the historical ``str`` return shape (single-line, unquoted scalars)
    while routing through the lint-safe helpers.
    """
    lines = _fm_render_kv(key, val)
    return "\n".join(lines) if lines else ""


def atomize(
    mind: pathlib.Path,
    max_items: int,
    journal_path: Optional[pathlib.Path],
    *,
    disambiguate_on_collision: bool = DEFAULT_ATOMIZE_DISAMBIGUATE_ON_COLLISION,
    index: Optional[VaultIndex] = None,
) -> int:
    """Split bloated notes on top-level ``## `` boundaries.

    Returns the count of parent notes atomized this cycle.

    ``disambiguate_on_collision`` controls behavior when a proposed
    child slug already exists somewhere in the vault — see
    :data:`DEFAULT_ATOMIZE_DISAMBIGUATE_ON_COLLISION` for the
    rationale behind the SKIP-by-default policy.
    """
    if max_items <= 0:
        return 0
    vault = _vault_dir(mind)
    index = vault_index.of(vault, index)
    today_iso = _today().isoformat()
    processed = 0

    # Who has which slug. We mutate it as new children are written so two
    # source notes processed in the same tick can't collide with each
    # other's freshly-written children. (Within one source note the
    # existing same-dir clobber loop already serializes sibling sections.)
    slug_index = dict(index.stems())

    # Phase 3: decay-priority ordering. Zero-access notes get a boost
    # so they sort ahead of regular bloated notes within one tick's
    # cap, and they qualify at a relaxed line-count threshold (the
    # feedback-loop bet: surfacing decayed content as standalone notes
    # is worth atomizing slightly-shorter parents).
    candidates = [n for n in index if _groomable(n) and _line_count(n) > BLOATED_LINE_THRESHOLD * _DECAY_ATOMIZE_FRACTION]
    scored = [(n, _decay_priority_score(n.path, index=index)) for n in candidates]
    scored.sort(key=lambda t: (-t[1], str(t[0].path)))

    for note, decay_boost in scored:
        md = note.path
        if processed >= max_items:
            break
        # Per-note experiment-anchor exemption. Notes flagged with
        # ``experiment_anchor: true`` are protected from atomization so
        # ongoing experiments keep stable anchor slugs and inbound
        # wikilinks. See 2026-08-03 higher-dose-erosion-prevention
        # protocol. String compare because ``split_frontmatter`` does
        # not YAML-coerce booleans.
        if note.fm.get("derived_from"):
            continue                              # a piece already
        if str(note.fm.get("experiment_anchor") or "").lower() == "true":
            logger.info(
                "stage_c atomize-exempt-experiment-anchor: %s",
                md.relative_to(vault),
            )
            continue
        if not decay_boost and _line_count(note) <= BLOATED_LINE_THRESHOLD:
            continue

        # Hold the source EXCLUSIVE lock from read through parent
        # rewrite. This is the structural fix for the
        # "thinking-appends-while-we're-splitting" race the design
        # doc §6 calls out: while we hold the sidecar, thinking
        # blocks; by the time it gets the lock, the source has been
        # rewritten to the pointer-only stub. Lock ordering is
        # source-first then children-in-path-order, both alphabetical
        # against any sibling locker, so no deadlock with another
        # atomize-style operation hitting the same directory.
        #
        # The :func:`vault_lock.acquire` call is a ``@contextmanager``,
        # so the timeout fires on ``__enter__`` (entering ``with``),
        # not on the call itself — the try/except wraps the ``with``.
        try:
            with vault_lock.acquire(
                md,
                mode=vault_lock.LockMode.EXCLUSIVE,
                timeout=_LOCK_TIMEOUT_SECONDS,
            ):
                if _atomize_one(
                    md,
                    vault=vault,
                    today_iso=today_iso,
                    journal_path=journal_path,
                    slug_index=slug_index,
                    disambiguate_on_collision=disambiguate_on_collision,
                    index=index,
                ):
                    processed += 1
        except (OSError, vault_lock.VaultLockTimeout) as exc:
            logger.warning("stage_c atomize: %s left as it is: %s", md, exc)
            continue
    return processed


def _atomize_one(
    md: pathlib.Path,
    *,
    vault: pathlib.Path,
    today_iso: str,
    journal_path: Optional[pathlib.Path],
    slug_index: dict[str, pathlib.Path],
    disambiguate_on_collision: bool,
    index: Optional[VaultIndex] = None,
) -> bool:
    """Atomize a single note. Caller holds the EXCLUSIVE lock on
    ``md``. Returns True on a successful split, False on read failure
    / no-headings / write failure / all-sections-collided.

    Extracted so the try/except VaultLockTimeout in :func:`atomize`
    cleanly wraps the ``with vault_lock.acquire(...)`` without
    duplicating the per-note body.

    ``slug_index`` is mutated as new children are created so subsequent
    sub-notes in the same atomize pass see them. ``disambiguate_on_collision``
    selects between SKIP-and-inline (default, False) and force-create-
    with-numeric-suffix (True) when a proposed child slug already
    exists somewhere in the vault.
    """
    try:
        text = md.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("stage_c atomize: read failed for %s: %s", md, exc)
        return False
    fm, body = split_frontmatter(text)
    every_section = _split_on_headings(body)
    sections = [(title, part) for title, part in every_section if _own_note(title, part)]
    if not sections or len(every_section) < 2:
        # One section is the note itself: split off, it would be split again
        # in the next run, and again.
        logger.info(
            "stage_c atomize-skipped-no-headings: %s has no ## sections to split off",
            md.relative_to(vault),
        )
        return False

    parent_slug = md.stem
    parent_title = fm.get("title") or parent_slug
    children_rel: list[str] = []
    child_writes: list[tuple[pathlib.Path, str]] = []
    # slug → human-readable title, populated as children are built;
    # used to render the ``## Sub-notes`` bullets on the parent and to
    # sort them alphabetically per the parent-link-update protocol
    # (cortex-memory/research/2026-06-09-atomization-parent-link-update.md).
    child_titles: dict[str, str] = {}
    # Sections whose slug already lives somewhere in the vault and
    # where ``disambiguate_on_collision`` is False. We keep them inline
    # in the parent rather than atomize them out — losing their
    # content would be the worst possible failure mode.
    # They stay in the order they had, with the sections that belong to it.
    stay = {i for i, (title, part) in enumerate(every_section) if not _own_note(title, part)}
    # Build child files first so we can journal them with their final paths.
    for at, (title, section_text) in enumerate(every_section):
        if at in stay:
            continue
        child_slug = f"{parent_slug}-{_slugify(title)}"[:_MAX_SLUG].rstrip("-")
        child_path = md.parent / f"{child_slug}.md"
        # Don't clobber an existing file; suffix until unique.
        suffix = 2
        while child_path.exists() and child_path.resolve() != md.resolve():
            child_slug = f"{f'{parent_slug}-{_slugify(title)}'[:_MAX_SLUG].rstrip('-')}-{suffix}"
            child_path = md.parent / f"{child_slug}.md"
            suffix += 1

        # Vault-wide slug-uniqueness pre-flight. The same-directory
        # ``.exists()`` check above only catches clobbers; a note with
        # the same stem in a DIFFERENT folder produces a shadow orphan
        # (wikilinks resolve by slug regardless of folder, so the
        # newcomer becomes unreachable). See 2026-06-07 slug-dedup
        # recurrence analysis.
        collision_key = child_slug.lower()
        if collision_key in slug_index:
            existing_path = slug_index[collision_key]
            try:
                existing_rel = existing_path.relative_to(vault)
            except ValueError:
                existing_rel = existing_path
            if disambiguate_on_collision:
                disamb_suffix = 2
                while True:
                    candidate_slug = f"{child_slug}-{disamb_suffix}"
                    candidate_path = md.parent / f"{candidate_slug}.md"
                    if (
                        candidate_slug.lower() not in slug_index
                        and not candidate_path.exists()
                    ):
                        break
                    disamb_suffix += 1
                logger.info(
                    "stage_c atomize-slug-disambiguated: %s section %r -> %s "
                    "(collision with %s)",
                    md.relative_to(vault),
                    title,
                    candidate_slug,
                    existing_rel,
                )
                child_slug = candidate_slug
                child_path = candidate_path
            else:
                logger.warning(
                    "stage_c atomize-skipped-slug-collision: slug %r already "
                    "exists (would create duplicate of %s) — leaving section "
                    "%r inline in %s",
                    child_slug,
                    existing_rel,
                    title,
                    md.relative_to(vault),
                )
                stay.add(at)
                continue

        child_fm: dict[str, Any] = {
            "title": f"{parent_title}: {title}",
            "tags": fm.get("tags", []),
            "created": fm.get("created", today_iso),
            "updated": today_iso,
            "derived_from": parent_slug,
            **_labels(fm),
            **note_fields.read(fm).as_dict(),
        }
        if isinstance(child_fm["tags"], str):
            child_fm["tags"] = [child_fm["tags"]]
        # Child body = section content + a ``## Related`` block pointing
        # back at the parent. The backlink closes the parent↔child loop
        # so children aren't structural orphans (parent-link-update
        # protocol step 4).
        child_body = (
            section_text.strip()
            + "\n\n## Related\n\n"
            + f"- [[{parent_slug}]] — {parent_title}\n"
        )
        child_writes.append(
            (child_path, _frontmatter_render(child_fm) + "\n" + child_body)
        )
        children_rel.append(str(child_path.relative_to(vault)))
        child_titles[child_slug] = title
        # Reserve the slug so a later sibling section in this same
        # atomize pass can't collide with it.
        slug_index[child_slug.lower()] = child_path

    # If literally every section collided and we're in SKIP mode,
    # there's nothing to atomize — leave the source unchanged so the
    # next tick can either re-evaluate against a freshly-groomed vault
    # or surface the collision via a separate cleanup pass.
    if not children_rel:
        logger.warning(
            "stage_c atomize-aborted-all-collisions: every section of %s "
            "collides with an existing vault slug; source left unchanged",
            md.relative_to(vault),
        )
        return False

    # Parent rewrite — replace the body with wikilinks. Keep the original
    # frontmatter intact (atomize is structural, not editorial); bump ``updated``.
    parent_body_lines: list[str] = []
    # Preserve any pre-first-heading prologue from the original body —
    # that content has nowhere else to live.
    body_lines = body.splitlines()
    prologue = "\n".join(body_lines[:min(_heading_lines(body_lines))]).strip()
    if prologue:
        parent_body_lines.append(prologue)
        parent_body_lines.append("")
    # ``## Sub-notes`` replaces the old ``## Sections`` block. Bullets
    # render as ``- [[slug]] — title`` (sorted alphabetically by slug
    # per parent-link-update protocol step 5) so a reader of the parent
    # can navigate to each child with its title visible. The intro line
    # is the canonical Stage-C-grooming marker described in the design.
    parent_body_lines.append("## Sub-notes")
    parent_body_lines.append("")
    parent_body_lines.append(
        "The following notes were atomized from this parent during Stage C grooming:"
    )
    parent_body_lines.append("")
    sub_note_bullets = [
        f"- [[{pathlib.Path(child_rel).stem}]] — "
        f"{child_titles.get(pathlib.Path(child_rel).stem, pathlib.Path(child_rel).stem)}"
        for child_rel in children_rel
    ]
    for bullet in sorted(sub_note_bullets):
        parent_body_lines.append(bullet)
    # What stays, after the list, so the parent still reads top-to-bottom.
    for _name, section_text in (every_section[i] for i in sorted(stay)):
        parent_body_lines.append("")
        parent_body_lines.append(section_text.rstrip("\n"))
    new_parent_text = with_fields(
        text, {"updated": today_iso}, body="\n" + "\n".join(parent_body_lines) + "\n"
    )

    # Journal BEFORE the write.
    original_sha = _sha256_of_text(text)
    entry = None
    if journal_path is not None:
        entry = journal_mod.append(
            journal_path,
            op="atomize",
            source=str(md.relative_to(vault)),
            targets=children_rel,
            detail={
                "parent": parent_slug,
                "children": [pathlib.Path(c).stem for c in children_rel],
                "original_content_sha": original_sha,
            },
        )

    try:
        # Children are new files in the same directory; lock each
        # individually so a concurrent atomize on a different parent
        # that would land at the same child name (rare collision)
        # serializes too.
        for child_path, child_text in child_writes:
            with vault_lock.acquire(
                child_path,
                mode=vault_lock.LockMode.EXCLUSIVE,
                timeout=_LOCK_TIMEOUT_SECONDS,
            ):
                child_path.write_text(child_text, encoding="utf-8")
        # Parent rewrite happens under the source lock the caller holds —
        # no extra acquire needed.
        md.write_text(new_parent_text, encoding="utf-8")
    except (OSError, vault_lock.VaultLockTimeout) as exc:
        logger.warning("stage_c atomize: write failed for %s: %s", md, exc)
        return False

    if index is not None:
        index.refresh(md, *(child for child, _text in child_writes))
    if journal_path is not None and entry is not None:
        journal_mod.commit(journal_path, entry.journal_id)
    return True


# ---------- archive ----------


def _rewrite_wikilinks_in_file(
    path: pathlib.Path,
    old_slug: str,
    new_slug: str,
) -> bool:
    """Rewrite ``[[old_slug]]`` (and aliased/folder-qualified forms) to
    ``[[new_slug]]`` inside ``path``. Returns True if the file changed.

    Conservative — only rewrites the slug portion, leaving any
    ``#anchor`` and ``|alias`` parts alone.

    Acquires an EXCLUSIVE :func:`vault_lock` on ``path`` for the
    read-modify-write window — these calls reach into arbitrary
    referrer files across the vault during archive/dedupe, so each
    one must serialize against a thinking-side write to the same
    file. Returns False on lock timeout (treated as "skip this
    referrer, the next cycle picks it up").
    """
    try:
        with vault_lock.acquire(
            path,
            mode=vault_lock.LockMode.EXCLUSIVE,
            timeout=_LOCK_TIMEOUT_SECONDS,
        ):
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                return False

            def repl(match: re.Match[str]) -> str:
                target = match.group(1).strip()
                base = target.rsplit("/", 1)[-1]
                if base != old_slug:
                    return match.group(0)
                # Reconstruct with the new slug. Anchor / alias survive
                # in match.group(0) — we replace only the slug section.
                full = match.group(0)
                return full.replace(target, new_slug, 1)

            new_text = WIKILINK_RE.sub(repl, text)
            if new_text != text:
                path.write_text(new_text, encoding="utf-8")
                return True
            return False
    except vault_lock.VaultLockTimeout as exc:
        logger.warning(
            "stage_c wikilink-rewrite: lock timeout on %s: %s", path, exc
        )
        return False


def archive(
    mind: pathlib.Path,
    max_items: int,
    journal_path: Optional[pathlib.Path],
    today: Optional[datetime.date] = None,
    index: Optional[VaultIndex] = None,
) -> int:
    """Move stale dailies into ``archive/dailies/<year>/`` and rewrite
    wikilinks that pointed at them.

    Returns the count of dailies archived this cycle.
    """
    vault = _vault_dir(mind)
    dailies = vault / "dailies"
    if max_items <= 0 or not dailies.is_dir():
        return 0

    index = vault_index.of(vault, index)
    today = today or _today()
    cutoff = today - datetime.timedelta(days=STALE_DAILY_DAYS)
    cutoff_str = cutoff.isoformat()
    processed = 0

    archive_root = _archive_dailies_dir(mind)
    for md in sorted(dailies.glob("*.md")):
        if processed >= max_items:
            break
        stem = md.stem
        if len(stem) < 10 or stem[:10] >= cutoff_str:
            continue
        # Filename year prefix is YYYY. We rely on the canonical
        # naming convention; anything else is skipped.
        year = stem[:4]
        if not year.isdigit():
            continue
        dst_dir = archive_root / year
        dst_dir.mkdir(parents=True, exist_ok=True)
        dst = dst_dir / md.name
        if dst.exists():
            logger.info(
                "stage_c archive: destination already exists, skipping %s",
                md.relative_to(vault),
            )
            continue

        # Find inbound wikilinks across the vault that point at this slug.
        new_slug = f"archive/dailies/{year}/{md.stem}"
        wikilink_updates = [
            {"file": n.rel, "old": md.stem, "new": new_slug}
            for n in index.saying(f"[[{md.stem}") if n.path != md and not n.elsewhere
        ]

        original_text = ""
        try:
            original_text = md.read_text(encoding="utf-8")
        except OSError:
            pass

        entry = None
        if journal_path is not None:
            entry = journal_mod.append(
                journal_path,
                op="archive",
                source=str(md.relative_to(vault)),
                targets=[str(dst.relative_to(vault))],
                detail={
                    "src": str(md.relative_to(vault)),
                    "dst": str(dst.relative_to(vault)),
                    "wikilink_updates": wikilink_updates,
                    "src_sha": _sha256_of_text(original_text),
                },
            )

        # Lock both endpoints of the rename. Path-order acquisition
        # (alphabetical) avoids deadlock against any other archive-style
        # op touching the same files. ``dst`` doesn't exist yet — that's
        # fine, :func:`vault_lock.acquire` attaches the lock to a
        # sidecar created on demand.
        rename_paths = sorted([md, dst])
        try:
            with vault_lock.acquire(
                rename_paths[0],
                mode=vault_lock.LockMode.EXCLUSIVE,
                timeout=_LOCK_TIMEOUT_SECONDS,
            ), vault_lock.acquire(
                rename_paths[1],
                mode=vault_lock.LockMode.EXCLUSIVE,
                timeout=_LOCK_TIMEOUT_SECONDS,
            ):
                md.rename(dst)
        except vault_lock.VaultLockTimeout as exc:
            logger.warning(
                "stage_c archive: lock timeout on rename %s -> %s: %s",
                md,
                dst,
                exc,
            )
            continue
        except OSError as exc:
            logger.warning("stage_c archive: rename failed %s -> %s: %s", md, dst, exc)
            continue

        for upd in wikilink_updates:
            target_path = vault / upd["file"]
            _rewrite_wikilinks_in_file(target_path, upd["old"], upd["new"])
        index.refresh(md, dst, *(vault / upd["file"] for upd in wikilink_updates))

        if journal_path is not None and entry is not None:
            journal_mod.commit(journal_path, entry.journal_id)
        processed += 1
    return processed


# ---------- archive-stale-open ----------


def _daily_path_for(mind: pathlib.Path, day: datetime.date) -> pathlib.Path:
    return mind / "cortex-memory" / "dailies" / f"{day.isoformat()}.md"


def _ensure_daily_for(mind: pathlib.Path, day: datetime.date) -> pathlib.Path:
    """Create today's daily from the canonical template if missing.

    Mirrors :func:`stage_b._ensure_daily` — keeping the helper local
    avoids a cross-module import for a single call site.
    """
    path = _daily_path_for(mind, day)
    if path.is_file():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    iso = day.isoformat()
    template = (
        "---\n"
        f"title: {iso}\n"
        "tags: [daily]\n"
        f"created: {iso}\n"
        f"updated: {iso}\n"
        f"last_accessed: {iso}\n"
        "access_count: 0\n"
        "---\n"
        "\n"
        f"# {iso}\n"
        "\n"
    )
    path.write_text(template, encoding="utf-8")
    return path


def _append_daily_line(mind: pathlib.Path, day: datetime.date, line: str) -> None:
    """Append ``line`` (without trailing newline) to today's daily."""
    path = _ensure_daily_for(mind, day)
    existing = path.read_text(encoding="utf-8")
    if existing and not existing.endswith("\n"):
        existing += "\n"
    path.write_text(existing + line + "\n", encoding="utf-8")


def archive_stale_open(
    mind: pathlib.Path,
    max_items: int,
    journal_path: Optional[pathlib.Path],
    *,
    today: Optional[datetime.date] = None,
    dry_run: bool = DEFAULT_ARCHIVE_STALE_OPEN_DRY_RUN,
    index: Optional[VaultIndex] = None,
) -> int:
    """Flip ``status: open`` to ``status: archived`` on stale, unread notes.

    Selection rule (UNION of all three):

    * ``status: open`` (case-insensitive frontmatter value)
    * ``access_count`` is 0, absent, or non-numeric
    * ``created`` is more than :data:`STALE_OPEN_AGE_DAYS` days ago

    With ``dry_run=True`` (the default), candidates are counted and
    logged via :mod:`logger`, but neither frontmatter nor the daily is
    mutated. With ``dry_run=False`` the rule rewrites frontmatter (sets
    ``status: archived``, bumps ``updated``) and appends one bullet to
    today's daily per archived note. Idempotent: a note whose status
    has already been set to ``archived`` falls out of the candidate
    set and is skipped on subsequent ticks.

    Returns the count of candidates handled this cycle (matched, in
    dry-run; mutated, in apply). Capped at ``max_items``.
    """
    vault = _vault_dir(mind)
    if max_items <= 0 or not vault.is_dir():
        return 0

    index = vault_index.of(vault, index)
    today = today or _today()
    cutoff = today - datetime.timedelta(days=STALE_OPEN_AGE_DAYS)
    today_iso = today.isoformat()

    processed = 0
    for note in filter(_groomable, index):
        if processed >= max_items:
            break
        md, fm = note.path, note.fm
        status = str(fm.get("status") or "").strip().lower()
        if status != "open":
            continue
        try:
            ac = int(fm.get("access_count") or 0)
        except (TypeError, ValueError):
            ac = 0
        if ac != 0:
            continue
        created = _parse_created_date(fm.get("created"))
        if created is None or created > cutoff:
            continue

        rel = str(md.relative_to(vault))
        created_str = created.isoformat()
        if dry_run:
            logger.info(
                "stage_c archive-stale-open[dry-run]: candidate %s "
                "(status=open, access_count=0, created=%s)",
                rel,
                created_str,
            )
            processed += 1
            continue

        original_sha = _sha256_of_text(note.text)

        entry = None
        if journal_path is not None:
            entry = journal_mod.append(
                journal_path,
                op="archive-stale-open",
                source=rel,
                targets=[rel],
                detail={
                    "src": rel,
                    "src_sha": original_sha,
                    "created": created_str,
                    "rule": "stale-open-cleanup",
                },
            )

        try:
            with vault_lock.acquire(
                md,
                mode=vault_lock.LockMode.EXCLUSIVE,
                timeout=_LOCK_TIMEOUT_SECONDS,
            ):
                text = md.read_text(encoding="utf-8")
                md.write_text(with_fields(text, {"status": "archived", "updated": today_iso}), encoding="utf-8")
        except (OSError, vault_lock.VaultLockTimeout) as exc:
            logger.warning(
                "stage_c archive-stale-open: write failed for %s: %s",
                rel,
                exc,
            )
            continue

        daily_line = (
            f"- Archived {md.stem} "
            f"(status: open, access_count: 0, created: {created_str}) "
            f"— stale-open-cleanup"
        )
        try:
            _append_daily_line(mind, today, daily_line)
        except OSError as exc:
            logger.warning(
                "stage_c archive-stale-open: daily-append failed for %s: %s",
                rel,
                exc,
            )

        if journal_path is not None and entry is not None:
            journal_mod.commit(journal_path, entry.journal_id)
        index.refresh(md, _daily_path_for(mind, today))
        processed += 1

    return processed


# ---------- dedupe-merge ----------


def _levenshtein(a: str, b: str) -> int:
    """Standard DP Levenshtein. Small strings only — vault titles are
    short, this is fine for O(n*m) where n,m < ~80 chars."""
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            cur[j] = min(
                cur[j - 1] + 1,        # insertion
                prev[j] + 1,           # deletion
                prev[j - 1] + cost,    # substitution
            )
        prev = cur
    return prev[-1]


def _parse_created_date(raw: Any) -> Optional[datetime.date]:
    if raw is None:
        return None
    s = str(raw).strip()
    if len(s) < 10:
        return None
    try:
        return datetime.date.fromisoformat(s[:10])
    except ValueError:
        return None


def _near(titles: list[str]) -> dict[int, list[int]]:
    """``{i: [j, ...]}``, ``i < j``, for all titles less than :data:`FUZZY_TITLE_DISTANCE` edits apart.

    Compared each with each, this alone took longer than a run may. So: cut a title into as many
    parts as the distance. Fewer edits leave one part whole, and at most so far from its place. Only
    titles that share a part there are compared.
    """
    reach = FUZZY_TITLE_DISTANCE - 1
    parts: dict[tuple[int, int, str], list[int]] = defaultdict(list)

    def cuts(length: int) -> list[tuple[int, int]]:
        at = [length * k // FUZZY_TITLE_DISTANCE for k in range(FUZZY_TITLE_DISTANCE + 1)]
        return list(zip(at, at[1:]))

    out: dict[int, list[int]] = defaultdict(list)
    for i in sorted(range(len(titles)), key=lambda i: len(titles[i])):
        title = titles[i]
        maybe: set[int] = set()
        for length in range(max(0, len(title) - reach), len(title) + 1):
            for k, (start, end) in enumerate(cuts(length)):
                for off in range(-reach, reach + 1):
                    if 0 <= start + off and end + off <= len(title):
                        maybe.update(parts.get((length, k, title[start + off:end + off]), ()))
        for j in maybe:
            if _levenshtein(title, titles[j]) < FUZZY_TITLE_DISTANCE:
                out[min(i, j)].append(max(i, j))
        for k, (start, end) in enumerate(cuts(len(title))):
            parts[(len(title), k, title[start:end])].append(i)
    return out


def _dedupe_groups(notes: list[Note]) -> list[list[Note]]:
    """Notes that may be the same: (a) of one file name, (b) with nearly one title.

    Returns a list of groups, each of length >= 2. A note belongs to at
    most one group. Whether they *are* the same is for :func:`_same_note`.
    """
    by_stem: dict[str, list[Note]] = defaultdict(list)
    for note in notes:
        by_stem[note.stem.lower()].append(note)

    groups = [group for group in by_stem.values() if len(group) >= 2]
    titled = [(group[0], title) for group in by_stem.values()
              if len(group) == 1 and (title := _title(group[0]))]

    near = _near([title for _note, title in titled])
    used: set[int] = set()
    for i in range(len(titled)):
        if i in used:
            continue
        cluster = [i, *sorted(j for j in near.get(i, ()) if j not in used)]
        if len(cluster) >= 2:
            used.update(cluster)
            groups.append([titled[k][0] for k in cluster])
    return groups


def _title(note: Note) -> str:
    return str(note.fm.get("title") or note.stem).strip().lower()


def _same_note(a: Note, b: Note) -> bool:
    """Is it the same thing written down twice? A like title says little: "night 7" and "night 9", the
    same report of two days, and any two sections called "Open questions" are near as well. So the
    numbers in the titles have to be equal, the texts nearly, and the rings too: a note never becomes
    part of one that others may see, or fewer (``docs/components/note_owner.md``)."""
    if not note_fields.read(a.fm).same_ring(note_fields.read(b.fm)):
        return False
    if re.findall(r"\d+", _title(a)) != re.findall(r"\d+", _title(b)):
        return False
    texts = difflib.SequenceMatcher(None, a.body.split(), b.body.split(), autojunk=False)
    return texts.quick_ratio() >= SAME_TEXT and texts.ratio() >= SAME_TEXT


def _pick_canonical(
    group: list[Note],
    inbound: dict[str, set[str]],
) -> Note:
    """Canonical = oldest ``created:``; tie-break on inbound link count;
    final tie-break on alphabetical slug."""

    def sort_key(note: Note) -> tuple[str, int, str]:
        created = _parse_created_date(note.fm.get("created"))
        created_str = created.isoformat() if created else "9999-99-99"
        # Negative inbound count so MORE inbound sorts earlier (canonical).
        inbound_count = len(inbound.get(note.stem, set()) | inbound.get(note.stem.lower(), set()))
        return (created_str, -inbound_count, note.stem)

    return sorted(group, key=sort_key)[0]


def dedupe_merge(
    mind: pathlib.Path,
    max_items: int,
    journal_path: Optional[pathlib.Path],
    *,
    index: Optional[VaultIndex] = None,
) -> int:
    """Merge notes that were written down twice (:func:`_same_note`).

    Returns the count of duplicate notes consumed (not the number of
    groups). Each group of N produces N-1 deletes.
    """
    if max_items <= 0:
        return 0
    vault = _vault_dir(mind)
    index = vault_index.of(vault, index)
    today_iso = _today().isoformat()
    inbound = _inbound(index)

    processed = 0
    for group in _dedupe_groups(list(filter(_groomable, index))):
        if processed >= max_items:
            break
        first = _pick_canonical(group, inbound)
        # One that a page of the second folder names stays: that link would lead nowhere.
        duplicates = [n.path for n in group if n is not first and not index.named_elsewhere(n) and _same_note(first, n)]
        duplicates = duplicates[: max_items - processed]
        if not duplicates:
            continue
        canonical = first.path

        # Acquire EXCLUSIVE locks on canonical + every duplicate up
        # front, in path order. This prevents another writer (thinking,
        # a concurrent worker tick) from mutating any of these files
        # between our reads and the merged-write/unlink. Path-order
        # acquisition keeps multiple dedupe-merge calls deadlock-free
        # when they pick overlapping groups.
        all_paths = sorted({canonical, *duplicates})
        try:
            with contextlib.ExitStack() as stack:
                for p in all_paths:
                    stack.enter_context(
                        vault_lock.acquire(
                            p,
                            mode=vault_lock.LockMode.EXCLUSIVE,
                            timeout=_LOCK_TIMEOUT_SECONDS,
                        )
                    )

                try:
                    canon_text = canonical.read_text(encoding="utf-8")
                except OSError as exc:
                    logger.warning(
                        "stage_c dedupe: canonical read failed %s: %s",
                        canonical,
                        exc,
                    )
                    continue
                canon_fm, canon_body = split_frontmatter(canon_text)

                merged_slugs: list[str] = []
                whose = note_fields.read(canon_fm)
                merged_sections: list[str] = []
                pages = [(canonical.stem, canon_fm)]
                wikilink_updates: list[dict[str, str]] = []

                for dup in duplicates:
                    try:
                        dup_text = dup.read_text(encoding="utf-8")
                    except OSError as exc:
                        logger.warning(
                            "stage_c dedupe: dup read failed %s: %s", dup, exc
                        )
                        continue
                    dup_fm, dup_body = split_frontmatter(dup_text)
                    if not whose.same_ring(note_fields.read(dup_fm)):
                        continue                  # changed meanwhile
                    dup_created = str(dup_fm.get("created", "unknown"))
                    section = (
                        f"\n## Merged from {dup.stem} ({dup_created})"
                        f"{note_fields.named(note_fields.read(dup_fm), note_fields.owner_names(mind))}\n\n"
                        f"{dup_body.strip()}\n"
                    )
                    whose = note_fields.added_to(whose, note_fields.read(dup_fm))
                    merged_sections.append(section)
                    merged_slugs.append(dup.stem)
                    pages.append((dup.stem, dup_fm))

                    # Wikilinks across vault pointing at duplicate → canonical.
                    wikilink_updates += [
                        {"file": n.rel, "old": dup.stem, "new": canonical.stem}
                        for n in index.saying(f"[[{dup.stem}") if n.path not in (canonical, dup) and not n.elsewhere
                    ]

                if not merged_slugs:
                    continue

                # Bump canonical frontmatter, append merged sections.
                try:
                    ac = int(canon_fm.get("access_count") or 0)
                except (TypeError, ValueError):
                    ac = 0
                new_canon_text = with_fields(
                    note_fields.stamped(canon_text, whose) if whose else canon_text,
                    {**_labels_together(pages),
                     "updated": today_iso, "last_accessed": today_iso, "access_count": ac + 1},
                    body="\n" + canon_body.strip("\n") + "\n" + "".join(merged_sections),
                )

                entry = None
                if journal_path is not None:
                    entry = journal_mod.append(
                        journal_path,
                        op="dedupe-merge",
                        source=str(canonical.relative_to(vault)),
                        targets=[str(canonical.relative_to(vault))],
                        detail={
                            "canonical": canonical.stem,
                            "merged": merged_slugs,
                            "wikilink_updates": wikilink_updates,
                        },
                    )

                try:
                    canonical.write_text(new_canon_text, encoding="utf-8")
                    for dup in duplicates:
                        if dup.stem in merged_slugs and dup.exists():
                            dup.unlink()
                except OSError as exc:
                    logger.warning(
                        "stage_c dedupe: write/unlink failed: %s", exc
                    )
                    continue
        except vault_lock.VaultLockTimeout as exc:
            logger.warning(
                "stage_c dedupe: lock timeout on canonical=%s duplicates=%s: %s",
                canonical,
                [d.stem for d in duplicates],
                exc,
            )
            continue

        # Referrer rewrites happen outside the canonical-group locks —
        # ``_rewrite_wikilinks_in_file`` acquires its own per-file lock.
        for upd in wikilink_updates:
            target_path = vault / upd["file"]
            _rewrite_wikilinks_in_file(target_path, upd["old"], upd["new"])
        index.refresh(canonical, *duplicates, *(vault / upd["file"] for upd in wikilink_updates))

        if journal_path is not None and entry is not None:
            journal_mod.commit(journal_path, entry.journal_id)

        processed += len(merged_slugs)
    return processed


# ---------- orphan-resolve ----------


def _tags_of(fm: dict[str, Any]) -> list[str]:
    raw = fm.get("tags")
    if isinstance(raw, list):
        return [str(t).strip().lower() for t in raw if str(t).strip()]
    if isinstance(raw, str) and raw.strip():
        return [raw.strip().lower()]
    return []


_PARENT_FOLDERS = ("projects", "reference", "people")

#: So many orphans wait in ``inner/orphans-pending.md`` for somebody to look at them, not more.
MAX_PENDING = 100


def _parent_candidates(vault: pathlib.Path, tag: str) -> list[pathlib.Path]:
    out: list[pathlib.Path] = []
    for folder in _PARENT_FOLDERS:
        candidate = vault / folder / f"{tag}.md"
        if candidate.is_file():
            out.append(candidate)
    return out


def _append_linked_notes_section(parent: pathlib.Path, link_line: str) -> bool:
    """Append ``link_line`` (no trailing newline) under a
    ``## Linked notes`` section in ``parent``. Creates the section if
    missing. Idempotent: returns False if the exact line already exists
    anywhere in the file.

    Holds an EXCLUSIVE :func:`vault_lock` on ``parent`` for the
    read-modify-write window so a thinking-side append to the same
    parent can't land in the middle of our rewrite. Returns False on
    lock timeout (orphan-resolve treats this the same as "already
    linked" — retry next cycle).
    """
    try:
        with vault_lock.acquire(
            parent,
            mode=vault_lock.LockMode.EXCLUSIVE,
            timeout=_LOCK_TIMEOUT_SECONDS,
        ):
            try:
                text = parent.read_text(encoding="utf-8")
            except OSError:
                return False
            if link_line in text:
                return False
            if "## Linked notes" in text:
                # Append directly after the section header (or at end).
                lines = text.splitlines()
                for i, line in enumerate(lines):
                    if line.strip() == "## Linked notes":
                        # Find end of the section: next "## " heading or EOF.
                        j = i + 1
                        while j < len(lines) and not (
                            lines[j].startswith("## ")
                            and not lines[j].startswith("### ")
                        ):
                            j += 1
                        lines.insert(j, link_line)
                        new_text = "\n".join(lines)
                        if not new_text.endswith("\n"):
                            new_text += "\n"
                        parent.write_text(new_text, encoding="utf-8")
                        return True
            # No section — append at EOF.
            if text and not text.endswith("\n"):
                text += "\n"
            parent.write_text(
                text + "\n## Linked notes\n\n" + link_line + "\n",
                encoding="utf-8",
            )
            return True
    except vault_lock.VaultLockTimeout as exc:
        logger.warning(
            "stage_c orphan-link: lock timeout on parent %s: %s", parent, exc
        )
        return False


def orphan_resolve(
    mind: pathlib.Path,
    max_items: int,
    journal_path: Optional[pathlib.Path],
    *,
    index: Optional[VaultIndex] = None,
) -> int:
    """Auto-link tag-matched orphans to a single parent; queue
    ambiguous ones to ``inner/orphans-pending.md``.

    At most ``max_items`` are linked and as many queued, each orphan
    once: the queue is read first, or the same few would fill it on every
    run and those behind them never have their turn. It ends at
    :data:`MAX_PENDING`; nobody goes through more.

    Returns the count of orphans resolved (linked + queued) this cycle.
    """
    if max_items <= 0:
        return 0
    vault = _vault_dir(mind)
    index = vault_index.of(vault, index)
    processed = 0
    pending_lines: list[str] = []
    try:
        queued = set(re.findall(r"^- \[\[(.+?)\]\]", _orphans_pending_path(mind).read_text(encoding="utf-8"), re.M))
    except (OSError, UnicodeDecodeError):
        queued = set()
    room = min(max_items, MAX_PENDING - len(queued))
    linked: list[pathlib.Path] = []

    orphans = [n for n in index if _groomable(n) and _is_orphan(n, index)]
    for note in orphans:
        if processed >= max_items:
            break
        md = note.path
        # Skip notes that *are* parent candidates themselves — they
        # legitimately have no inbound link until first reference.
        rel_parts = md.relative_to(vault).parts
        if rel_parts and rel_parts[0] in _PARENT_FOLDERS:
            continue

        tags = _tags_of(note.fm)

        # Find parent candidates: tag → projects/<tag>.md OR reference/<tag>.md OR people/<tag>.md.
        all_candidates: list[pathlib.Path] = []
        for tag in tags:
            all_candidates.extend(_parent_candidates(vault, tag))
        # Dedupe while preserving order.
        seen: set[pathlib.Path] = set()
        unique = [c for c in all_candidates if not (c in seen or seen.add(c))]

        if len(unique) == 1:
            parent = unique[0]
            page = index.get(parent)
            if page is None or not note_fields.read(note.fm).may_go_on(note_fields.read(page.fm)):
                continue                          # its name alone may say too much there
            link_line = f"- [[{md.stem}]]"
            changed = _append_linked_notes_section(parent, link_line)
            if not changed:
                # Already linked — still counts as a "resolved" pass.
                processed += 1
                continue
            if journal_path is not None:
                entry = journal_mod.append(
                    journal_path,
                    op="orphan-link",
                    source=str(md.relative_to(vault)),
                    targets=[str(parent.relative_to(vault))],
                    detail={
                        "orphan": md.stem,
                        "parent": parent.stem,
                        "line": link_line,
                    },
                )
                journal_mod.commit(journal_path, entry.journal_id)
            linked.append(parent)
            processed += 1
        elif md.stem not in queued and len(pending_lines) < room:
            # Zero or multiple parents — queue.
            tag_repr = ", ".join(tags) if tags else "(none)"
            pending_lines.append(f"- [[{md.stem}]] (tags: {tag_repr})")

    index.refresh(*linked)
    if pending_lines:
        path = _orphans_pending_path(mind)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Lock the pending-queue file: orphan-resolve can append from
        # multiple cadence ticks if a backlog spills over, and we don't
        # want two appenders interleaving lines.
        try:
            with vault_lock.acquire(
                path,
                mode=vault_lock.LockMode.EXCLUSIVE,
                timeout=_LOCK_TIMEOUT_SECONDS,
            ):
                existing = ""
                if path.is_file():
                    try:
                        existing = path.read_text(encoding="utf-8")
                    except OSError:
                        existing = ""
                if existing and not existing.endswith("\n"):
                    existing += "\n"
                path.write_text(
                    existing + "\n".join(pending_lines) + "\n",
                    encoding="utf-8",
                )
        except vault_lock.VaultLockTimeout as exc:
            logger.warning(
                "stage_c orphan-resolve: lock timeout on pending queue %s: %s",
                path,
                exc,
            )
    return processed + len(pending_lines)


# ---------- verifiers ----------
#
# Verifiers are bound to a concrete ``mind`` root via the closure
# pattern in :func:`register_verifiers`. The journal module's verifier
# signature is ``(entry) -> bool`` — it has no way to receive the
# vault root, so the closure captures it.


def register_verifiers(mind: pathlib.Path) -> None:
    """Bind Stage C verifiers to a concrete ``mind`` root.

    Called once at worker startup BEFORE :func:`journal.replay`. The
    closure form captures the vault root so verifiers can resolve
    relative paths from journal entries.
    """
    vault = _vault_dir(mind)

    def atomize_verifier(entry: journal_mod.JournalEntry) -> bool:
        # All child targets must exist.
        for target_rel in entry.targets:
            if not (vault / target_rel).is_file():
                return False
        # Parent must reference each child via wikilink.
        parent_path = vault / entry.source
        if not parent_path.is_file():
            return False
        try:
            text = parent_path.read_text(encoding="utf-8")
        except OSError:
            return False
        for child_slug in entry.detail.get("children", []):
            if f"[[{child_slug}]]" not in text:
                return False
        return True

    def archive_verifier(entry: journal_mod.JournalEntry) -> bool:
        src = vault / entry.detail.get("src", entry.source)
        dst = vault / entry.detail.get("dst", entry.targets[0] if entry.targets else "")
        if src.exists():
            return False
        if not dst.is_file():
            return False
        return True

    def dedupe_verifier(entry: journal_mod.JournalEntry) -> bool:
        canonical_slug = entry.detail.get("canonical")
        merged_slugs = entry.detail.get("merged", [])
        if not canonical_slug:
            return False
        # Canonical file must exist with merge sections; each merged
        # file must NOT exist (was deleted).
        canon_path = vault / entry.source
        if not canon_path.is_file():
            return False
        try:
            text = canon_path.read_text(encoding="utf-8")
        except OSError:
            return False
        for slug in merged_slugs:
            if f"## Merged from {slug}" not in text:
                return False
        return True

    def orphan_link_verifier(entry: journal_mod.JournalEntry) -> bool:
        parent_rel = entry.targets[0] if entry.targets else ""
        link_line = entry.detail.get("line", "")
        if not parent_rel or not link_line:
            return False
        parent_path = vault / parent_rel
        if not parent_path.is_file():
            return False
        try:
            text = parent_path.read_text(encoding="utf-8")
        except OSError:
            return False
        return link_line in text

    def archive_stale_open_verifier(entry: journal_mod.JournalEntry) -> bool:
        src_rel = entry.detail.get("src", entry.source)
        src_path = vault / src_rel
        if not src_path.is_file():
            return False
        try:
            text = src_path.read_text(encoding="utf-8")
        except OSError:
            return False
        fm, _body = split_frontmatter(text)
        return str(fm.get("status") or "").strip().lower() == "archived"

    journal_mod.register_verifier("atomize", atomize_verifier)
    journal_mod.register_verifier("archive", archive_verifier)
    journal_mod.register_verifier("archive-stale-open", archive_stale_open_verifier)
    journal_mod.register_verifier("dedupe-merge", dedupe_verifier)
    journal_mod.register_verifier("orphan-link", orphan_link_verifier)


# ---------- correction cascade check ----------


def _cascade_report_path(mind: pathlib.Path) -> pathlib.Path:
    return mind / "inner" / "state" / "correction-cascade-grooming-report.md"


def correction_cascade_check(
    mind: pathlib.Path,
    *,
    journal_path: Optional[pathlib.Path] = None,
) -> "cascade_mod.CascadeReport":
    """Public wrapper: run correction cascade detection as a standalone
    Stage C operation.

    This is the hook that the memory worker's grooming pipeline calls
    during the link-audit phase (after atomize, before dedupe).
    Standalone invocation is for ad-hoc runs or testing.
    """
    return cascade_mod.run(
        mind,
        journal_path=journal_path,
        surface_path=_cascade_report_path(mind),
        daily_path=mind / "cortex-memory" / "dailies" / f"{_today().isoformat()}.md",
    )


# ---------- top-level run ----------


def _emit_decay_recovery_event(
    mind: pathlib.Path,
    notes_recovered: int,
    cycle_duration_seconds: float,
) -> None:
    """Append a ``decay_recovery_rate`` record to events.jsonl.

    Best-effort: write failure is logged and swallowed (the loop
    must not crash on observability).
    """
    rate = (notes_recovered / cycle_duration_seconds) if cycle_duration_seconds > 0 else 0.0
    record = {
        "ts": _utc_iso(),
        "type": "decay_recovery_rate",
        "notes_recovered": int(notes_recovered),
        "cycle_duration_seconds": round(float(cycle_duration_seconds), 3),
        "rate": round(float(rate), 6),
    }
    path = _events_jsonl_path(mind)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as exc:
        logger.warning("stage_c: failed to append decay_recovery_rate event: %s", exc)


def _load_stage_c_config(mind: pathlib.Path) -> StageCConfig:
    """Read ``memory_worker.stage_c.*`` overrides from
    ``alice.config.json``.

    Missing / malformed config returns module defaults — same shape as
    :func:`memory_worker.wake._load_config`.
    """
    cfg_path = mind / "config" / "alice.config.json"
    cfg = StageCConfig()
    if not cfg_path.is_file():
        return cfg
    try:
        blob = json.loads(cfg_path.read_text())
    except (OSError, json.JSONDecodeError):
        return cfg
    section = ((blob or {}).get("memory_worker") or {}).get("stage_c") or {}
    if not isinstance(section, dict):
        return cfg
    if "decay_threshold" in section:
        try:
            cfg.decay_threshold = int(section["decay_threshold"])
        except (TypeError, ValueError):
            pass
    if "max_items_per_category" in section:
        try:
            cfg.max_items_per_category = int(section["max_items_per_category"])
        except (TypeError, ValueError):
            pass
    if isinstance(own := section.get("max_items"), dict):
        cfg.max_items = {k: v for k, v in own.items() if k in STEPS and type(v) is int}
    if "archive_stale_open_dry_run" in section:
        val = section["archive_stale_open_dry_run"]
        if isinstance(val, bool):
            cfg.archive_stale_open_dry_run = val
        elif isinstance(val, str):
            cfg.archive_stale_open_dry_run = val.strip().lower() not in (
                "false",
                "0",
                "no",
                "off",
            )
    if "atomize_disambiguate_on_collision" in section:
        val = section["atomize_disambiguate_on_collision"]
        if isinstance(val, bool):
            cfg.atomize_disambiguate_on_collision = val
        elif isinstance(val, str):
            cfg.atomize_disambiguate_on_collision = val.strip().lower() in (
                "true",
                "1",
                "yes",
                "on",
            )
    return cfg


def run(
    mind: pathlib.Path,
    *,
    journal_path: Optional[pathlib.Path] = None,
    config: Optional[StageCConfig] = None,
    index: Optional[VaultIndex] = None,
) -> StageCReport:
    """One Stage C tick.

    Computes the trigger state, short-circuits if no signal fires,
    otherwise runs the four grooming operations in order with the
    per-category cap from ``config``. Emits a
    ``decay_recovery_rate`` event regardless of whether work happened
    (zero-rate samples are useful for tracking drought duration).
    """
    cfg = config or _load_stage_c_config(mind)
    report = StageCReport()
    index = vault_index.of(_vault_dir(mind), index)
    state = compute_state(mind, index)
    if not should_run_c(state, cfg):
        logger.info(
            "stage_c: trigger inactive — bloated=%d stale=%d decayed=%d orphans=%d broken=%d (threshold=%d)",
            state.bloated_notes,
            state.stale_dailies,
            state.decayed_notes_in_window,
            state.orphans,
            state.broken_wikilinks,
            cfg.decay_threshold,
        )
        return report

    report.ran = True
    started = time.monotonic()
    report.atomize = atomize(
        mind,
        cfg.cap("atomize"),
        journal_path,
        index=index,
        disambiguate_on_collision=cfg.atomize_disambiguate_on_collision,
    )
    report.archive = archive(mind, cfg.cap("archive"), journal_path, index=index)
    # Link audit phase: correction cascade detection (after atomize,
    # before dedupe). Runs even if no grooming mutations occurred —
    # detection is read-only and provides observability into the
    # vault's correction graph regardless of whether Stage C mutated
    # any files this cycle. The report goes beside her other records, not
    # into inner/surface/: every file there is a full turn of Alice's, and
    # this one was written on every run, also with nothing in it.
    first_today = today_mod.take(mind, "correction_lines", 1)
    cascade_report = cascade_mod.run(
        mind,
        index=index,
        journal_path=journal_path,
        surface_path=_cascade_report_path(mind),
        daily_path=_vault_dir(mind) / "dailies" / f"{_today().isoformat()}.md" if first_today else None,
    )
    report.correction_pairs_checked = cascade_report.correction_pairs_checked
    report.unpropagated_corrections = cascade_report.total_unpropagated
    # Auto-propagate phase: wire in the dead-code observability event from
    # PR #503 (task-0477). Runs in DRY-RUN mode (auto_propagate's module
    # default ``_DRY_RUN = True`` is left untouched) so it logs + writes a
    # dry-run-mode event WITHOUT mutating the vault. Only fires when there
    # is something to propagate; the returned ``changes`` dict maps
    # referencing_slug -> corrections_added.
    if cascade_report.total_unpropagated > 0 and cfg.cap("corrections"):
        autoprop_changes = autoprop_mod.auto_propagate(
            mind, cascade_report, index=index, max_notes=cfg.cap("corrections")
        )
        report.auto_propagate_added = sum(autoprop_changes.values())
        report.auto_propagate_pairs = len(autoprop_changes)
    report.archive_stale_open = archive_stale_open(
        mind,
        cfg.cap("archive_stale_open"),
        journal_path,
        index=index,
        dry_run=cfg.archive_stale_open_dry_run,
    )
    report.dedupe_merge = dedupe_merge(mind, cfg.cap("dedupe_merge"), journal_path, index=index)
    report.orphan_resolve = orphan_resolve(mind, cfg.cap("orphan_resolve"), journal_path, index=index)
    elapsed = time.monotonic() - started

    total_recovered = (
        report.atomize
        + report.archive
        + report.archive_stale_open
        + report.dedupe_merge
        + report.orphan_resolve
    )
    _emit_decay_recovery_event(mind, total_recovered, elapsed)
    return report


__all__ = [
    "BLOATED_LINE_THRESHOLD",
    "DECAY_WINDOW_DAYS",
    "DEFAULT_ARCHIVE_STALE_OPEN_DRY_RUN",
    "DEFAULT_ATOMIZE_DISAMBIGUATE_ON_COLLISION",
    "DEFAULT_DECAY_THRESHOLD",
    "DEFAULT_MAX_ITEMS_PER_CATEGORY",
    "FITNESS_TAGS",
    "FUZZY_TITLE_DISTANCE",
    "STALE_DAILY_DAYS",
    "STALE_OPEN_AGE_DAYS",
    "StageCConfig",
    "StageCReport",
    "StageCState",
    "archive",
    "archive_stale_open",
    "atomize",
    "compute_state",
    "correction_cascade_check",
    "dedupe_merge",
    "orphan_resolve",
    "register_verifiers",
    "run",
    "should_run_c",
    "vault_has_slug",
]
