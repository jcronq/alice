"""Pick the passage of a note that best answers a query.

Notes often start with metadata and blocks of bare wikilinks. Taking the
first lines that contain any query word returned mostly those, so this
scores short runs of real prose instead and returns the best one.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any, Iterable

_WORD_RE = re.compile(r"[a-z0-9]+")
_WIKILINK_RE = re.compile(r"\[\[[^\]]*\]\]")
#: ``key: value`` metadata that leaked into the note body.
_METADATA_RE = re.compile(
    r"^(slug|title|tags|aliases|domain|status|note_type|created|updated|sources?"
    r"|references|related|derived_from|trigger_keywords|access_count|confidence"
    r"|last_accessed|last_queried|speaking_accessed_at)\s*:",
    re.IGNORECASE,
)
_SUFFIXES = ("ings", "ing", "ed", "es", "s")
_WINDOW = 3
_LINE_CHARS = 280


def _stem(word: str) -> str:
    for suffix in _SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[: -len(suffix)]
    return word


def _stems(text: str) -> set[str]:
    return {_stem(w) for w in _WORD_RE.findall(text.lower())}


def contains_all(text: str, words: Iterable[str]) -> bool:
    """True when ``text`` has every one of ``words``, whatever the ending."""
    return set().union(*(_stems(w) for w in words)) <= _stems(text)


def contains_any(text: str, words: Iterable[str]) -> bool:
    """True when ``text`` has one of ``words``, whatever the ending."""
    return not set().union(*(_stems(w) for w in words)).isdisjoint(_stems(text))


def is_noise(line: str) -> bool:
    """True for lines that say nothing on their own: blanks, rules,
    leaked metadata, and lists that are only (or start with) wikilinks."""
    text = line.strip()
    if len(text) < 3 or not _WORD_RE.search(text.lower()):
        return True
    if _METADATA_RE.match(text) or text.lstrip("> ").startswith("[!told]"):
        return True
    bare = text.lstrip("-*•> ").lstrip("\"'")
    if bare.startswith("[["):
        # "- [[note]]" and "- [[note]] — its title" are link lists; prose
        # that merely opens with a link has a lot more after it.
        return len(_WIKILINK_RE.sub("", bare)) < 80
    return False


def _clip(text: str, stems: set[str]) -> str:
    """Trim a long line to ``_LINE_CHARS`` around its first matching word."""
    if len(text) <= _LINE_CHARS:
        return text
    start = 0
    for m in _WORD_RE.finditer(text.lower()):
        if _stem(m.group()) in stems:
            start = max(0, m.start() - _LINE_CHARS // 3)
            break
    if start:
        # Begin on a word boundary.
        cut = text.find(" ", start)
        start = cut + 1 if 0 <= cut < start + 40 else start
    piece = text[start : start + _LINE_CHARS].rstrip()
    return ("…" if start else "") + piece + ("…" if start + _LINE_CHARS < len(text) else "")


def best_passage(
    body: str, terms: Iterable[str], max_lines: int = _WINDOW
) -> list[dict[str, Any]]:
    """Return up to ``max_lines`` nearby lines as ``{"n", "text"}`` dicts.

    ``n`` is the 1-indexed line in ``body``. Runs are scored by how many
    different query words they contain, mostly in their first line; words
    that are rare in the note count for more. With no match (the title matched, not the text) the
    note's opening prose is returned.
    """
    stems = set().union(*(_stems(t) for t in terms)) if terms else set()
    lines = [
        (n, line.strip())
        for n, line in enumerate(body.split("\n"), start=1)
        if not is_noise(line)
    ]
    if not lines or max_lines < 1:
        return []
    size = min(_WINDOW, max_lines)
    hits = [_stems(text) & stems for _, text in lines]
    seen = Counter(s for h in hits for s in h)

    best, best_score = None, 0.0
    for i in range(len(lines)):
        if not hits[i]:
            continue  # a passage starts on a line that matches
        nearby = set().union(*hits[i : i + size]) - hits[i]
        score = sum(seen[s] ** -0.5 for s in hits[i])
        score += 0.5 * sum(seen[s] ** -0.5 for s in nearby)
        if score > best_score:
            best, best_score = i, score
    if best is None:
        prose = [i for i, (_, text) in enumerate(lines) if not text.startswith("#")]
        best = prose[0] if prose else 0
    return [{"n": n, "text": _clip(t, stems)} for n, t in lines[best : best + size]]
