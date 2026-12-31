"""Whose Alice this is, in what the status site tells her.

``called`` in ``status-server/`` in the mind, one line, which the app writes when the owner says
what she should call them; else ``ALICE_OWNER_NAME`` in ``alice.env`` (the installer asks for it).
Neither: the texts stay as written in ``server.py``. The file is read on every use, so a new name
needs no restart. Only our own wording is changed, never what somebody wrote."""

from __future__ import annotations

import os
import re
from pathlib import Path

WRITTEN = "Jason"          # the name and the "he" the texts were written with
_THEY = {"he": "they", "him": "them", "his": "their", "he's": "they're"}
_WORDS = re.compile(rf"\b({WRITTEN}|[Hh]e's|[Hh]e|[Hh]im|[Hh]is)\b")


FILE = "called"
_folder: Path | None = None
#: The texts of the modules given to ``apply``, as written, and the name they have now.
_texts: list[tuple[dict, dict]] = []
_now = WRITTEN


def _clean(raw: str) -> str:
    """On one line and short: it goes into prompts."""
    return " ".join(re.sub(r"[^\w .'-]", "", raw).split())[:40]


def name() -> str:
    """The owner's name."""
    chosen = ""
    if _folder is not None:
        try:
            chosen = _clean((_folder / FILE).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            pass
    return chosen or _clean(os.environ.get("ALICE_OWNER_NAME", "")) or WRITTEN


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


def _in(value: object) -> bool:
    return isinstance(value, str) and bool(_WORDS.search(value))


def _put(namespace: dict, written: dict) -> None:
    for key, value in written.items():
        namespace[key] = named(value) if isinstance(value, str) else {k: named(v) for k, v in value.items()}


def apply(namespace: dict, folder: Path | None = None) -> None:
    """All texts of a module (its upper-case constants), once, when the site starts. ``folder``:
    where ``called`` is. :func:`refresh` follows it."""
    global _folder, _now
    _folder = folder or _folder
    written = {key: value for key, value in namespace.items() if key.isupper() and (
        _in(value) or isinstance(value, dict) and all(isinstance(v, str) for v in value.values()) and any(map(_in, value.values())))}
    _texts.append((namespace, written))
    _now = name()
    _put(namespace, written)


def refresh() -> None:
    """After a new name: the texts again."""
    global _now
    if _texts and (who := name()) != _now:
        _now = who
        for namespace, written in _texts:
            _put(namespace, written)
