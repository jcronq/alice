"""Household-name correction after STT: Parakeet hears "Addie" as "Annie" /
"Anne". Only capitalized words (Parakeet capitalizes names) are touched, and
only on a high-confidence match:

* an explicit alias (``ALICE_CONSOLE_STT_NAME_FIXES``, default
  ``Annie=Addie,Anne=Addie``) whose target is a household name, or
* one edit away from exactly one household name of 5+ letters, same first
  and last letter ("Kathie" → "Katie").

Household names: ``ALICE_CONSOLE_HOUSEHOLD_NAMES`` (default Addie, Katie,
Jason) plus everyone enrolled for voice ID. A word that is itself a
household name is never changed. Never logs text.
"""
from __future__ import annotations

import os
import re

DEFAULT_NAMES = "Addie,Katie,Jason"
DEFAULT_FIXES = "Annie=Addie,Anne=Addie"
_WORD = re.compile(r"\b[A-Z][a-z]{2,}\b")


def _split(raw: str) -> list[str]:
    return [x.strip() for x in (raw or "").split(",") if x.strip()]


def household() -> list[str]:
    names = _split(os.environ.get("ALICE_CONSOLE_HOUSEHOLD_NAMES", DEFAULT_NAMES))
    try:
        from . import speaker as _speaker
        for slug, v in (_speaker.enrolled() or {}).items():
            names.append(str((v or {}).get("display") or slug).strip())
    except Exception:  # speaker ID unavailable: config names only
        pass
    out: list[str] = []
    for n in names:
        n = n[:1].upper() + n[1:].lower() if n.isalpha() else ""
        if n and n not in out:
            out.append(n)
    return out


def fixes(names: list[str]) -> dict[str, str]:
    out = {}
    for pair in _split(os.environ.get("ALICE_CONSOLE_STT_NAME_FIXES", DEFAULT_FIXES)):
        a, _, b = pair.partition("=")
        a, b = a.strip().capitalize(), b.strip().capitalize()
        if a and b in names and a not in names:
            out[a] = b
    return out


def _dist1(a: str, b: str) -> bool:
    """Exactly one substitution / insertion / deletion apart."""
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    s, t = (a, b) if len(a) < len(b) else (b, a)
    return any(t[:i] + t[i + 1:] == s for i in range(len(t)))


def correct(text: str, names: list[str] | None = None) -> str:
    if not text:
        return text
    names = household() if names is None else names
    if not names:
        return text
    alias = fixes(names)
    near = [n for n in names if len(n) >= 5]

    def sub(m: re.Match) -> str:
        w = m.group(0)
        if w in names:
            return w
        if w in alias:
            return alias[w]
        lw = w.lower()
        hits = [n for n in near if lw[0] == n[0].lower() and lw[-1] == n[-1].lower()
                and _dist1(lw, n.lower())]
        return hits[0] if len(hits) == 1 else w

    return _WORD.sub(sub, text)
