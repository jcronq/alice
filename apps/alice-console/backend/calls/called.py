"""Was it her name, and was she meant? For whoever listens only for that.

The same rules as for an Echo's wake word (PR 1177, ``echo/word.py``), which can use this file.
"""
from __future__ import annotations

import re

#: What the recogniser writes for it, besides the name itself (:mod:`.names`).
_NAME = r"(?:alice|ellis|elis|allis|alis|alys|ellice)"
_LEAD = r"(?:(?:hey|hi|hello|ok|okay|so|um|uh|oh|well|thanks|thank you|good (?:morning|evening|night)),?\s+)*"
#: After a name without a comma, these tell something about somebody. "Is", "can" and "will"
#: may as well begin a question that is put to her.
_ABOUT = r"(?:'s|said|says|told|tells|was|were|has|had|thinks|thought|knows|knew|wants|wanted|wrote|sent|did|didn't|and|or)"
_ASKS = re.compile(r"\bare you (?:still |even )?(?:listening|recording|on|there|hearing (?:us|this))\b", re.I)


def _after(text: str) -> str | None:
    m = re.match(rf"\W*{_LEAD}{_NAME}\b(?P<rest>.*)", text.strip().replace("’", "'"), re.I | re.S)
    return m["rest"] if m is not None else None


def meant(text: str) -> bool:
    """Does the sentence begin with her name, said to her and not about her?"""
    rest = _after(text)
    return rest is not None and re.match(rf"\s*{_ABOUT}\b", rest, re.I) is None


def only_called(text: str) -> bool:
    """Is it nothing but the name? Then what they want is still to come."""
    rest = _after(text)
    return rest is not None and not re.search(r"\w", rest)


def asks_whether_she_listens(text: str) -> bool:
    return meant(text) and _ASKS.search(text) is not None
