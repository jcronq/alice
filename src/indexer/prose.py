"""Tell a note's prose from its scaffolding.

Used to pick excerpts (``alice_speaking.retrieval.excerpt``) and to cut
notes into passages for the meaning index (:mod:`.vectors`). Stdlib only.
"""

from __future__ import annotations

import re

WORD_RE = re.compile(r"[a-z0-9]+")
_WIKILINK_RE = re.compile(r"\[\[[^\]]*\]\]")
#: ``key: value`` metadata that leaked into the note body.
_METADATA_RE = re.compile(
    r"^(slug|title|tags|aliases|domain|status|note_type|created|updated|sources?"
    r"|references|related|derived_from|trigger_keywords|access_count|confidence"
    r"|last_accessed|last_queried|speaking_accessed_at)\s*:",
    re.IGNORECASE,
)


def is_noise(line: str) -> bool:
    """True for lines that say nothing on their own: blanks, rules,
    leaked metadata, and lists that are only (or start with) wikilinks."""
    text = line.strip()
    if len(text) < 3 or not WORD_RE.search(text.lower()):
        return True
    if _METADATA_RE.match(text):
        return True
    bare = text.lstrip("-*•> ").lstrip("\"'")
    if bare.startswith("[["):
        # "- [[note]]" and "- [[note]] — its title" are link lists; prose
        # that merely opens with a link has a lot more after it.
        return len(_WIKILINK_RE.sub("", bare)) < 80
    return False
