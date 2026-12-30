"""The line that says how far out a passage may go (``core.passages``), told from the passage itself.

Nothing but the standard library: the indexer runs without anything else.
"""

from __future__ import annotations

import re

_HEAD = re.compile(r" {0,3}> ?\[!told\][+-]? +[a-z][a-z ]*? · by [^·]+ · (?:\d{4}-\d\d-\d\d|undated) · [\w.-]+ *")
_QUOTE = re.compile(r" {0,3}> ?")
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")


def without(text: str) -> str:
    """``text`` as if its passages had no marks: an empty line for each mark, and the ``>`` of its passage is gone. The lines keep
    their numbers. What isn't a whole mark stays, and so does an example in a code block. Without a mark it is ``text`` itself."""
    if "[!told]" not in text:
        return text
    out: list[str] = []
    inside, fence = False, ""
    for line in text.split("\n"):
        if not fence and _HEAD.fullmatch(line):
            inside = True
            out.append("")
            continue
        quote = _QUOTE.match(line) if inside else None
        inside = quote is not None
        if quote is None and (f := _FENCE.match(line)):
            if not fence:
                fence = f[1]
            elif f[1].startswith(fence) and not line.strip().strip(fence[0]):
                fence = ""
        out.append(line[quote.end():] if quote else line)
    return "\n".join(out)


__all__ = ["without"]
