"""Cue runner — pre-turn vault lookup for Speaking Alice.

Before Speaking composes a reply, this searches the vault index
(``cortex-index.db``) for the person's message and puts the best few notes
in the prompt:

1. Full-text search for the message, plus Alice's previous reply at a lower
   weight. Chat messages lean on what was just said ("is it back up?").
2. Notes from folders that are mostly history rank a little lower.
3. (Optional, off) notes close in meaning to the message (:mod:`.semantic`)
   are merged in.
4. (Optional, off) an LLM reranks the candidates.
5. The top notes go into a reference packet, each with its best passage
   (:mod:`.excerpt`), and their ``access_count`` is bumped in the
   background.

What to search for is decided by the code that builds the turn
(:mod:`.cue_query`), never by picking apart the rendered prompt.

There are deliberately no popularity, wikilink, typed-edge, title or
trigger-keyword boosts. Measured on real messages they didn't improve
results; see the constants below for the evaluation.

Failure must NEVER break a turn. Every public entry path is wrapped in
try/except and returns an empty packet on any error or when the lookup
runs over its time budget.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import pathlib
import re
import sqlite3
import time
import unicodedata
from dataclasses import dataclass
from typing import Any, Iterable

from indexer.vectors import passages

from . import semantic
from .excerpt import best_passage, contains_all


log = logging.getLogger(__name__)


# Ranking constants. Chosen on part of a set of real messages and checked
# once on the held-out rest: see
# cortex-memory/research/2026-12-23-vault-lookup-query-fix-results.md.

#: Weight of Alice's previous reply relative to the message itself.
CONTEXT_WEIGHT = 0.3
#: Characters of the previous reply to search with.
_CONTEXT_CHARS = 800
#: Multipliers for folders that are mostly history. Everything else is 1.0.
FOLDER_WEIGHTS = {"archive": 0.6, "experiments": 0.6, "research": 0.8, "dailies": 0.8}
#: A message needs this many searchable words to be worth a lookup. Most
#: one-word messages are thanks, greetings or "yes".
MIN_QUERY_WORDS = 2
#: Notes scoring below this are left out, unless they contain every word of
#: the message (short questions can't score high). So a message nothing in
#: the vault fits gets no packet. Tuned on a vault of about 7,500 notes; BM25 scores
#: are lower in a small vault, so set ``cue_runner.min_score`` there.
MIN_SCORE = 14.0
#: Merging word search with meaning search, by rank: 1 / (_RANK_OFFSET + rank),
#: with meaning counting MEANING_WEIGHT as much. A note that does not pass the
#: word rule above is still kept if its meaning stands out from the vault by
#: MIN_STRENGTH standard deviations. Chosen on the tuning messages.
MEANING_WEIGHT = 0.5
MIN_STRENGTH = 4.4
#: With meaning search on, word matches must also score this much per word of
#: the message, because long ones reach MIN_SCORE on common words alone. This
#: helps word search on its own too, and gives most of the gain in staying
#: quiet; it is applied only here so that the default doesn't change.
MIN_SCORE_PER_WORD = 1.75
_RANK_OFFSET = 60
#: Search with at most this many distinct words, so a pasted wall of text
#: stays inside the time budget.
_MAX_QUERY_WORDS = 64
#: Candidates fetched per search before the scores are combined.
_OVER_FETCH = 100
#: Candidates kept for the optional reranker.
_RERANK_POOL = 15

# Defaults pulled from SPEAKING_DEFAULTS["cue_runner"]. Re-stated here
# so build_cue_packet() can fall back when callers pass a partial cfg
# (notably in tests).
_DEFAULT_TOP_N = 3
_DEFAULT_LINE_CAP = 3
_DEFAULT_TIMEOUT_MS = 500
_DEFAULT_PACKET_TOKEN_CEILING = 1000

# Cheap stopword filter for query tokenization. Aim is to drop common
# function words and turn "what's the latest on cozyhem?" into
# ["latest", "cozyhem"]. Conservative: when in doubt keep the word.
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "but",
        "by",
        "do",
        "does",
        "for",
        "from",
        "had",
        "has",
        "have",
        "he",
        "her",
        "his",
        "i",
        "if",
        "in",
        "is",
        "it",
        "its",
        "me",
        "my",
        "no",
        "not",
        "of",
        "on",
        "or",
        "she",
        "so",
        "than",
        "that",
        "the",
        "their",
        "them",
        "they",
        "this",
        "to",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "will",
        "with",
        "you",
        "your",
        "yours",
        "about",
        "into",
        "over",
        "than",
        "then",
        "there",
        "these",
        "those",
        "would",
        "could",
        "should",
        "did",
        "any",
        "all",
        "some",
        # Phase-1 expansion (2026-05-12): 44 additional terms from the
        # preprocessing design doc. See
        # cortex-memory/research/2026-05-12-cue-runner-preprocessing-implementation-plan.md.
        "again",
        "above",
        "although",
        "below",
        "both",
        "being",
        "been",
        "between",
        "can",
        "during",
        "each",
        "few",
        "further",
        "here",
        "him",
        "how",
        "may",
        "might",
        "more",
        "most",
        "must",
        "nor",
        "off",
        "once",
        "our",
        "ours",
        "other",
        "out",
        "shall",
        "same",
        "since",
        "such",
        "through",
        "though",
        "too",
        "under",
        "unless",
        "until",
        "up",
        "us",
        "very",
        "whether",
        "whom",
        "whose",
    }
)

_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]+")
_FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n", re.DOTALL)
_ACCESS_COUNT_RE = re.compile(r"^access_count:\s*(\d+)\s*$", re.MULTILINE)
_LAST_ACCESSED_RE = re.compile(r"^last_accessed:\s*[^\n]*$", re.MULTILINE)
_SPEAKING_ACCESSED_AT_RE = re.compile(
    r"^speaking_accessed_at:\s*[^\n]*$", re.MULTILINE
)
# `last_queried` was a schema ghost until task-0538: the column existed in
# note_metrics but no writer touched it, so 5,971/5,971 rows carried the
# literal string "None" from the indexer's NULL seed. The cue runner now
# writes this column on every retrieval bump so recency-based analysis can
# slice on it. Frontmatter mirror parallels `speaking_accessed_at` so an
# index rebuild that reads frontmatter will not wipe recent bumps.
_LAST_QUERIED_RE = re.compile(
    r"^last_queried:\s*[^\n]*$", re.MULTILINE
)


# ---------------------------------------------------------------------------
# Internal data shapes


@dataclass
class _Candidate:
    """One note found by the search."""

    slug: str
    title: str
    path: str  # vault-relative
    score: float  # higher is better
    matched_lines: list[dict[str, Any]]
    why_relevant: str = ""


# ---------------------------------------------------------------------------
# Tokenization


def _tokenize_query(query: str) -> list[str]:
    """Pull search terms out of a user query.

    Lowercased, stopword-filtered, deduped while preserving order.
    Empty result is possible (e.g. user just said "hi") — the caller
    must short-circuit on that.
    """
    query = unicodedata.normalize("NFKC", query)
    seen: set[str] = set()
    tokens: list[str] = []
    for raw in _TOKEN_RE.findall(query.lower()):
        if len(raw) < 2 or raw in _STOPWORDS:
            continue
        if raw in seen:
            continue
        seen.add(raw)
        tokens.append(raw)
    return tokens


def _build_fts_match(tokens: list[str]) -> str:
    """Compose an FTS5 MATCH expression from raw tokens.

    Quote each token to neutralise FTS5 special characters (``-``,
    ``*``, ``"``, ``(``, ``)``) and join with OR so a partial keyword
    overlap still produces hits.
    """
    quoted: list[str] = []
    for t in tokens:
        cleaned = t.replace('"', "")
        if cleaned:
            quoted.append(f'"{cleaned}"')
    return " OR ".join(quoted)


# ---------------------------------------------------------------------------
# Access bumps


async def _bump_access(
    vault_root: pathlib.Path,
    rel_path: str,
    *,
    db_path: pathlib.Path | None = None,
    slug: str | None = None,
) -> None:
    """Fire-and-forget bump of ``access_count`` + ``last_accessed`` in
    a note's frontmatter AND (when ``db_path`` is provided) in the
    cortex-index ``note_metrics`` table.

    Best-effort across both writes: a missing frontmatter, a permissions
    error, or a race with another writer all silently no-op. The two
    writes are independent — if one succeeds and the other fails, we
    log a debug warning but never raise. Both stores are recoverable
    from each other (the seed script reconciles the DB from the
    markdown source of truth on demand). See
    ``cortex-memory/research/2026-05-11-note-metrics-data-pipeline-design.md``
    for the rationale.

    Mirrors the logic in :func:`alice_speaking.tools.memory._bump_access`
    but lives here so the cue runner doesn't import a sibling tools
    module.
    """

    def _do_bump() -> None:
        path = vault_root / rel_path
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return
        fm_match = _FRONTMATTER_RE.match(text)
        if not fm_match:
            return
        fm = fm_match.group(1)
        today = datetime.date.today().isoformat()
        # Update or append last_accessed.
        if _LAST_ACCESSED_RE.search(fm):
            new_fm = _LAST_ACCESSED_RE.sub(f"last_accessed: {today}", fm, count=1)
        else:
            new_fm = fm.rstrip() + f"\nlast_accessed: {today}"
        # Increment access_count.
        ac_match = _ACCESS_COUNT_RE.search(new_fm)
        if ac_match:
            cur = int(ac_match.group(1))
            new_fm = _ACCESS_COUNT_RE.sub(f"access_count: {cur + 1}", new_fm, count=1)
        else:
            new_fm = new_fm.rstrip() + "\naccess_count: 1"
        # Mirror the DB write of speaking_accessed_at into frontmatter so
        # an index rebuild (which reseeds note_metrics from frontmatter)
        # doesn't wipe the column back to NULL. Matches the datetime('now')
        # precision the DB path uses.
        now_ts = datetime.datetime.utcnow().isoformat(timespec="seconds")
        if _SPEAKING_ACCESSED_AT_RE.search(new_fm):
            new_fm = _SPEAKING_ACCESSED_AT_RE.sub(
                f"speaking_accessed_at: {now_ts}", new_fm, count=1
            )
        else:
            new_fm = new_fm.rstrip() + f"\nspeaking_accessed_at: {now_ts}"
        # Mirror `last_queried` the same way (task-0538). Same `now_ts` so
        # both columns share a timestamp per bump — a downstream analyst
        # comparing the two doesn't see spurious sub-second skew.
        if _LAST_QUERIED_RE.search(new_fm):
            new_fm = _LAST_QUERIED_RE.sub(
                f"last_queried: {now_ts}", new_fm, count=1
            )
        else:
            new_fm = new_fm.rstrip() + f"\nlast_queried: {now_ts}"
        new_text = "---\n" + new_fm + "\n---\n" + text[fm_match.end() :]
        try:
            path.write_text(new_text, encoding="utf-8")
        except OSError:
            return

    def _do_db_bump() -> None:
        # Resolve the slug we should target. Prefer the explicit slug
        # passed in (matches what the cue runner saw in the FTS row).
        # Fall back to filename stem — matches build_index.slug_for's
        # common case (the disambiguated-collision case only kicks in
        # for the handful of duplicate stems in the vault, and we'd
        # rather miss those than incorrectly bump a sibling note).
        target_slug = slug or pathlib.Path(rel_path).stem
        if not target_slug or db_path is None:
            return
        conn = sqlite3.connect(str(db_path))
        try:
            # Upsert so we tolerate a row that hasn't been seeded yet
            # (rare — the indexer seeds every slug — but defensive).
            conn.execute(
                """
                INSERT INTO note_metrics(slug, access_count, speaking_accessed_at, last_queried)
                VALUES(?, 1, datetime('now'), datetime('now'))
                ON CONFLICT(slug) DO UPDATE SET
                    access_count = access_count + 1,
                    speaking_accessed_at = datetime('now'),
                    last_queried = datetime('now')
                """,
                (target_slug,),
            )
            conn.commit()
        finally:
            conn.close()

    try:
        await asyncio.to_thread(_do_bump)
    except Exception:  # noqa: BLE001
        # Truly best-effort. We don't want a stray FS error to leak
        # into the turn loop via an uncaught task exception.
        log.debug("access_count bump failed for %s", rel_path, exc_info=True)

    if db_path is not None:
        try:
            await asyncio.to_thread(_do_db_bump)
        except Exception:  # noqa: BLE001
            # DB write failures are independently best-effort. The
            # frontmatter is the source of truth; the seed script can
            # reconcile any drift.
            log.debug(
                "note_metrics bump failed for slug=%s db=%s",
                slug or rel_path,
                db_path,
                exc_info=True,
            )


# ---------------------------------------------------------------------------
# Search


def _search(
    db_path: pathlib.Path,
    query_words: list[str],
    context_words: list[str],
    *,
    limit: int,
    line_cap: int,
    min_score: float,
    excluded: frozenset[str] = frozenset(),
    meaning: list[semantic.Hit] | None = None,
) -> list[_Candidate]:
    """Rank notes for a message. Synchronous; run it in a thread.

    A note's score is its BM25 score for the message plus
    ``CONTEXT_WEIGHT`` times its score for the previous reply, times its
    folder's weight. A note is kept if it scores ``min_score`` or contains
    every word of the message. ``meaning`` adds notes found by meaning; see
    ``MEANING_WEIGHT``.
    """
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        def bm25(words: list[str]) -> dict[int, float]:
            if not words:
                return {}
            rows = conn.execute(
                "SELECT rowid, rank FROM notes_fts WHERE notes_fts MATCH ? "
                "ORDER BY rank LIMIT ?",
                (_build_fts_match(words), _OVER_FETCH),
            )
            return {rowid: -rank for rowid, rank in rows}  # ranks are negative

        def notes(column: str, values: list[Any]) -> list[tuple[int, str, str]]:
            marks = ",".join("?" * len(values))
            return [
                row
                for row in conn.execute(
                    f"SELECT rowid, slug, path FROM notes WHERE {column} IN ({marks})",
                    values,
                )
                if row[1] not in excluded
            ]

        # The previous reply only reorders notes the message itself matches,
        # so small talk after a long reply doesn't look that reply up again.
        context = bm25(context_words)
        scores = {
            rowid: score + CONTEXT_WEIGHT * context.get(rowid, 0.0)
            for rowid, score in bm25(query_words).items()
        }
        scores = {
            rowid: scores[rowid] * FOLDER_WEIGHTS.get(path.split("/")[0], 1.0)
            for rowid, _, path in notes("rowid", list(scores))
        }
        ranked = sorted(scores, key=lambda rowid: (scores[rowid], rowid), reverse=True)

        hits: dict[int, semantic.Hit] = {}
        if meaning is not None:
            min_score = max(min_score, MIN_SCORE_PER_WORD * len(query_words))
            # The vectors can lag the index a little: notes that are gone
            # drop out here.
            rowids = {path: rowid for rowid, _, path in notes("path", [h.path for h in meaning])}
            hits = {rowids[h.path]: h for h in meaning if h.path in rowids}
            merged: dict[int, float] = {}
            for order, weight in ((ranked[: semantic.LIMIT], 1.0), (hits, MEANING_WEIGHT)):
                for rank, rowid in enumerate(order, start=1):
                    merged[rowid] = merged.get(rowid, 0.0) + weight / (_RANK_OFFSET + rank)
            ranked = sorted(merged, key=lambda rowid: (merged[rowid], rowid), reverse=True)

        out: list[_Candidate] = []
        for rowid in ranked[:limit]:
            slug, title, path, body = conn.execute(
                "SELECT slug, title, path, body FROM notes WHERE rowid = ?", (rowid,)
            ).fetchone()
            title, body = title or slug, body or ""
            score = scores.get(rowid, 0.0)
            by_words = score >= min_score or (
                rowid in scores and contains_all(f"{title} {body}", query_words)
            )
            hit = hits.get(rowid)
            if not by_words and (hit is None or hit.strength < MIN_STRENGTH):
                continue
            first = 1
            text = body
            if not by_words and hit is not None:
                # Show the part that matched; it may share no word with the
                # message. The note may have been shortened since.
                parts = passages(title, body)
                if hit.passage < len(parts) and parts[hit.passage][0]:
                    first, last, _ = parts[hit.passage]
                    text = "\n".join(body.split("\n")[first - 1 : last])
            lines = best_passage(text, query_words + context_words, line_cap)
            for line in lines:
                line["n"] += first - 1
            out.append(_Candidate(slug, title, path or "", score, lines))
        return out
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Reranker (Phase 2 — gated)


async def _call_reranker(
    query: str,
    candidates: list[_Candidate],
    cfg: dict[str, Any],
) -> list[_Candidate]:
    """Rerank ``candidates`` with a configured raw LLM call.

    On any error (network, malformed response, hallucinated slug)
    return the input ``candidates`` unchanged so the caller falls
    back to the search order.
    """
    reranker_cfg = cfg.get("reranker", {})
    model = reranker_cfg.get("model", "")
    if not model:
        log.debug("reranker model not configured; reranker disabled")
        return candidates
    timeout_s = reranker_cfg.get("timeout_ms", 1500) / 1000.0
    endpoint = reranker_cfg.get("litellm_endpoint") or os.environ.get(
        "LITELLM_BASE_URL", ""
    )
    api_key = reranker_cfg.get("api_key") or os.environ.get("LITELLM_MASTER_KEY", "")

    candidates_block = _format_candidates_for_rerank(candidates)
    prompt = (
        f"User query: {query}\n\n"
        "Below are candidate vault notes pulled by FTS. Rerank by "
        "relevance to the query and return a JSON list of "
        '{"slug": "<slug>", "score": <0..1>, "why_relevant": "<one '
        'sentence>"} objects, top first. Cap at 5 entries. Do not '
        "invent slugs that aren't in the candidates. Return [] if "
        "nothing is relevant.\n\n"
        f"Candidates:\n{candidates_block}"
    )
    try:
        from core.llm_client import LLMClient

        client = LLMClient(
            **({"endpoint": endpoint} if endpoint else {}),
                model=model,
            api_key=api_key,
            temperature=0.0,
            timeout_seconds=timeout_s,
            max_tokens=600,
        )
        text = await asyncio.wait_for(
            client.complete_text(prompt),
            timeout=timeout_s,
        )
    except (asyncio.TimeoutError, Exception):  # noqa: BLE001
        log.debug("reranker call failed; falling back to search order", exc_info=True)
        return candidates

    return _apply_rerank(text, candidates)


def _format_candidates_for_rerank(candidates: list[_Candidate]) -> str:
    lines: list[str] = []
    for c in candidates:
        snippet = " | ".join(ml["text"][:120] for ml in c.matched_lines[:3])
        lines.append(f"- slug: {c.slug}\n  title: {c.title}\n  matched: {snippet}")
    return "\n".join(lines)


def _apply_rerank(model_text: str, candidates: list[_Candidate]) -> list[_Candidate]:
    """Parse reranker JSON output and reorder ``candidates``.

    Hallucinated slugs (not in the input) are dropped. Any parse
    failure returns the input list unchanged.
    """
    try:
        # The model may wrap JSON in prose; pull the first ``[...]``.
        match = re.search(
            r"\[\s*(?:\{.*?\})?(?:\s*,\s*\{.*?\})*\s*\]", model_text, re.DOTALL
        )
        if match is None:
            return candidates
        parsed = json.loads(match.group(0))
    except (json.JSONDecodeError, ValueError):
        return candidates
    if not isinstance(parsed, list):
        return candidates

    by_slug = {c.slug: c for c in candidates}
    reordered: list[_Candidate] = []
    seen: set[str] = set()
    for entry in parsed:
        if not isinstance(entry, dict):
            continue
        slug = entry.get("slug")
        if not isinstance(slug, str) or slug not in by_slug or slug in seen:
            continue
        cand = by_slug[slug]
        why = entry.get("why_relevant", "")
        if isinstance(why, str):
            cand.why_relevant = why.strip()
        reordered.append(cand)
        seen.add(slug)
    if not reordered:
        return candidates
    # Append any candidates the reranker dropped, after the reranked
    # ones, so the caller's top-N cut still has fallback content if
    # the reranker returned a single relevant entry.
    for c in candidates:
        if c.slug not in seen:
            reordered.append(c)
    return reordered


# ---------------------------------------------------------------------------
# Packet formatter


def _format_packet(candidates: list[_Candidate], packet_token_ceiling: int) -> str:
    """Render the final candidates into the prompt-prefix string.

    Stops adding entries once ``packet_token_ceiling`` (estimated as
    chars/4) is exceeded. Empty candidate list returns ``""`` — the
    caller's ``if cue_packet`` short-circuits with no preamble.
    """
    if not candidates:
        return ""

    char_budget = packet_token_ceiling * 4
    parts: list[str] = ["[VAULT CONTEXT — top matches for your query]", ""]
    used = sum(len(p) + 1 for p in parts)
    for idx, c in enumerate(candidates, start=1):
        block_lines: list[str] = [f"{idx}. **{c.title}** (`{c.slug}`)"]
        for ml in c.matched_lines:
            block_lines.append(f"   > L{ml['n']}: {ml['text']}")
        if c.why_relevant:
            block_lines.append(f"   _Why relevant: {c.why_relevant}_")
        block = "\n".join(block_lines) + "\n"
        if used + len(block) > char_budget and idx > 1:
            break
        parts.append(block)
        used += len(block)
    parts.append("[End vault context]")
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Public entry point


@dataclass
class CueContext:
    """Result of a cue-runner build.

    ``text`` is the rendered prompt-prefix block (or ``""`` when the
    cue runner short-circuits). ``candidates`` is a list of JSON-safe
    dicts (``slug``, ``title``, ``score``, ``matched_lines``,
    ``why_relevant``) — one per note that made the final top-N cut.
    Empty list when ``text`` is empty.
    """

    text: str
    candidates: list[dict[str, Any]]


def _candidate_to_log_dict(c: _Candidate) -> dict[str, Any]:
    """Project a ``_Candidate`` down to JSON-safe fields suitable for
    persistence in the per-turn log. ``matched_lines`` is already a
    list of ``{"n": int, "text": str}`` dicts so it passes through.
    """
    return {
        "slug": c.slug,
        "title": c.title,
        "score": c.score,
        "matched_lines": c.matched_lines,
        "why_relevant": c.why_relevant,
    }


_EMPTY_CUE_CONTEXT = CueContext(text="", candidates=[])


async def build_cue_context(
    query: str,
    cfg: dict[str, Any],
    *,
    context: str = "",
    min_words: int = MIN_QUERY_WORDS,
    db_path: pathlib.Path | None = None,
    vault_root: pathlib.Path | None = None,
    context_slugs: Iterable[str] = (),
) -> CueContext:
    """Look up ``query`` and return the rendered packet plus the notes in it.

    Empty when the message has too little to search for, nothing matches,
    or anything goes wrong. This runs before every Speaking turn, so it
    never raises.

    Parameters
    ----------
    query
        The person's message (see :mod:`.cue_query`).
    cfg
        ``cfg.speaking["cue_runner"]``. Must contain ``enabled``;
        everything else has defaults.
    context
        Alice's previous reply in this conversation, or ``""``.
    min_words
        Look up nothing when the message has fewer searchable words.
    db_path, vault_root
        Overrides for the index and the vault it was built from.
    context_slugs
        Notes to leave out, e.g. ones already in the conversation.
    """
    if not cfg.get("enabled", False):
        return _EMPTY_CUE_CONTEXT
    start = time.monotonic()
    words: list[str] = []

    async def log_event(event: str, **fields: Any) -> None:
        if cfg.get("observability", True):
            await _log_cue_event(
                {
                    "schema_version": 2,
                    "ts": time.time(),
                    "event": event,
                    "query_tokens": len(words),
                    "latency_ms": int((time.monotonic() - start) * 1000),
                    **fields,
                }
            )

    try:
        words = _tokenize_query(query)[:_MAX_QUERY_WORDS]
        if len(words) < max(1, min_words):
            await log_event("cue_runner_empty", reason="too_few_words")
            return _EMPTY_CUE_CONTEXT
        resolved_db = _resolve_db_path(cfg, db_path)
        if not resolved_db.exists():
            await log_event("cue_runner_empty", reason="no_index")
            return _EMPTY_CUE_CONTEXT

        top_n = int(cfg.get("top_n", _DEFAULT_TOP_N))
        rerank = bool((cfg.get("reranker") or {}).get("enabled", False))
        hits, meaning = None, "off"
        if cfg.get("semantic", False) is True:
            hits, meaning = await semantic.search(resolved_db, query)
        try:
            candidates = await asyncio.wait_for(
                asyncio.to_thread(
                    _search,
                    resolved_db,
                    words,
                    _tokenize_query(context[:_CONTEXT_CHARS])[:_MAX_QUERY_WORDS],
                    limit=max(top_n, _RERANK_POOL) if rerank else top_n,
                    line_cap=int(cfg.get("per_note_line_cap", _DEFAULT_LINE_CAP)),
                    min_score=float(cfg.get("min_score", MIN_SCORE)),
                    excluded=frozenset(context_slugs),
                    meaning=hits,
                ),
                timeout=cfg.get("timeout_ms", _DEFAULT_TIMEOUT_MS) / 1000.0,
            )
        except asyncio.TimeoutError:
            await log_event("cue_runner_empty", reason="timeout")
            return _EMPTY_CUE_CONTEXT
        if not candidates:
            await log_event("cue_runner_empty", reason="no_match", meaning=meaning)
            return _EMPTY_CUE_CONTEXT
        if rerank:
            candidates = await _call_reranker(query, candidates, cfg)

        final = candidates[:top_n]
        packet = _format_packet(
            final, int(cfg.get("packet_token_ceiling", _DEFAULT_PACKET_TOKEN_CEILING))
        )
        # Fire-and-forget: the bumps must not hold up the turn.
        resolved_vault = _resolve_vault_root(vault_root)
        for c in final:
            if c.path:
                _spawn_bump(resolved_vault, c.path, db_path=resolved_db, slug=c.slug)
        await log_event(
            "cue_runner_match",
            top_n=top_n,
            packet_tokens_est=len(packet) // 4,
            meaning=meaning,
            candidates=[{"slug": c.slug, "score": c.score} for c in final],
        )
        return CueContext(
            text=packet, candidates=[_candidate_to_log_dict(c) for c in final]
        )
    except Exception as exc:  # noqa: BLE001
        log.exception("cue_runner: unexpected error; returning empty packet")
        await log_event("cue_runner_error", error=str(exc)[:200])
        return _EMPTY_CUE_CONTEXT


async def build_cue_packet(
    query: str,
    cfg: dict[str, Any],
    *,
    db_path: pathlib.Path | None = None,
    vault_root: pathlib.Path | None = None,
    context_slugs: Iterable[str] = (),
) -> str:
    """Backwards-compatible wrapper around :func:`build_cue_context`.

    Returns only the rendered packet text. Callers that need the
    structured candidate list (e.g. the per-turn log) should call
    :func:`build_cue_context` directly.
    """
    ctx = await build_cue_context(
        query,
        cfg,
        db_path=db_path,
        vault_root=vault_root,
        context_slugs=context_slugs,
    )
    return ctx.text


# ---------------------------------------------------------------------------
# Helpers that don't need to live inside the try/except


def _resolve_db_path(
    cfg: dict[str, Any], explicit: pathlib.Path | None
) -> pathlib.Path:
    if explicit is not None:
        return explicit
    raw = cfg.get("db_path") or ""
    if raw:
        return pathlib.Path(raw)
    return pathlib.Path.home() / "alice-mind" / "inner" / "state" / "cortex-index.db"


def _resolve_vault_root(explicit: pathlib.Path | None) -> pathlib.Path:
    if explicit is not None:
        return explicit
    return pathlib.Path.home() / "alice-mind" / "cortex-memory"


# ---------------------------------------------------------------------------
# Privacy isolation — cozylobe-cortex opt-in (Phase 4 of #381)
#
# The default cue-runner code path above queries the main cortex-index.db
# only. cozylobe-cortex notes — rooms, sensors, motion guesses,
# trajectories — must NOT surface in unrelated Speaking turns (design
# §4.6 of 2026-05-26-cozylobe-motion-cortex.md).
#
# The two indices are physically separate files: cortex-index.db lives
# at the path :func:`_resolve_db_path` returns; cozylobe-cortex-index.db
# is at :data:`COZYLOBE_DB_PATH` below. Since :func:`build_cue_context`
# only opens whatever ``db_path`` resolves to, the cue runner CANNOT
# accidentally surface cozylobe-cortex notes — the structural separation
# is the privacy boundary, not a runtime filter.
#
# When a caller explicitly wants cozylobe-cortex retrieval (cozylobe
# itself doing a deep-dive query, or thinking reasoning about motion
# patterns), they pass ``vault="cozylobe"`` to :func:`build_cue_context`
# or wire the COZYLOBE_DB_PATH + COZYLOBE_VAULT_ROOT through directly.

COZYLOBE_DB_PATH = (
    pathlib.Path.home() / "alice-mind" / "inner" / "state" / "cozylobe-cortex-index.db"
)
COZYLOBE_VAULT_ROOT = pathlib.Path.home() / "alice-mind" / "cozylobe-cortex"
VAULT_COZYLOBE = "cozylobe"
VAULT_DEFAULT = "default"


def resolve_vault_paths(
    vault: str = VAULT_DEFAULT,
) -> tuple[pathlib.Path, pathlib.Path]:
    """Return ``(db_path, vault_root)`` for a named vault.

    Public seam for callers that want to opt into the cozylobe-cortex
    index without hardcoding the paths. ``vault="default"`` returns the
    main cortex-memory paths; ``vault="cozylobe"`` returns the
    cozylobe-cortex paths. Anything else raises ``ValueError`` — better
    a loud error than silently mixing the two.
    """
    if vault == VAULT_COZYLOBE:
        return COZYLOBE_DB_PATH, COZYLOBE_VAULT_ROOT
    if vault == VAULT_DEFAULT:
        return (
            pathlib.Path.home() / "alice-mind" / "inner" / "state" / "cortex-index.db",
            pathlib.Path.home() / "alice-mind" / "cortex-memory",
        )
    raise ValueError(
        f"unknown vault {vault!r}; expected {VAULT_DEFAULT!r} or {VAULT_COZYLOBE!r}"
    )


def _spawn_bump(
    vault_root: pathlib.Path,
    rel_path: str,
    *,
    db_path: pathlib.Path | None = None,
    slug: str | None = None,
) -> None:
    """Schedule a fire-and-forget access_count bump.

    No-ops cleanly when there's no running event loop (e.g. during
    synchronous unit tests that probe the helper directly).
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(
        _bump_access(vault_root, rel_path, db_path=db_path, slug=slug)
    )
    # Swallow any exception from the background task so it doesn't
    # surface as an "unhandled exception" warning.
    task.add_done_callback(_log_bump_failure)


def _log_bump_failure(task: "asyncio.Task[Any]") -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.debug("cue_runner: access_count bump task failed: %r", exc)


# ---------------------------------------------------------------------------
# Per-turn observability log
#
# One JSONL event per Speaking turn that hits the cue runner. Sidecar file
# alongside the other inner/state/ runtime artifacts (quiet-queue.jsonl,
# vault-access-log.jsonl). Three event types: cue_runner_match,
# cue_runner_empty (with a ``reason``) and cue_runner_error. Schema v2
# dropped the per-boost fields of v1
# (cortex-memory/research/2026-07-21-cue-runner-observability-design.md).
#
# The write is off-thread (asyncio.to_thread) so the ~1ms disk-append
# doesn't stall the event loop, but IS awaited so scheduling can't drop
# it (a bare `asyncio.to_thread(...)` returns an unscheduled coroutine
# that GC eats — the log would never fire). Any exception in the write
# is swallowed here so a bad disk state cannot break a Speaking turn.

_CUE_EVENT_PATH = (
    pathlib.Path.home() / "alice-mind" / "inner" / "state" / "cue-runner-events.jsonl"
)


async def _log_cue_event(event: dict[str, Any]) -> None:
    """Append one JSONL event to ``cue-runner-events.jsonl``.

    Best-effort: any exception during path setup or the append is
    logged at debug level and swallowed. The caller's happy path must
    NEVER be broken by an observability write failure.
    """

    def _do_write() -> None:
        try:
            _CUE_EVENT_PATH.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            log.debug(
                "cue_runner: could not create %s parent dir",
                _CUE_EVENT_PATH,
                exc_info=True,
            )
            return
        try:
            line = json.dumps(event, separators=(",", ":"))
        except (TypeError, ValueError):
            log.debug("cue_runner: event not JSON-serialisable", exc_info=True)
            return
        try:
            with _CUE_EVENT_PATH.open("a", encoding="utf-8") as fh:
                fh.write(line)
                fh.write("\n")
        except OSError:
            log.debug(
                "cue_runner: failed to append event to %s",
                _CUE_EVENT_PATH,
                exc_info=True,
            )

    try:
        await asyncio.to_thread(_do_write)
    except Exception:  # noqa: BLE001
        # Belt-and-suspenders: _do_write already swallows OSError; this
        # catches anything the to_thread wrapper itself might raise so
        # the observability path is truly non-blocking to the turn.
        log.debug("cue_runner: _log_cue_event dispatch failed", exc_info=True)


__all__ = [
    "CONTEXT_WEIGHT",
    "COZYLOBE_DB_PATH",
    "COZYLOBE_VAULT_ROOT",
    "CueContext",
    "FOLDER_WEIGHTS",
    "MIN_QUERY_WORDS",
    "MIN_SCORE",
    "VAULT_COZYLOBE",
    "VAULT_DEFAULT",
    "build_cue_context",
    "build_cue_packet",
    "resolve_vault_paths",
]
