"""Private mode: he is alone and has earbuds in, so for this one call she may say private things.

Every call begins careful, as if a stranger were listening. Only a text from his own Signal
chat makes one private. Alice's daemon knows whose text it is (alice_speaking/call_private.py)
and says so on ``bridge.sock``; what is said on the phone never does. Whether a call is
private is known here and nowhere else (``Call.private``), and only in memory. So whatever
gets lost, by a restart say, the call is careful.

* A text counts for the call that is going on, or for the next one, for half an hour.
* It is used up by that call, and too old for anything once a call has ended or private mode
  was ended after it.
* It ends when the call does, or as soon as a voice is heard that is surely not his, or
  several, or when nobody can tell any more (:meth:`.voices.Voices.alarm`).

What was private is never written down here: in the chat, and in what the status page gets,
:data:`SAID` stands for it. Alice gets the words over ``bridge.sock``.
"""
from __future__ import annotations

import re
import time
from typing import Any

ARMED_S = 1800.0             # so long a text counts before a call
AHEAD_S = 60.0               # the phone's clock may be ahead of ours by this much
#: Instead of what she said in private.
SAID = "(said in private)"
#: Said when it ends in the middle of a call. It tells nobody that there was anything.
NEUTRAL = "Sorry, lost my thread for a second."
#: Whoever says it on the phone hears this.
TEXT_IT = 'Text me that on Signal: "earbuds in". Saying it here doesn\'t count.'

_BUDS = r"(?:ear ?(?:buds?|phones?|pieces?)|head ?(?:phones|set)|air ?pods)"
_SPOKEN = re.compile(
    r"(?:(?:hey|ok|okay|so|well|alice|now|i|ive|have|had|got|put|just|my|the|both) )*"
    rf"{_BUDS}(?: (?:is|are|now|both|back))* (?P<where>in|out|off)(?: (?:now|again|alice|my ears?|of my ears?))*")


def spoken(text: str) -> str:
    """Do they say that their earbuds are "in", or "out"? Else ""."""
    words = " ".join(re.findall(r"\w+", re.sub(r"['’]", "", text.lower())))
    m = _SPOKEN.fullmatch(words)
    return "" if m is None else "in" if m["where"] == "in" else "out"


def surely_not(verdict: Any, person: str) -> bool:
    """Is that a voice that is surely not ``person``'s, or several? "Probably" somebody and
    "too short to tell" are neither."""
    v = str(verdict or "short")
    return v not in ("short", person) and not v.startswith("probably:")


class Texts:
    """Whose text counts for the next call. Times are those of the clock, in seconds."""

    def __init__(self) -> None:
        self._began = time.time()
        self._texted: dict[str, float] = {}
        self._over: dict[str, float] = {}      # texts from before this are used up

    def too_late(self, person: str, at: Any) -> bool:
        """``at``: when it was texted, by the phone's clock."""
        now = time.time()
        return (isinstance(at, bool) or not isinstance(at, (int, float))
                or not max(now - ARMED_S, self._over.get(person, self._began)) < at < now + AHEAD_S)

    def keep(self, person: str, at: float) -> None:
        self._texted[person] = at

    def use(self, person: str) -> bool:
        """A call with them begins. Is it private?"""
        at = self._texted.pop(person, None)
        return at is not None and not self.too_late(person, at)

    def end(self, person: str) -> None:
        """Private mode or a call has ended: it takes a new text."""
        self._texted.pop(person, None)
        self._over[person] = time.time()
