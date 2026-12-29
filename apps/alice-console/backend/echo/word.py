"""Was it her name, and was she meant?

The wake word is heard by a small model on the Echo, which takes "at least" for "Alice" now
and then, and can't know whether somebody talks to her or about her. The recogniser here is
much better, so it looks again: if the Echo is set to send the wake word along ("Wake word in
the request" on its settings page), the first sentence has to begin with it. If it doesn't,
nothing was meant for her: the ring goes out and what was heard is forgotten.
"""
from __future__ import annotations

import re

#: What the recogniser writes for it (calls/names.py), besides the word itself.
ALSO = {"alice": ("ellis", "elis", "allis", "alis", "alys", "ellice", "alice's")}
_LEAD = r"(?:(?:hey|hi|hello|ok|okay|so|um|uh|oh|well|thanks|thank you|good (?:morning|evening|night)),?\s+)*"
#: After a name without a comma, these tell something about somebody. "Is", "can" and "will"
#: may as well begin a question that is put to her.
_ABOUT = r"(?:'s|said|says|told|tells|was|were|has|had|thinks|thought|knows|knew|wants|wanted|wrote|sent|did|didn't|and|or)"


def _after(text: str, word: str) -> str | None:
    """What comes after the word, if the sentence begins with it."""
    words = "|".join(map(re.escape, (word, *ALSO.get(word.split()[-1], ()))))
    m = re.match(rf"\W*{_LEAD}(?:{words})\b(?P<rest>.*)", text.strip().replace("’", "'"), re.I | re.S)
    return m["rest"] if m is not None else None


def meant(text: str, word: str) -> bool:
    """Does the sentence begin with ``word``, said to her and not about her?"""
    rest = _after(text, word)
    return rest is not None and re.match(rf"\s*{_ABOUT}\b", rest, re.I) is None


def only_called(text: str, word: str) -> bool:
    """Is it nothing but the word? Then what they want is still to come."""
    rest = _after(text, word)
    return rest is not None and not re.search(r"\w", rest)
