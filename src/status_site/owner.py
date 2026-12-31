"""Whose Alice this is, in what the status site tells her.

``ALICE_OWNER_NAME`` in ``alice.env`` (the installer asks for it). Unset, the texts stay as written
in ``server.py``. Only our own wording is changed, never what somebody wrote."""

from __future__ import annotations

import os
import re

WRITTEN = "Jason"          # the name and the "he" the texts were written with
_THEY = {"he": "they", "him": "them", "his": "their", "he's": "they're"}
_WORDS = re.compile(rf"\b({WRITTEN}|[Hh]e's|[Hh]e|[Hh]im|[Hh]is)\b")


def name() -> str:
    """The owner's name, on one line and short: it goes into prompts."""
    return " ".join(re.sub(r"[^\w .'-]", "", os.environ.get("ALICE_OWNER_NAME", "")).split())[:40] or WRITTEN


def named(text: str) -> str:
    """One of our texts, for this owner."""
    who = name()
    if who == WRITTEN:
        return text

    def sub(m: re.Match) -> str:
        w = m.group(1)
        if w == WRITTEN:
            return who
        they = _THEY[w.lower()]
        return they.capitalize() if w[0].isupper() else they

    return _WORDS.sub(sub, text)


def apply(namespace: dict) -> None:
    """All texts of a module (its upper-case constants), once, when the site starts."""
    if name() == WRITTEN:
        return
    for key, value in list(namespace.items()):
        if not key.isupper():
            continue
        if isinstance(value, str):
            namespace[key] = named(value)
        elif isinstance(value, dict) and value and all(isinstance(v, str) for v in value.values()):
            namespace[key] = {k: named(v) for k, v in value.items()}
