"""Stage B — inbox drain.

Deterministic routing for ``~/alice-mind/inner/notes/*.md``. Each
tick scans the inbox, classifies every note via a chain of rules
(first match wins), writes the routed output into the vault /
``events.jsonl`` / today's daily, and atomic-renames the note into
``inner/notes/.consumed/<YYYY-MM-DD>/`` **only after** the vault
write and journal commit succeed.

Design contract — see
``cortex-memory/research/2026-06-01-memory-worker-extraction-design.md``
§3 (Routing rules) and §6 (Surface contract).

NO LLM CALLS. The routing rules are deterministic substring /
regex / frontmatter checks. Edge cases that no rule matches become
``conflict-candidate`` surfaces for thinking to disambiguate; the
note moves to ``.failed/`` so the next tick doesn't re-emit the
same surface.

Routing chain (first match wins)
--------------------------------

1. **Activity** — `tag` in :data:`ACTIVITY_TAGS` *or* body opens
   with ``HH:MM ...`` — append to today's daily.
2. **Structured event** — `tag` in :data:`EVENT_TAGS` *or* body
   has a deterministic marker (``ate ``, ``workout:``, etc.) —
   write a JSON line to ``events.jsonl`` AND append a one-liner to
   the daily of the day it happened (:mod:`alice_thinking.note_event`).
3. **Target update** — frontmatter ``target:`` (or a ``Target:``
   line in the first ~10 body lines) that resolves to an existing
   vault page, also if the text goes on behind it — append a dated ``## Update`` section, bump
   ``updated:``. Tag-agnostic; runs before concept so tagged notes
   with a resolvable target merge instead of creating duplicate
   atomic notes. See :data:`TARGET_TAGS` for the vocabulary that
   most commonly rides this route.
4. **New concept** — `tag` in :data:`CONCEPT_TAGS` — write or
   merge an atomic vault note in the matching folder.
5. **Conflict candidate** — `tag == "conflict-candidate"` —
   write to ``cortex-memory/conflicts/``.
6. **Noise** — `tag == "noise"` or `route == "noise"` — append a
   one-liner to today's daily.
7. **Her own note, of no kind known here** — ``note_type: fleeting``
   (what ``append_note`` writes) with a tag like ``decision`` or
   ``garden`` — an atomic vault note of the kind
   :data:`FALLBACK_CONCEPT` that keeps its tag. About a third of her notes are like that. Asking her
   about each cost a full turn, and until then nobody could find it.
8. **Unclassified** — no rule matched: a program wrote it, or it
   names a page that isn't there — write a
   ``conflict-candidate`` surface to ``inner/surface/`` AND move
   the note to ``.failed/`` so the surface doesn't re-emit on the
   next tick.

Consumption semantics
---------------------

A note moves to ``.consumed/<YYYY-MM-DD>/<filename>`` via
:func:`os.replace` (POSIX atomic rename) ONLY after the routed
write committed cleanly. Failure mid-routing leaves the note in
the inbox; the next tick retries. ``.consumed/<date>/`` is created
on demand. If a same-named target already exists in
``.consumed/<date>/`` (partial prior run), ``os.replace`` overwrites
— documented and tested in :mod:`tests.test_memory_worker_stage_b`.
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import logging
import os
import pathlib
import re
import time
from typing import Any, Callable, Optional

from alice_thinking import note_event, vault_lock
from core import note_fields
from core.config import parts
from indexer import folders
from indexer.yaml_lite import split_frontmatter


logger = logging.getLogger(__name__)


# ---------- routing tag sets ----------

#: Frontmatter ``tag`` values that route to today's daily as an
#: activity line. Matches the decision tree in thinking's
#: CLAUDE.md (Step 1 / inbox drain).
ACTIVITY_TAGS = frozenset({"activity", "daily", "log", "session"})

#: Frontmatter ``tag`` values that route to ``events.jsonl`` +
#: daily one-liner per the events schema. Each maps 1:1 to the
#: ``type`` field of the resulting JSONL record.
EVENT_TAGS = frozenset({"meal", "workout", "weight", "reminder", "error", "lift", "waist", "note"})

#: Frontmatter ``tag`` values that route to atomic vault notes
#: in the matching folder. ``feedback`` lives under ``feedback/``,
#: ``person`` under ``people/``, etc.
CONCEPT_TAGS = frozenset(
    {
        "person",
        "project",
        "reference",
        "reference-candidate",
        "design",
        "feedback",
        "feedback-self",
        "source",
        "for-thinking",
        "design-decision",
        "decision",
        "research",
        "observation",
        "idea",
    }
)

#: What ``append_note`` writes with a tag nobody listed is filed here, not bounced: she picks the
#: tag freely, and a bounced note is one nobody finds.
FALLBACK_CONCEPT = "project"

#: These want somebody to act, so they still come back as a surface.
_NEEDS_SOMEBODY = frozenset({"pending-verify", "conflict-candidate"})

#: Frontmatter ``tag`` values that drop to a daily one-liner only
#: (no vault note). CozyLobe motion batches and similar low-signal
#: sensor data live here.
NOISE_TAGS = frozenset({"noise", "low-signal", "sensor"})

#: Frontmatter ``tag`` values that most commonly ride the target
#: route — Speaking uses these when correcting or extending an
#: existing vault page. Kept as a documented vocabulary so future
#: readers don't have to grep the incident that motivated the route
#: (2026-08-27 seven-bounce, see
#: ``research/2026-08-31-memory-worker-router-target-route-design.md``).
#:
#: NOTE: The target route itself is tag-agnostic — any note with a
#: resolvable target merges regardless of tag. This set is
#: informational; membership does not affect routing.
TARGET_TAGS = frozenset({"correction", "for-memory-worker"})

#: Folder for each concept tag. ``person`` is special — the vault
#: convention is plural ``people/``.
_CONCEPT_FOLDER = {
    "person": "people",
    "project": "projects",
    "reference": "reference",
    "reference-candidate": "reference",
    "design": "research",  # design docs live alongside research per current vault
    "feedback": "feedback",
    "feedback-self": "feedback",
    "source": "sources",
    "for-thinking": "research",
    "design-decision": "projects",
    "decision": "projects",
    "research": "research",
    "observation": "research",
    "idea": "research",
}

#: Body markers that promote a note to a structured event when the
#: frontmatter doesn't already say so. Order matters — first hit
#: wins. Patterns are case-insensitive and matched against the
#: first non-empty body line.
_EVENT_BODY_MARKERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("meal", re.compile(r"^\s*(ate\b|breakfast:|lunch:|dinner:|snack:|meal:)", re.IGNORECASE)),
    ("workout", re.compile(r"^\s*workout:", re.IGNORECASE)),
    ("weight", re.compile(r"^\s*weight:", re.IGNORECASE)),
    ("reminder", re.compile(r"^\s*reminder:", re.IGNORECASE)),
    ("error", re.compile(r"^\s*error:", re.IGNORECASE)),
)

#: Body opener that promotes a note to an activity line when the
#: frontmatter doesn't already say so. ``HH:MM`` (24-hour) at the
#: start of the first non-empty body line.
_ACTIVITY_BODY_RE = re.compile(r"^\s*\d{1,2}:\d{2}\b")

#: Body pattern used by :func:`_route_target` when the note lacks a
#: frontmatter ``target:`` field. Matches ``Target: <path-or-slug>``
#: anywhere on the line; the router only inspects the first ~10
#: non-empty body lines to bound scan cost and keep the fallback
#: predictable (Speaking's convention places the marker near the
#: top of the note body).
_TARGET_BODY_RE = re.compile(r"^\s*Target(?:\s+vault\s+page)?[^:]*:\s*(.+?)\s*$", re.IGNORECASE)

#: The page at the beginning of a ``Target:`` line that goes on: ``barn. 2026-01-02: it is red``,
#: ``projects/barn (the door): ...``, ``[[barn]], ...``. A stop, comma, bracket or the like has to
#: follow, or "Target: barn doors" would mean the page "barn".
_TARGET_THEN_TEXT_RE = re.compile(
    r"[`*\"]*(?:\[\[)?(?P<page>\w[\w./-]*)(?:[|#][^\]]*)?(?:\]\])?[`*\"]*(?P<rest>.*)", re.DOTALL
)
_AFTER_PAGE_RE = re.compile(r"[.,;:)]|\s+[(\u2013\u2014-]|\s*$")
_ANOTHER_PAGE_RE = re.compile(r"\s*(?:[,;&+/]|and\b)\s*(?:and\s+)?[`*\"]*(?:\[\[)?(\w[\w./-]*)")

#: How many non-empty body lines to scan for a ``Target:`` fallback.
_TARGET_BODY_SCAN_LINES = 10


# ---------- routing data model ----------


@dataclasses.dataclass
class Route:
    """One classified note's routing decision.

    ``kind`` is the rule name that matched. ``payload`` is the
    rule-specific data the writer consumes (e.g. ``slug`` for
    concept routes, ``event_type`` for event routes).
    """

    kind: str
    payload: dict[str, Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class DrainReport:
    """Summary of one :func:`run` pass for the heartbeat event."""

    scanned: int = 0
    routed_activity: int = 0
    routed_event: int = 0
    routed_target: int = 0
    routed_concept: int = 0
    routed_conflict: int = 0
    routed_noise: int = 0
    unclassified: int = 0
    malformed: int = 0
    errors: int = 0
    #: SM dispatcher hint notes (``kind: sm-*``) left in the inbox
    #: for thinking's wake-drain lane. See :func:`_route_sm_skip`
    #: and ``research/2026-08-31-memory-worker-sm-kind-skip-rule.md``.
    skipped_sm: int = 0

    def to_dict(self) -> dict[str, int]:
        return dataclasses.asdict(self)


# ---------- frontmatter normalization ----------


def _frontmatter_tag(fm: dict[str, Any]) -> Optional[str]:
    """Extract a single tag value from ``fm``, handling both
    ``tag: x`` and ``tags: [x, y, z]`` shapes.

    Returns the first usable string tag, or ``None`` if no
    classifier tag is present. Routing rules that care about
    multi-tag matches read ``fm["tags"]`` directly.
    """
    raw = fm.get("tag")
    if isinstance(raw, str) and raw.strip():
        return raw.strip().lower()
    tags = fm.get("tags")
    if isinstance(tags, list):
        for t in tags:
            if isinstance(t, str) and t.strip():
                return t.strip().lower()
    if isinstance(tags, str) and tags.strip():
        return tags.strip().lower()
    return None


def _frontmatter_tag_set(fm: dict[str, Any]) -> set[str]:
    """Return every tag-looking string from ``fm`` as a lowercase
    set. Includes the singular ``tag`` field, every entry of
    ``tags``, and (for the noise route) the ``route`` field.

    This is what the routing chain consults when checking whether
    a note carries *any* tag in a category set, regardless of
    where it lives in the frontmatter.
    """
    out: set[str] = set()
    for key in ("tag", "route"):
        v = fm.get(key)
        if isinstance(v, str) and v.strip():
            out.add(v.strip().lower())
    tags = fm.get("tags")
    if isinstance(tags, list):
        for t in tags:
            if isinstance(t, str) and t.strip():
                out.add(t.strip().lower())
    elif isinstance(tags, str) and tags.strip():
        out.add(tags.strip().lower())
    return out


def _first_body_line(body: str) -> str:
    """First non-empty stripped line of ``body``, or empty string."""
    for line in body.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


# ---------- routing rules (first match wins) ----------


def _route_sm_skip(fm: dict[str, Any], _body: str) -> Optional[Route]:
    """SM dispatcher hint notes → leave in inbox for thinking.

    Trigger: frontmatter ``kind:`` is a string starting with ``sm-``
    (covers ``sm-needs-study`` today and future ``sm-*`` hint kinds
    the SM dispatcher may introduce).

    Behavior: return a :class:`Route` whose dispatch branch is a true
    no-op — the writer does NOT consume the note, does NOT write to
    the vault / dailies / ``events.jsonl``, and does NOT emit a
    surface. The note stays in ``inner/notes/`` for thinking's
    wake-drain lane, which is the intended consumer.

    Rationale: the dispatcher's hint notes (produced by
    ``alice_forge/dispatcher/rendering.py::render_study_hint_note_body``)
    carry a ``kind:`` field but no routable ``tag``/``tags``/``route``/
    ``target``, so without this rule they fall through to the
    unclassified branch which surfaces + ``.failed/``-moves them,
    silently breaking the SM study lane. ``kind:`` is a
    dispatcher-owned field with no other observed producer, so
    first-position placement is safe. See
    ``research/2026-08-31-memory-worker-sm-kind-skip-rule.md``.
    """
    kind = fm.get("kind")
    if isinstance(kind, str) and kind.startswith("sm-"):
        return Route("sm-skip", {})
    return None


def _route_activity(fm: dict[str, Any], body: str) -> Optional[Route]:
    """Activity → today's daily.

    Trigger: frontmatter tag in :data:`ACTIVITY_TAGS`, OR the first
    body line opens with ``HH:MM`` (the format of daily entries
    written by Speaking-side dailies).
    """
    tagset = _frontmatter_tag_set(fm)
    if tagset & ACTIVITY_TAGS:
        return Route("activity", {})
    # A meal stays one if its text begins with the time.
    if not tagset & EVENT_TAGS and _ACTIVITY_BODY_RE.match(_first_body_line(body)):
        return Route("activity", {})
    return None


def _route_event(fm: dict[str, Any], body: str) -> Optional[Route]:
    """Structured event → ``events.jsonl`` + daily one-liner.

    Trigger: frontmatter tag in :data:`EVENT_TAGS`, OR the first
    body line opens with a deterministic marker like ``ate `` or
    ``workout:``.

    Returns the event type in ``payload["event_type"]`` so the
    writer can build the schema-compliant record without re-running
    the classifier.
    """
    tagset = _frontmatter_tag_set(fm)
    intersect = tagset & EVENT_TAGS
    if intersect:
        # Deterministic choice when multiple event tags overlap:
        # walk EVENT_TAGS in declaration order so the result is
        # stable across runs.
        for candidate in ("meal", "workout", "weight", "lift", "waist", "reminder", "error", "note"):
            if candidate in intersect:
                return Route("event", {"event_type": candidate})
    first = _first_body_line(body)
    for event_type, pattern in _EVENT_BODY_MARKERS:
        if pattern.match(first):
            return Route("event", {"event_type": event_type})
    return None


def _extract_target(fm: dict[str, Any], body: str) -> Optional[str]:
    """Return the declared target string (frontmatter preferred, body fallback).

    Primary channel: frontmatter ``target:`` field. Fallback: a
    ``Target: <path-or-slug>`` line in the first
    :data:`_TARGET_BODY_SCAN_LINES` non-empty body lines. Both channels
    return the raw declared string — normalization and existence check
    are :func:`_resolve_target`'s job.
    """
    raw = fm.get("target")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    scanned = 0
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        scanned += 1
        if scanned > _TARGET_BODY_SCAN_LINES:
            break
        m = _TARGET_BODY_RE.match(stripped)
        if m:
            candidate = m.group(1).strip()
            if candidate:
                return candidate
    return None


def _resolve_target(vault: pathlib.Path, target_str: str) -> Optional[pathlib.Path]:
    """Resolve a declared target to an existing vault file.

    Resolution order (per
    ``research/2026-08-31-memory-worker-router-target-route-design.md``):

    1. Normalize: strip a leading ``cortex-memory/`` prefix and trailing
       ``.md`` for uniform handling.
    2. If the normalized string contains a folder segment, treat it as
       an exact vault-relative path — try ``vault/cortex-memory/<path>.md``.
    3. Otherwise, treat it as a bare slug — search
       ``cortex-memory/**/<slug>.md`` for the first match. If the
       cortex-index DB exists at ``inner/state/cortex-index.db``, prefer
       the O(1) DB lookup (already a stage B dependency via predicate
       extraction — no new dependency added).

    Each step looks in the second folder of notes too (:mod:`indexer.folders`):
    what was noted for a page goes on that page, wherever it is.

    Returns the absolute path on success, ``None`` if the target does
    not resolve to an existing file. A non-resolving target is the safe
    failure mode — the caller falls through to unclassified so thinking
    (not the deterministic worker) makes the "create-or-not" call.
    """
    normalized = (target_str or "").strip()
    for folder in (folders.MAIN, folders.SECOND):
        normalized = normalized.removeprefix(f"{folder}/")
    normalized = normalized.rstrip("/")
    if not normalized:
        return None
    root = vault / folders.MAIN
    # Path-style target: contains a folder segment.
    if "/" in normalized:
        names = [normalized] if normalized.endswith(".md") else [normalized, f"{normalized}.md"]
        try:
            return next((found for name in names if (found := folders.find(root / name))), None)
        except OSError:
            return None
    # Slug-style target: search the vault for a matching filename.
    slug = normalized[:-3] if normalized.endswith(".md") else normalized
    # Prefer the index when present — O(1) lookup vs an rglob.
    db_path = vault / "inner" / "state" / "cortex-index.db"
    for db, place in zip((db_path, folders.second_index(db_path)), folders.places(root)):
        if not db.is_file():
            continue
        try:
            import sqlite3

            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                row = conn.execute(
                    "SELECT path FROM notes WHERE slug = ? LIMIT 1", (slug,)
                ).fetchone()
            finally:
                conn.close()
            if row and row[0]:
                candidate = place / row[0]
                if candidate.is_file():
                    return candidate
        except Exception as exc:  # noqa: BLE001 — DB is best-effort
            logger.debug(
                "memory-worker stage_b: cortex-index slug lookup failed for %s: %s",
                slug,
                exc,
            )
    # Fallback: walk the vault. Cheap for a few-thousand-note vault.
    try:
        return next((md for place in folders.places(root) for md in place.rglob(f"{slug}.md") if md.is_file()), None)
    except OSError:
        return None


def _inside(page: pathlib.Path, vault: pathlib.Path) -> bool:
    return any(page.resolve().is_relative_to(root.resolve()) for root in folders.places(vault / folders.MAIN))


def _only_page(vault: pathlib.Path, name: str) -> Optional[pathlib.Path]:
    """The one page of this name or path, not one put away in ``archive/``. ``None`` if there are several."""
    name = name.rstrip("./").removeprefix(f"{folders.MAIN}/").removeprefix(f"{folders.SECOND}/").removesuffix(".md")
    if not name or ".." in name.split("/"):
        return None
    found = []
    for root in folders.places(vault / folders.MAIN):
        pages = [root / f"{name}.md"] if "/" in name else [
            md for md in root.rglob(f"{name}.md") if md.relative_to(root).parts[0] != "archive"]
        found += [md for md in pages if md.is_file() and not any(p.startswith(".") for p in md.relative_to(root).parts)
                  and _inside(md, vault)]
    return found[0] if len(found) == 1 else None


def _page_before_text(vault: pathlib.Path, declared: str) -> Optional[pathlib.Path]:
    """The page ``declared`` begins with, when its text goes on in the same line. Only if it is certain:
    there is exactly one such page, and no second one is named with it."""
    m = _TARGET_THEN_TEXT_RE.fullmatch(declared)
    if m is None or not (_AFTER_PAGE_RE.match(m["rest"]) or m["page"].endswith(".")):
        return None
    page = _only_page(vault, m["page"])
    other = _ANOTHER_PAGE_RE.match(m["rest"])
    if page is None or (other and _only_page(vault, other[1]) not in (None, page)):
        return None
    return page


def _route_target(
    fm: dict[str, Any], body: str, vault: pathlib.Path
) -> Optional[Route]:
    """Target update → merge dated section into an existing vault page.

    Trigger: a frontmatter ``target:`` field (primary) or a ``Target:``
    body line (fallback) that resolves to an existing vault file. The
    rule is tag-agnostic — a note tagged ``correction``,
    ``for-memory-worker``, or even ``reference`` merges into its target
    if one is declared, so we don't create a duplicate atomic note.

    An unresolvable target returns ``None``, which lets the classifier
    fall through to the next rule (concept, ..., unclassified). Safe
    failure: silently missing targets surface for thinking to decide
    rather than being materialized as new pages.
    """
    target_str = _extract_target(fm, body)
    if not target_str:
        return None
    resolved = _resolve_target(vault, target_str) or _page_before_text(vault, target_str)
    if resolved is None or not _inside(resolved, vault):
        return None
    return Route(
        "target",
        {"target_path": resolved, "target_declared": target_str},
    )


def _route_concept(fm: dict[str, Any], body: str, filename: str) -> Optional[Route]:
    """New concept → atomic vault note (or merge).

    Trigger: frontmatter tag in :data:`CONCEPT_TAGS`. The slug is
    derived from the source filename (without ``.md``); the folder
    is determined by :data:`_CONCEPT_FOLDER`.
    """
    tagset = _frontmatter_tag_set(fm)
    intersect = tagset & CONCEPT_TAGS
    if not intersect:
        return None
    # Stable choice when multiple concept tags overlap.
    for candidate in (
        "person",
        "project",
        "reference",
        "reference-candidate",
        "design",
        "feedback",
        "feedback-self",
        "source",
        "for-thinking",
        "design-decision",
        "decision",
        "research",
        "observation",
        "idea",
    ):
        if candidate in intersect:
            return Route(
                "concept",
                {
                    "concept_tag": candidate,
                    "folder": _CONCEPT_FOLDER[candidate],
                    "slug": _slug_from_filename(filename),
                },
            )
    return None


def _route_free_tag(fm: dict[str, Any], body: str, filename: str) -> Optional[Route]:
    """Last of all: one of her own notes with a tag of her own making. If it names a page that
    isn't there, it still comes back: she meant a certain place."""
    tagset = _frontmatter_tag_set(fm)
    if fm.get("note_type") != "fleeting" or not tagset or not body.strip() or tagset & _NEEDS_SOMEBODY:
        return None
    if _extract_target(fm, body) is not None:
        return None
    return Route(
        "concept",
        {
            "concept_tag": FALLBACK_CONCEPT,
            "folder": _CONCEPT_FOLDER[FALLBACK_CONCEPT],
            "slug": _slug_from_filename(filename),
        },
    )


def _route_conflict(fm: dict[str, Any], _body: str, filename: str) -> Optional[Route]:
    """Conflict candidate → ``cortex-memory/conflicts/``.

    Trigger: frontmatter tag == ``"conflict-candidate"`` (matches
    the convention from the cortex-memory skill).
    """
    if "conflict-candidate" in _frontmatter_tag_set(fm):
        return Route("conflict", {"slug": _slug_from_filename(filename)})
    return None


def _route_noise(fm: dict[str, Any], _body: str) -> Optional[Route]:
    """Noise → daily one-liner.

    Trigger: frontmatter tag (or ``route:``) in :data:`NOISE_TAGS`.

    Threshold: the rule is intentionally narrow — a note must
    *explicitly* be tagged as noise/low-signal/sensor. Sensor
    routing from Speaking-side already uses ``route: noise`` in the
    frontmatter (see CozyLobe motion batches in
    ``.consumed/2026-05-31/``). Anything not explicitly flagged
    falls through to the unclassified rule, which is the safer
    failure mode for ambiguous content.
    """
    if _frontmatter_tag_set(fm) & NOISE_TAGS:
        return Route("noise", {})
    return None


def _classify(
    fm: dict[str, Any], body: str, filename: str, vault: pathlib.Path
) -> Optional[Route]:
    """Run the routing chain. First match wins; ``None`` means
    unclassified (handled by the caller).

    The ``vault`` argument threads through so :func:`_route_target`
    can resolve declared targets against the live vault (exact-path
    check + optional ``cortex-index.db`` slug lookup). The target
    route is inserted BEFORE concept so a tagged note carrying a
    resolvable target merges into the existing page instead of
    creating a duplicate atomic note.

    :func:`_route_sm_skip` runs FIRST so SM-dispatcher hint notes
    (``kind: sm-*``) are left in the inbox for thinking even if they
    also happen to carry a routable tag — first-position placement
    is the structural guarantee against the race documented in
    ``research/2026-08-31-memory-worker-sm-kind-skip-rule.md``.
    """
    for fn in (
        lambda: _route_sm_skip(fm, body),
        lambda: _route_activity(fm, body),
        lambda: _route_event(fm, body),
        lambda: _route_target(fm, body, vault),
        lambda: _route_concept(fm, body, filename),
        lambda: _route_conflict(fm, body, filename),
        lambda: _route_noise(fm, body),
        lambda: _route_free_tag(fm, body, filename),
    ):
        result = fn()
        if result is not None:
            return result
    return None


# ---------- writer helpers ----------


def _today() -> datetime.date:
    return datetime.date.today()


def _now_iso_tz() -> str:
    """Local-time ISO-8601 with offset, matching the convention in
    ``events.jsonl`` records produced by ``event-log``."""
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _slug_from_filename(filename: str) -> str:
    """Filename without the ``.md`` extension. Deterministic; no
    title-frontmatter fallback (titles are free-form prose that
    would collide on whitespace, casing, and emoji)."""
    return filename[:-3] if filename.endswith(".md") else filename


def _daily_path(vault: pathlib.Path, day: datetime.date) -> pathlib.Path:
    return vault / "cortex-memory" / "dailies" / f"{day.isoformat()}.md"


def _ensure_daily(vault: pathlib.Path, day: datetime.date) -> pathlib.Path:
    """Create today's daily from the canonical template if missing.

    Format matches recent dailies (``2026-05-30.md`` etc.): a
    frontmatter block followed by an ``# YYYY-MM-DD`` heading.
    """
    path = _daily_path(vault, day)
    if path.is_file():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    iso = day.isoformat()
    path.write_text(note_event.new_daily(iso), encoding="utf-8")
    return path


def _append_to_daily(vault: pathlib.Path, day: datetime.date, line: str) -> None:
    """Append a single daily entry. The entry is a bullet that
    matches the format already in use (``- **HH:MM EDT** — ...``).

    The caller passes the full line (without trailing newline). The
    writer ensures the file ends with exactly one newline before
    the append, and adds a trailing newline after.
    """
    path = _ensure_daily(vault, day)
    existing = path.read_text(encoding="utf-8")
    if existing and not existing.endswith("\n"):
        existing += "\n"
    path.write_text(existing + line + "\n", encoding="utf-8")


def _whose(vault: pathlib.Path, fm: dict[str, Any]) -> str:
    """`` (pat)`` behind a line or heading, unless it is the owner's own."""
    return note_fields.named(note_fields.read(fm), note_fields.owner_names(vault))


def _local_hhmm() -> str:
    """``HH:MM`` of the local clock for daily-entry prefixes."""
    return datetime.datetime.now().strftime("%H:%M")


def _abbrev_tz() -> str:
    """Local timezone abbreviation (``EDT`` / ``EST``) for daily
    entry suffixes. Falls back to UTC offset when ``tzname()``
    returns ``None`` (some container locales)."""
    name = datetime.datetime.now().astimezone().tzname()
    return name or "UTC"


def _conflicts_dir(vault: pathlib.Path) -> pathlib.Path:
    return vault / "cortex-memory" / "conflicts"


def _surface_dir(vault: pathlib.Path) -> pathlib.Path:
    return vault / "inner" / "surface"


def _inbox_dir(vault: pathlib.Path) -> pathlib.Path:
    return vault / "inner" / "notes"


def _consumed_dir(vault: pathlib.Path, day: datetime.date) -> pathlib.Path:
    return _inbox_dir(vault) / ".consumed" / day.isoformat()


def _failed_dir(vault: pathlib.Path, day: datetime.date) -> pathlib.Path:
    return _inbox_dir(vault) / ".failed" / day.isoformat()


# ---------- per-route writers ----------


def _write_activity(
    vault: pathlib.Path, fm: dict[str, Any], body: str, filename: str
) -> None:
    """Append an activity entry to today's daily.

    If the body's first line already contains an ``HH:MM`` prefix,
    we use it verbatim as the entry body — Speaking's activity
    notes already format that way. Otherwise we prepend the local
    time so the daily stays scannable.
    """
    first, day = _first_body_line(body) or _slug_from_filename(filename), _noted_on(fm)
    if _ACTIVITY_BODY_RE.match(first):
        line = f"- {first}"
    elif day < _today():
        line = f"- {first}"
    else:
        line = f"- **{_local_hhmm()} {_abbrev_tz()}** — {first}"
    _append_to_daily(vault, day, line + _whose(vault, fm))


def _write_event(
    vault: pathlib.Path,
    fm: dict[str, Any],
    body: str,
    filename: str,
    event_type: str,
) -> None:
    """Into ``events.jsonl`` and the daily of the day it happened: both or neither, and once,
    also when the note comes round again. See :mod:`alice_thinking.note_event`."""
    note_event.write(vault, fm, body, filename, event_type, source="memory-worker")


#: Folders that ``_write_concept`` may direct notes into, used for
#: cross-folder slug-collision checks. Built from the values of
#: :data:`_CONCEPT_FOLDER` (the canonical set the worker can produce)
#: plus ``conflicts`` (written by :func:`_write_conflict`). Kept as a
#: frozenset to make membership tests cheap and ordering irrelevant.
_CONCEPT_FOLDERS_ALL: frozenset[str] = frozenset(_CONCEPT_FOLDER.values()) | {"conflicts"}


def _check_slug_uniqueness(
    vault: pathlib.Path,
    folder: str,
    slug: str,
    filename: str,
) -> tuple[str, Optional[pathlib.Path]]:
    """Classify a would-be vault write against the existing vault.

    Returns a ``(kind, existing_path)`` tuple where ``kind`` is one of:

    - ``"none"``: no existing note conflicts; the caller may write
      the fresh template.
    - ``"retry"``: a note with the same slug exists in ``folder`` AND
      the inbox source (``filename``) is already present under
      ``inner/notes/.consumed/<any-date>/<filename>`` — i.e. the
      memory worker has previously consumed this exact source. The
      caller preserves the existing merge-on-collision behavior
      (append a ``## Update YYYY-MM-DD`` section), which is
      idempotent for crash-retries of the same source.
    - ``"same_folder_collision"``: a note with the same slug exists
      in ``folder`` but ``filename`` is NOT in any ``.consumed/``
      subdir — two different inbox notes derive the same slug. The
      caller renames the existing file to ``{slug}-v2.md`` (or
      v3..v9) in ``folder`` and writes the new note as ``{slug}.md``.
    - ``"cross_folder_collision"``: no note with the same slug exists
      in ``folder``, but one exists in a different concept folder.
      The caller renames the existing file IN ITS OWN FOLDER to
      ``{slug}-v2.md`` (does not move it across folders) and writes
      the new note as ``{slug}.md`` in ``folder``.

    ``existing_path`` is the absolute path of the colliding file when
    ``kind != "none"``, else ``None``. For ``"retry"`` we still return
    the same-folder target so the caller can read+merge without
    recomputing the path.
    """
    target = vault / "cortex-memory" / folder / f"{slug}.md"
    if target.is_file():
        # Distinguish retry-of-same-source from genuine collision.
        # The source filename is present under .consumed/<date>/ iff
        # the worker previously consumed it (any date — survives the
        # ~30-day rolling cleanup window because we only check while
        # the consumed copy still exists).
        consumed_root = _inbox_dir(vault) / ".consumed"
        if consumed_root.is_dir():
            for day_dir in consumed_root.iterdir():
                if not day_dir.is_dir():
                    continue
                if (day_dir / filename).is_file():
                    return ("retry", target)
        return ("same_folder_collision", target)
    # Same-folder slot is free; check the other concept folders for a
    # cross-folder collision on the same slug.
    for other_folder in _CONCEPT_FOLDERS_ALL:
        if other_folder == folder:
            continue
        cross = vault / "cortex-memory" / other_folder / f"{slug}.md"
        if cross.is_file():
            return ("cross_folder_collision", cross)
    return ("none", None)


def _pick_collision_rename_slug(
    folder_path: pathlib.Path, slug: str
) -> Optional[str]:
    """Return the lowest-numbered free ``{slug}-vN`` (N in 2..9) in
    ``folder_path``, or ``None`` if v2..v9 are all taken.

    Defensive: in practice the same slug colliding nine times across
    distinct source notes is implausible; ``None`` lets the caller
    fall back to the existing merge behavior with a strong warning.
    """
    for n in range(2, 10):
        candidate = f"{slug}-v{n}"
        if not (folder_path / f"{candidate}.md").is_file():
            return candidate
    return None


def _write_concept(
    vault: pathlib.Path,
    fm: dict[str, Any],
    body: str,
    filename: str,
    folder: str,
    slug: str,
) -> None:
    """Write a new atomic vault note, or merge into an existing
    one with the same slug.

    Pre-write the caller runs :func:`_check_slug_uniqueness` to
    distinguish three failure modes that all used to silently merge:

    1. **Retry** of a source already consumed — append a dated
       section to the existing note (the legacy merge path). Safe
       and idempotent across crash-retries.
    2. **Same-folder genuine collision** — two different inbox notes
       derive the same slug. The existing note is renamed to
       ``{slug}-v2.md`` (or v3..v9) and the new note takes ``{slug}.md``.
    3. **Cross-folder collision** — a note with the same slug lives
       in a different concept folder. The existing file is renamed
       IN ITS OWN FOLDER to ``{slug}-v2.md`` (not moved across
       folders) and the new note is written as ``{slug}.md`` in
       ``folder``.

    Fresh notes get a frontmatter block conforming to the vault
    convention (``created``, ``updated``, ``last_accessed``,
    ``access_count: 0``). Merge writes do NOT rewrite the
    frontmatter; the cortex-memory skill is the authoritative editor
    for top-level fields.
    """
    target_dir = vault / "cortex-memory" / folder
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{slug}.md"
    today = _today().isoformat()

    kind, existing_path = _check_slug_uniqueness(vault, folder, slug, filename)

    if kind == "retry":
        # Crash-retry of the same source — preserve legacy merge.
        existing = _also_of(target.read_text(encoding="utf-8"), fm)
        if existing and not existing.endswith("\n"):
            existing += "\n"
        section = (
            f"\n## Update {today}{_whose(vault, fm)}\n\n"
            f"{body.strip()}\n"
        )
        target.write_text(existing + section, encoding="utf-8")
        return

    if kind == "same_folder_collision":
        assert existing_path is not None  # mypy / readability
        rename_slug = _pick_collision_rename_slug(target_dir, slug)
        if rename_slug is None and not _may_go_on(existing_path, fm):
            rename_slug = _free_slug(target_dir, slug)
        if rename_slug is None:
            # v2..v9 all taken — implausible. Fall back to the legacy
            # merge to avoid losing data, but warn loudly.
            logger.warning(
                "memory-worker stage_b: same-folder slug collision on "
                "%s/%s with v2..v9 all taken; falling back to merge",
                folder,
                slug,
            )
            existing = _also_of(target.read_text(encoding="utf-8"), fm)
            if existing and not existing.endswith("\n"):
                existing += "\n"
            section = (
                f"\n## Update {today}{_whose(vault, fm)}\n\n"
                f"{body.strip()}\n"
            )
            target.write_text(existing + section, encoding="utf-8")
            return
        renamed_to = target_dir / f"{rename_slug}.md"
        os.replace(existing_path, renamed_to)
        logger.info(
            "memory-worker stage_b: same-folder slug collision on "
            "%s/%s; renamed existing to %s",
            folder,
            slug,
            renamed_to.name,
        )
        # Fall through to fresh-template write below.

    elif kind == "cross_folder_collision":
        assert existing_path is not None
        existing_folder = existing_path.parent
        rename_slug = _pick_collision_rename_slug(existing_folder, slug)
        if rename_slug is None:
            # v2..v9 all taken in the existing file's folder —
            # implausible. Fall back: just write the new note in the
            # requested folder and leave the existing file alone.
            # That preserves both notes (different folders) but the
            # index may resolve ambiguously. Warn loudly.
            logger.warning(
                "memory-worker stage_b: cross-folder slug collision on "
                "%s (existing in %s) with v2..v9 all taken in source "
                "folder; writing new without rename",
                slug,
                existing_folder.name,
            )
        else:
            renamed_to = existing_folder / f"{rename_slug}.md"
            os.replace(existing_path, renamed_to)
            logger.info(
                "memory-worker stage_b: cross-folder slug collision on "
                "%s; renamed existing %s/%s.md to %s/%s",
                slug,
                existing_folder.name,
                slug,
                existing_folder.name,
                renamed_to.name,
            )
        # Fall through to fresh-template write below.

    # Fresh note — full template. Reached for kind == "none",
    # "same_folder_collision" (after rename), and
    # "cross_folder_collision" (after rename).
    target.write_text(_new_note(fm, slug, folder, body), encoding="utf-8")


def _noted_on(fm: dict[str, Any]) -> datetime.date:
    """The day she noted it, which may be long ago if memory was switched off meanwhile."""
    try:
        return min(datetime.date.fromisoformat(str(fm.get("created") or "")[:10]), _today())
    except ValueError:
        return _today()


def _new_note(fm: dict[str, Any], slug: str, folder: str, body: str) -> str:
    today = _today().isoformat()
    title = str(fm.get("title") or slug)
    fm_tag = _frontmatter_tag(fm) or folder
    return (
        "---\n"
        f"title: {title}\n"
        f"tags: [{fm_tag}]\n"
        f"created: {_noted_on(fm).isoformat()}\n"
        f"updated: {today}\n"
        f"last_accessed: {today}\n"
        "access_count: 0\n"
        f"{note_fields.read(fm).lines()}"
        "---\n"
        "\n"
        f"# {title}\n"
        "\n"
        f"{body.strip()}\n"
    )


def _may_go_on(page: pathlib.Path, fm: dict[str, Any]) -> bool:
    """Whether the note may become part of ``page``: nothing personal with somebody else's, and nothing
    meant for fewer people than the page is."""
    there = note_fields.read(split_frontmatter(page.read_text(encoding="utf-8"))[0])
    return note_fields.read(fm).may_go_on(there)


def _free_slug(folder: pathlib.Path, slug: str) -> str:
    n = 2
    while (folder / f"{slug}-v{n}.md").exists():
        n += 1
    return f"{slug}-v{n}"


def _write_beside(vault: pathlib.Path, fm: dict[str, Any], body: str, filename: str, page: pathlib.Path) -> str:
    """The note was meant for ``page`` and may not go on it: a note of its own that names the page, always in the
    vault itself. Returns its slug."""
    folder = vault / folders.MAIN / page.parent.name if folders.SECOND in page.parts else page.parent
    slug = f"{page.stem}-{_slug_from_filename(filename)}"
    if (folder / f"{slug}.md").exists():
        slug = _free_slug(folder, slug)
    _atomic_write_text(folder / f"{slug}.md", _new_note(fm, slug, page.parent.name, f"{body.strip()}\n\nAbout [[{page.stem}]]."))
    return slug


def _also_of(existing: str, fm: dict[str, Any]) -> str:
    """``existing`` with whoever the added note is of listed too (:func:`note_fields.added_to`)."""
    page = note_fields.read(split_frontmatter(existing)[0])
    both = note_fields.added_to(page, note_fields.read(fm))
    return existing if both == page else note_fields.stamped(existing, both)


def _bump_updated_field(raw: str, new_value: str) -> str:
    """Return ``raw`` with the frontmatter ``updated:`` field set to
    ``new_value``.

    Operates line-by-line on the raw text so we preserve the field
    order and formatting choices of the target note. Behavior:

    * No frontmatter fence → return ``raw`` unchanged (the caller's
      merge writer still appends the update section; targets without
      frontmatter are rare and don't warrant synthesizing one).
    * ``updated:`` present → replace its value with ``new_value``.
    * ``updated:`` absent → insert ``updated: <value>`` immediately
      before the closing fence so it lands in the natural bookkeeping
      block.

    Not a full YAML editor — anchors, block-scalars, and nested maps
    are not handled. Vault frontmatter uses flat scalars + flow lists,
    which this covers.
    """
    lines = raw.split("\n")
    if not lines or lines[0].strip() != "---":
        return raw
    end_idx = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        return raw
    for i in range(1, end_idx):
        if re.match(r"^updated\s*:", lines[i]):
            lines[i] = f"updated: {new_value}"
            return "\n".join(lines)
    # No updated: field — insert before closing fence.
    lines.insert(end_idx, f"updated: {new_value}")
    return "\n".join(lines)


def _atomic_write_text(path: pathlib.Path, content: str) -> None:
    """Write ``content`` to ``path`` via ``<path>.tmp`` + :func:`os.replace`.

    Matches the tmp+replace pattern used elsewhere in ``alice_thinking``
    (see :mod:`alice_thinking.backoff` and
    :mod:`alice_thinking.workflow.projection`). Guarantees a reader can
    never observe a partial write — the caller either sees the old file
    or the new file, never a torn one.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def _write_target(
    vault: pathlib.Path,
    fm: dict[str, Any],
    body: str,
    filename: str,
    target_path: pathlib.Path,
) -> str:
    """Append a dated update section to an existing vault page.

    Under an EXCLUSIVE :mod:`alice_thinking.vault_lock` hold on
    ``target_path``:

    1. Read the target's current content.
    2. Bump the frontmatter ``updated:`` field to today's date.
    3. Append a ``## Update YYYY-MM-DD (from <filename>)`` section,
       followed by the inbox note's body verbatim.
    4. Atomic write via tmp+replace.

    The append is intentional — the memory worker is mechanical, not
    semantic. Consolidation is thinking's job downstream. What is
    personal doesn't go on a page that isn't of the same people, nor
    anything on a page that more people may see: it becomes a note
    beside it (:func:`_write_beside`). Returns the
    target slug, or that note's, so the caller can write a ``became:`` trailer on the
    consumed inbox note.
    """
    target_slug = target_path.stem
    today = _today().isoformat()
    with vault_lock.acquire(target_path, mode=vault_lock.LockMode.EXCLUSIVE):
        try:
            raw = target_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise RuntimeError(
                f"stage_b _write_target: failed to read target {target_path}: {exc}"
            ) from exc
        if not _may_go_on(target_path, fm):
            return _write_beside(vault, fm, body, filename, target_path)
        bumped = _bump_updated_field(_also_of(raw, fm), today)
        if bumped and not bumped.endswith("\n"):
            bumped += "\n"
        section = (
            f"\n## Update {today} (from {filename}){_whose(vault, fm)}\n\n"
            f"{body.strip()}\n"
        )
        _atomic_write_text(target_path, bumped + section)
    return target_slug


def _append_became_trailer(note: pathlib.Path, target_slug: str, how: str = "update appended") -> None:
    """Append a ``became:`` trailer to ``note`` in place.

    Mirrors thinking's consume convention: a trailing YAML-like block
    separated by ``---`` records what the note produced or updated. The
    trailer lands in the inbox file *before* :func:`_consume` moves it
    to ``.consumed/``, so the archived copy carries its own provenance.
    """
    trailer = (
        f"\n---\n"
        f"processed_at: {_now_iso_tz()}\n"
        f"became: [[{target_slug}]] ({how})\n"
        f"route: memory-worker stage_b target\n"
    )
    try:
        existing = note.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(
            f"stage_b _append_became_trailer: failed to read {note}: {exc}"
        ) from exc
    if existing and not existing.endswith("\n"):
        existing += "\n"
    note.write_text(existing + trailer, encoding="utf-8")


def _write_conflict(
    vault: pathlib.Path, fm: dict[str, Any], body: str, slug: str
) -> None:
    """Write a conflict-candidate entry to
    ``cortex-memory/conflicts/<YYYY-MM-DD>-<slug>.md``.

    Frontmatter mirrors the format already in use under
    ``cortex-memory/conflicts/`` (e.g. ``2026-05-28-motion-actionable-surface-tier.md``).
    """
    target_dir = _conflicts_dir(vault)
    target_dir.mkdir(parents=True, exist_ok=True)
    today = _today().isoformat()
    target = target_dir / f"{today}-{slug}.md"
    title = str(fm.get("title") or slug)
    header = (
        "---\n"
        f"title: {title}\n"
        "tags: [conflict, conflict-candidate]\n"
        f"created: {today}\n"
        f"updated: {today}\n"
        f"last_accessed: {today}\n"
        "access_count: 0\n"
        "status: open\n"
        f"{note_fields.read(fm).lines()}"
        "---\n"
        "\n"
        f"# {title}\n"
        "\n"
        f"{body.strip()}\n"
    )
    target.write_text(header, encoding="utf-8")


def _write_noise(
    vault: pathlib.Path, fm: dict[str, Any], body: str, filename: str
) -> None:
    """Append a noise marker to today's daily.

    Per the design — noise notes drop to a single daily line
    summarizing what arrived (room, sensor, etc.). The original
    note still goes to ``.consumed/`` so the noise trail can be
    audited later.
    """
    first = _first_body_line(body) or _slug_from_filename(filename)
    line = f"- **{_local_hhmm()} {_abbrev_tz()}** — noise: {first}"
    _append_to_daily(vault, _today(), line + _whose(vault, fm))


def _write_unclassified_surface(
    vault: pathlib.Path,
    fm: dict[str, Any],
    body: str,
    filename: str,
) -> pathlib.Path:
    """Write a ``conflict-candidate`` surface for thinking.

    Format follows design §6: ``type: conflict-candidate``,
    ``source: memory-worker``, ``stage: B``, plus a free-form
    detail field carrying the original frontmatter + body so
    thinking can decide what the note should have been.

    Filename convention: ``<YYYY-MM-DDTHH-MM-SS>-stage-b-unclassified-<slug>.md``
    (matches the timestamp prefix already in use under
    ``inner/surface/.handled/``).
    """
    surface_dir = _surface_dir(vault)
    surface_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y-%m-%dT%H-%M-%S")
    slug = _slug_from_filename(filename)
    target = surface_dir / f"{ts}-stage-b-unclassified-{slug}.md"
    detail = (
        f"Original filename: {filename}\n\n"
        f"Frontmatter: {json.dumps(fm, ensure_ascii=False, default=str)}\n\n"
        f"Body:\n{body.strip()}\n"
    )
    header = (
        "---\n"
        "type: conflict-candidate\n"
        "source: memory-worker\n"
        "stage: B\n"
        f"created: {_today().isoformat()}\n"
        f"detail: stage-b-unclassified-{slug}\n"
        "reply_expected: false\n"
        "---\n"
        "\n"
        "# Stage B — unclassified inbox note\n"
        "\n"
        "Memory worker's deterministic routing chain didn't match. "
        "Thinking should decide what this note should have become.\n\n"
        f"{detail}"
    )
    target.write_text(header, encoding="utf-8")
    return target


# ---------- consumption (atomic rename) ----------


def _consume(note: pathlib.Path, vault: pathlib.Path) -> pathlib.Path:
    """Move ``note`` to ``inner/notes/.consumed/<today>/<filename>``.

    Atomic via :func:`os.replace`. The destination directory is
    created on demand. If a file with the same name already exists
    in the consumed directory (partial prior run / duplicate inbox
    arrival), the rename overwrites — POSIX ``rename(2)`` is
    atomic w.r.t. concurrent readers, and our routing has already
    produced the durable vault output, so the older consumed copy
    is no more valuable than the current one.
    """
    dest_dir = _consumed_dir(vault, _today())
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / note.name
    os.replace(note, dest)
    return dest


def _fail(note: pathlib.Path, vault: pathlib.Path) -> pathlib.Path:
    """Move ``note`` to ``inner/notes/.failed/<today>/<filename>``.

    Used for malformed notes (frontmatter parse errors) and for
    the unclassified path where leaving the note in the inbox
    would re-emit the same surface every tick.
    """
    dest_dir = _failed_dir(vault, _today())
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / note.name
    os.replace(note, dest)
    return dest


# ---------- inbox scan + main entry ----------


def _scan_inbox(vault: pathlib.Path) -> list[pathlib.Path]:
    """Return the list of inbox notes to process this tick.

    Skips dotfiles, ``.consumed/``, ``.failed/``, and any
    subdirectory (per the inbox convention, top-level files only).
    Notes are returned in deterministic name order so a partial
    failure during one tick is recoverable on the next: the same
    note will be at the head of the list.
    """
    inbox = _inbox_dir(vault)
    if not inbox.is_dir():
        return []
    out: list[pathlib.Path] = []
    for child in sorted(inbox.iterdir()):
        if not child.is_file():
            continue
        if child.name.startswith("."):
            continue
        if not child.name.endswith(".md"):
            continue
        out.append(child)
    return out


def _put_job_records_away(vault: pathlib.Path) -> None:
    """The records of background jobs (``worker-*.json``) go to ``.consumed/`` after a day. Thinking does
    that otherwise. Whoever looks for them looks there too (:mod:`alice_state_db.derive`)."""
    old = time.time() - 24 * 3600
    try:
        for record in _inbox_dir(vault).glob("[!.]*.json"):
            if record.is_file() and record.stat().st_mtime < old:
                _consume(record, vault)
    except OSError as exc:
        logger.warning("memory-worker stage_b: job records not put away: %s", exc)


def _process_one(
    note: pathlib.Path,
    vault: pathlib.Path,
    journal_path: Optional[pathlib.Path],
    report: DrainReport,
    *,
    on_route: Optional[Callable[[Route], None]] = None,
) -> None:
    """Route one inbox note. Caller wraps this in try/except so
    a single bad note doesn't crash the whole drain.

    Order of operations per design §3 + §6:
    1. Parse frontmatter; malformed → move to .failed/, log, return.
    2. Classify; if no rule matches → write surface + move to .failed/.
    3. Otherwise dispatch the writer for the matched route.
    4. Atomic-rename the note to .consumed/ ONLY after the writer
       returns cleanly. A writer raising leaves the note in inbox
       for the next tick to retry.
    """
    try:
        raw = note.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("memory-worker stage_b: failed to read %s: %s", note, exc)
        report.errors += 1
        return

    try:
        fm, body = split_frontmatter(raw)
    except Exception as exc:  # noqa: BLE001 — parser must not crash drain
        logger.warning(
            "memory-worker stage_b: malformed frontmatter in %s: %s — moving to .failed/",
            note,
            exc,
        )
        try:
            _fail(note, vault)
        except OSError as move_exc:
            logger.warning(
                "memory-worker stage_b: failed to move malformed note %s to .failed/: %s",
                note,
                move_exc,
            )
            report.errors += 1
            return
        report.malformed += 1
        return

    route = _classify(fm, body, note.name, vault)
    if route is None:
        # Unclassified — surface for thinking, move note to .failed/.
        try:
            _write_unclassified_surface(vault, fm, body, note.name)
            _fail(note, vault)
        except OSError as exc:
            logger.warning(
                "memory-worker stage_b: unclassified-surface write failed for %s: %s",
                note,
                exc,
            )
            report.errors += 1
            return
        report.unclassified += 1
        if on_route is not None:
            on_route(Route("unclassified", {}))
        return

    # SM-dispatcher hint notes (kind: sm-*) are a cue for thinking's
    # wake-drain lane — the memory worker intentionally does nothing
    # here: no vault write, no surface, no daily line, and crucially
    # NO call to _consume() so the note stays in inner/notes/ for
    # thinking. Only the DrainReport counter advances so the skip is
    # observable via the heartbeat. See
    # research/2026-08-31-memory-worker-sm-kind-skip-rule.md.
    if route.kind == "sm-skip":
        report.skipped_sm += 1
        if on_route is not None:
            on_route(route)
        return

    # Dispatch. A writer raising leaves the note in the inbox.
    target_slug_for_trailer: Optional[str] = None
    try:
        if route.kind == "activity":
            _write_activity(vault, fm, body, note.name)
            report.routed_activity += 1
        elif route.kind == "event":
            _write_event(vault, fm, body, note.name, route.payload["event_type"])
            report.routed_event += 1
        elif route.kind == "target":
            target_slug_for_trailer = _write_target(
                vault, fm, body, note.name, route.payload["target_path"]
            )
            report.routed_target += 1
        elif route.kind == "concept":
            _write_concept(
                vault,
                fm,
                body,
                note.name,
                route.payload["folder"],
                route.payload["slug"],
            )
            report.routed_concept += 1
        elif route.kind == "conflict":
            _write_conflict(vault, fm, body, route.payload["slug"])
            report.routed_conflict += 1
        elif route.kind == "noise":
            _write_noise(vault, fm, body, note.name)
            report.routed_noise += 1
        else:  # pragma: no cover — exhaustive above
            raise RuntimeError(f"unknown route kind: {route.kind}")
    except Exception as exc:  # noqa: BLE001 — leave note in inbox for retry
        logger.warning(
            "memory-worker stage_b: writer for kind=%s failed on %s: %s — "
            "leaving in inbox for next tick",
            route.kind,
            note,
            exc,
        )
        report.errors += 1
        return

    # Target route writes a ``became:`` trailer into the inbox note
    # before consume so the archived copy in ``.consumed/`` carries its
    # own provenance (mirrors thinking's convention when it drains
    # ``.failed/`` by hand). Trailer failure is soft — we log and
    # proceed to consume, since the durable target write already
    # succeeded and blocking consume would re-process the note next
    # tick and double-append.
    if target_slug_for_trailer is not None:
        try:
            on_page = target_slug_for_trailer == route.payload["target_path"].stem
            _append_became_trailer(note, target_slug_for_trailer, "update appended" if on_page else "beside the page")
        except (OSError, RuntimeError) as exc:
            logger.warning(
                "memory-worker stage_b: became-trailer append failed for %s: %s "
                "— proceeding to consume anyway",
                note,
                exc,
            )

    # Vault write succeeded — atomic-rename to .consumed/. If the
    # rename fails the writer's output is durable but the note will
    # re-process next tick. The concept writer's merge path is
    # idempotent enough to tolerate this, and an event knows its note;
    # the activity path would double-write a daily line, which is the
    # price of the design (better than losing the routed output).
    try:
        _consume(note, vault)
    except OSError as exc:
        logger.warning(
            "memory-worker stage_b: consume failed for %s after routing: %s",
            note,
            exc,
        )
        report.errors += 1
        return

    if on_route is not None:
        on_route(route)


def run(
    vault: pathlib.Path,
    *,
    journal_path: Optional[pathlib.Path] = None,
    on_route: Optional[Callable[[Route], None]] = None,
) -> DrainReport:
    """Drain the inbox once. Returns a :class:`DrainReport`.

    Parameters
    ----------
    vault
        Root of ``~/alice-mind/`` (the worker's view of the mind
        directory). All inbox / vault / events.jsonl paths resolve
        relative to this.
    journal_path
        Optional path to the write-ahead journal. Currently
        unused — Stage B writes are individually atomic (file
        append for daily/events, full-file write for concept /
        conflict / surface) so the journal isn't required for
        Stage B correctness. Reserved for Stage C/D, which mutate
        existing notes and need rollback on crash.
    on_route
        Optional callback invoked with each successfully-routed
        :class:`Route`. Used by the wake loop / tests to attach
        observability without threading the emitter through every
        writer.

    Empty inbox → no-op, returns a zeroed report.
    """
    report = DrainReport()
    if not parts.is_on(vault, "thinking"):
        _put_job_records_away(vault)
    for note in _scan_inbox(vault):
        report.scanned += 1
        _process_one(note, vault, journal_path, report, on_route=on_route)
    return report


# ---------- predicate extraction (typed-edge Phase 1) ----------


def run_predicate_extraction(
    mind_root: pathlib.Path,
    *,
    schema_path: Optional[pathlib.Path] = None,
    state_path: Optional[pathlib.Path] = None,
    db_path: Optional[pathlib.Path] = None,
    vault_root: Optional[pathlib.Path] = None,
    force_full: bool = False,
) -> Optional[dict[str, Any]]:
    """Extract GBrain-style typed edges from vault notes.

    Runs as a separate operation after Stage B's inbox drain — the
    inbox notes have already been promoted into the vault (via the
    memory worker's routing chain), so scanning the vault picks up
    the newly-consumed content.

    Parameters
    ----------
    mind_root
        Root of ``~/alice-mind/`` (same as :func:`run`'s ``vault``).
    schema_path
        Override for the schema-pack YAML. Defaults to
        ``mind_root/config/typed_edges_schema.yaml``.
    state_path
        Override for the state file. Defaults to
        ``mind_root/config/typed_edges_state.json``.
    db_path
        Override for the cortex-index DB. Defaults to
        ``mind_root/inner/state/cortex-index.db``.
    vault_root
        The folder that DB was built from. Defaults to ``mind_root/cortex-memory``.
    force_full
        Force a full-vault sweep, ignoring ``last_run_at``.

    Returns the extraction report as a dict, or ``None`` if the
    schema pack or DB isn't present (extraction is best-effort — a
    missing schema shouldn't kill the memory worker).
    """
    # Deferred import so tests that don't exercise extraction don't
    # pay the module-load cost.
    from alice_thinking.memory_worker import predicate_extraction

    schema_path = schema_path or mind_root / "config" / "typed_edges_schema.yaml"
    state_path = state_path or mind_root / "config" / "typed_edges_state.json"
    db_path = db_path or mind_root / "inner" / "state" / "cortex-index.db"
    vault_root = vault_root or mind_root / folders.MAIN
    if vault_root != mind_root / folders.MAIN:
        state_path = None                         # how far the worker has got is about the vault itself

    if not schema_path.exists():
        logger.info(
            "memory-worker stage_b: typed_edges schema pack missing at %s — "
            "skipping predicate extraction",
            schema_path,
        )
        return None
    if not db_path.exists():
        logger.info(
            "memory-worker stage_b: cortex-index.db missing at %s — "
            "skipping predicate extraction",
            db_path,
        )
        return None
    if not vault_root.exists():
        logger.info(
            "memory-worker stage_b: vault root missing at %s — "
            "skipping predicate extraction",
            vault_root,
        )
        return None

    report = predicate_extraction.extract_all(
        vault_root, db_path, schema_path, state_path, force_full=force_full
    )
    logger.info(
        "memory-worker stage_b: predicate extraction wrote %d typed edges "
        "over %d notes in %.3fs (%s)",
        report.edges_written,
        report.notes_scanned,
        report.elapsed_seconds,
        report.edges_by_type,
    )
    return report.to_dict()
