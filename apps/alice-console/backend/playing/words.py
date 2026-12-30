"""What they say to whatever is playing: "go on", "pause", "go back a minute".

It has to work at once, and going on is only ever their decision, so rules decide and no model.
Only a sentence that is nothing else counts. Anything longer or in other words is a message like
any other, and Alice does it (``conversation_audio``).

``go on`` may also mean her. So without "the book" or the like it counts only if it is ``near``:
something was playing a short while ago, and she isn't in the middle of saying something.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_LEAD = (r"(?:(?:ok|okay|alright|all right|right|so|now|well|and|then|yes|yeah|yep|sure|please|thanks|thank you|hey|"
         r"alice|great|cool|good|fine|got it|you can|you may|can you|could you|would you|let s|just|uh|um|i m back) )*")
_THING = r"(?:audio ?book|book|story|music|song|album|record(?:ing)?|playback|chapter)"
_TAIL = (rf"(?: (?:it|on|with|to|of|the|my|our|that|this|{_THING}|reading|playing|listening|again|now|please|from there|then|"
         r"where (?:it|we|you|i) (?:stopped|left off|were|was)|from where (?:it|we|you|i) (?:stopped|left off|were|was)|alice|thanks|thank you|a bit))*")
_GO = r"(?:go on|go ahead|carry on|continue|resume|unpause|keep going|keep (?:reading|playing)|read on|play on|play|(?:start|put) (?=.*\b(?:again|back on)\b))"
_NAMED = re.compile(rf"\b(?:{_THING}|reading|playing|resume|unpause)\b")
_RESUME = re.compile(rf"{_LEAD}(?:{_GO}|back to the {_THING}|{_THING} (?:on|back on)){_TAIL}(?: back on)?{_TAIL}")
_PAUSE = re.compile(rf"{_LEAD}(?:pause|stop|turn off|switch off)(?: (?:it|the|my|that|this|{_THING}|reading|playing|now|please|there|here|alice|for now|for a (?:second|moment|minute)|thanks|thank you))*")
_AGAIN = re.compile(rf"{_LEAD}(?:(?:play|say|do|hear) )?(?:(?:it|that|that one|them|those|both|the last one|this one) )?"
                    r"(?:again|once more|one more time|repeat(?: (?:it|that|them))?)(?: (?:please|alice|thanks))*")
_YES = re.compile(r"(?:(?:yes|yeah|yep|sure|please|ok|okay|do|go ahead|go on|alright|alice|uh huh|mm hm) ?)+")
_SHE_ASKED = re.compile(r"\b(?:go on|going on|continue|resume|carry on|keep (?:going|reading|playing)|back to (?:the|your) (?:book|story|music))\b[^.!?]*\?\s*$", re.I)
_SMALL = {w: n for n, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split())}
_TENS = {w: n for n, w in enumerate("twenty thirty forty fifty sixty".split(), 2)}
_N = rf"(?:\d{{1,3}}|(?:{'|'.join(_TENS)})(?: (?:{'|'.join(_SMALL)}))?|{'|'.join(sorted(_SMALL, key=len, reverse=True))}|half an|half a|an|a couple of|a couple|a few|a|another)"
_FAR = rf"(?P<n>{_N})(?: more)? (?P<unit>second|sec|minute|min|hour)s?(?P<half> and a half)?|a (?:little )?(?:bit|little)(?: more| further)?"
_BACK = r"(?:go back|skip back(?:wards?)?|jump back|back up|back|rewind(?: it)?|go backwards?)"
_ON = r"(?:skip(?: ahead| forwards?)?|jump (?:ahead|forwards?)|go forwards?|fast forward|forwards?|ahead)"
_SEEK = re.compile(rf"{_LEAD}(?:(?P<back>{_BACK})|(?P<on>{_ON}))(?: by)?(?: (?P<far>{_FAR}))?(?: (?:in|of) the {_THING})?(?: (?:please|alice|thanks|thank you|again))*")
_CHAPTER = re.compile(rf"{_LEAD}(?:(?:go|skip|jump|play|start|begin|read|back|ahead|forward|on) )*(?:to )?(?:the |this )?"
                      r"(?P<which>next|previous|last|same)? ?(?:chapter|track|song)(?P<over> (?:over|again|from the (?:start|beginning)|over again))?"
                      r"(?: (?:please|alice|again|thanks|thank you))*")


@dataclass(frozen=True)
class Wish:
    do: str                                    # resume | pause | seek | again
    by_s: float = 0.0
    chapter: int | None = None                 # +1, -1, 0: this one from its beginning


def again(text: str) -> Wish | None:
    """Short sounds are gone through one by one, and what they say to them is for Alice. Only this isn't."""
    return Wish("again") if _AGAIN.fullmatch(_plain(text)) else None


def _plain(text: str) -> str:
    return " ".join(re.findall(r"\w+", re.sub(r"['’-]", " ", text.lower())))


def _number(text: str) -> float:
    if text.isdigit():
        return float(text)
    if text.startswith("half"):
        return 0.5
    if text in ("a couple of", "a couple"):
        return 2
    if text == "a few":
        return 3
    if text in ("a", "an", "another"):
        return 1
    return float(sum(10 * _TENS[w] if w in _TENS else _SMALL[w] for w in text.split()))


def understand(text: str, *, near: bool, she_said: str = "") -> Wish | None:
    """``she_said``: her last words. If she asked whether to go on, "yes" will do."""
    t = _plain(text)
    if not t or len(t) > 120:
        return None
    if near and _SHE_ASKED.search(she_said) and _YES.fullmatch(t):
        return Wish("resume")
    if not near and not _NAMED.search(t):
        return None
    if _RESUME.fullmatch(t):
        return Wish("resume")
    if _PAUSE.fullmatch(t):
        return Wish("pause")
    if m := _SEEK.fullmatch(t):
        if m["far"] is None and m["on"]:       # "skip": what, and how far?
            return None
        far = 30.0
        if m["n"]:
            far = (_number(m["n"]) + (0.5 if m["half"] else 0)) * {"s": 1, "m": 60, "h": 3600}[m["unit"][0]]
        return Wish("seek", by_s=-far if m["back"] else far)
    if (m := _CHAPTER.fullmatch(t)) and (m["which"] or m["over"]):
        return Wish("seek", chapter=0 if m["over"] or m["which"] == "same" else 1 if m["which"] == "next" else -1)
    return None
