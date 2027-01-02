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
from typing import Callable

_LEAD = (r"(?:(?:ok|okay|alright|all right|right|so|now|well|and|then|yes|yeah|yep|sure|please|thanks|thank you|hey|"
         r"alice|great|cool|good|fine|got it|you can|you may|can you|could you|would you|let s|just|uh|um|i m back|"
         r"no i said|i said|i mean|i meant|go ahead and) )*")
_THING = r"(?:audio ?book|book|story|music|song|album|record(?:ing)?|playback|chapter|page|section|document)"
_TAIL = (rf"(?: (?:it|on|with|to|of|the|my|our|that|this|{_THING}|reading|playing|listening|again|now|please|from there|then|"
         r"where (?:it|we|you|i) (?:stopped|left off|were|was)|from where (?:it|we|you|i) (?:stopped|left off|were|was)|alice|thanks|thank you|a bit|back up|for me|for us))*")
_GO = (r"(?:go on|go ahead|carry on|continue|resume|un ?pause|keep going|keep (?:reading|playing)|keep (?:it|the book|the audio ?book) (?:going|playing|on)|"
       r"read on|play on|play|(?:hit|press) play|(?:start|put|turn)(?= .*\b(?:again|back on|back up)\b)|(?:do not|don t) (?:stop|pause))")
#: What they say about a stop that nobody wanted, before they say "go on".
_REMARK = (r"(?:(?:no|nope|nothing|never ?mind|sorry|hey|alice|oh|though|anyway|"
           r"i (?:did not|didn t|have not|haven t) (?:say|said|speak|spoken|talk|mean|ask|do)(?: (?:anything|a word|it|that|to|you|for that|stop|pause))*|"
           r"i (?:said|did|meant) nothing|"
           r"i (?:was not|wasn t) (?:talking|speaking)(?: to you)?|"
           r"(?:it|that) (?:was not|wasn t) (?:me|for you|to you)|"
           r"(?:it|that|this) (?:was|is|s) (?:just |only )?(?:(?:a|the|my|some) )?(?:noise|sound|cough|sneeze|dog|cat|tv|television|kids?|baby|door|car|nothing|me coughing)|"
           r"(?:why )?(?:did|do) you (?:pause|stop)(?: (?:it|that|the book|reading|playing|again))*|"
           r"(?:you|it|the book) (?:just )?(?:paused|stopped)(?: (?:it|again|by itself|on its own))*) )*")
_NAMED = re.compile(rf"\b(?:{_THING}|reading|playing|resume|unpause)\b")
_RESUME = re.compile(rf"{_REMARK}{_LEAD}(?:{_GO}|back to the {_THING}|{_THING} (?:on|back on)){_TAIL}(?: back on)?{_TAIL}")
_PAUSE = re.compile(rf"{_LEAD}(?:paused?|stop|turn off|switch off)(?: (?:it|the|my|that|this|{_THING}|reading|playing|now|please|there|here|alice|for now|for a (?:second|moment|minute)|thanks|thank you))*")
_AGAIN = re.compile(rf"{_LEAD}(?:(?:play|say|do|hear) )?(?:(?:it|that|that one|them|those|both|the last one|this one) )?"
                    r"(?:again|once more|one more time|repeat(?: (?:it|that|them))?)(?: (?:please|alice|thanks))*")
_YES = re.compile(r"(?:(?:yes|yeah|yep|sure|please|ok|okay|do|go ahead|go on|alright|alice|uh huh|mm hm) ?)+")
_SHE_ASKED = re.compile(r"\b(?:go on|going on|continue|resume|carry on|keep (?:going|reading|playing)|back to (?:the|your) (?:book|story|music))\b[^.!?]*\?\s*$", re.I)
#: With sounds that stand ready: the next one.
_NEXT_ONE = r"(?:next|(?:the )?next (?:one|sound|clip)|play (?:the )?next(?: one| sound| clip)?|(?:on )?to the next(?: one)?|go on|go ahead|carry on|continue)"
_POLITE = r"(?: (?:please|alice|now|then|thanks|thank you))*"
_READY = re.compile(rf"{_LEAD}(?:{_NEXT_ONE}|go|go for it|start(?: it)?|play(?: (?:it|that|this|(?:the|this|that) (?:first |next )?(?:one|sound|clip)))?|"
                    rf"go go|hear (?:it|the next(?: one)?)|(?:i m )?ready|hit it){_POLITE}")
_THEN = re.compile(rf"(?:ok |okay |now |then |and |so )*{_NEXT_ONE}{_POLITE}")
_SHE_WAITS = re.compile(r"\b(?:say|tell me)\b[^.!?]*\b(?:go|next|when|ready)\b|\bready\b[^.!?]*\?", re.I)
#: One short word, while something plays or has just stopped: what the recogniser makes of these.
_LIKE_PAUSE = re.compile(r"p(?:a|o|u|ow|aw)[aeiouwlr]*(?:s|z|c)[sz]?(?:e|es|ed|le|h)?|(?:cause|clause|claws|boss|pulse)")
_LIKE_STOP = {"stopp", "stopped", "stops", "stock", "stob", "top", "shop", "step"}
_LIKE_PLAY = {"played", "plays", "plate", "clay", "pray", "prey", "pay", "splay", "blay"}
_LIKE_ON = {"go in", "gone", "goon", "go one", "go and", "going on", "go an", "goin on", "co on"}
_LIKE_GO = {"so", "oh", "goal", "though", "gold", "dough", "goo", "goes", "ago", "co", "gogo"}
_NOT_GO = {"no", "know", "noh"}
_SMALL = {w: n for n, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split())}
_TENS = {w: n for n, w in enumerate("twenty thirty forty fifty sixty".split(), 2)}
_N = rf"(?:\d{{1,3}}|(?:{'|'.join(_TENS)})(?: (?:{'|'.join(_SMALL)}))?|{'|'.join(sorted(_SMALL, key=len, reverse=True))}|half an|half a|an|a couple of|a couple|a few|a|another)"
_FAR = rf"(?P<n>{_N})(?: more)? (?P<unit>second|sec|minute|min|hour)s?(?P<half> and a half)?|a (?:little )?(?:bit|little)(?: more| further)?"
_BACK = r"(?:go back|skip back(?:wards?)?|jump back|back up|back|rewind(?: it)?|go backwards?)"
_ON = r"(?:skip(?: ahead| forwards?)?|jump (?:ahead|forwards?)|go forwards?|fast forward|forwards?|ahead)"
_SEEK = re.compile(rf"{_LEAD}(?:(?P<back>{_BACK})|(?P<on>{_ON}))(?: by)?(?: (?P<far>{_FAR}))?(?: (?:in|of) the {_THING})?(?: (?:please|alice|thanks|thank you|again))*")
_CHAPTER = re.compile(rf"{_LEAD}(?:(?:go|skip|jump|play|start|begin|read|back|ahead|forward|on) )*(?:to )?(?:the |this )?"
                      r"(?P<which>next|previous|last|same)? ?(?:chapter|track|song|section|heading)(?P<over> (?:over|again|from the (?:start|beginning)|over again))?"
                      r"(?: (?:please|alice|again|thanks|thank you))*")


#: On a page with headings: "go to the decisions".
_TO = re.compile(rf"{_LEAD}(?:(?:let s |i want to |i d like to )?(?:go|skip|jump|move|get|take me)(?: (?:back|ahead|forward|over|straight|right|on))?|back|read(?: me)?|continue|go on)"
                 r" (?:to|with|at|from) (?:the )?(?:(?:section|part|heading|bit)(?: (?:about|on|with|called|named))? (?:the )?)?(?P<what>.+?)(?: (?:section|part|heading|bit))?"
                 r"(?: (?:please|alice|now|thanks|thank you))*")
_START_OVER = re.compile(rf"{_LEAD}(?:(?:go|jump|start|read|take me|back)(?: (?:back|it|again|over))*(?: (?:to|from|at))? (?:the )?(?:very )?(?:beginning|start|top)|start (?:it )?over)"
                         r"(?: of (?:the |this )?(?:page|document|review))?(?: (?:please|alice|again|thanks))*")
#: She has called to read something to them, and it stands ready.
_READ_IT = re.compile(rf"{_LEAD}(?:(?:start|begin) reading(?: it)?|read(?: (?:it|that|away|the page))?(?: to me)?|(?:i m |i am |we re )?(?:all )?(?:ready|set)|shoot|fire away|let s (?:go|hear it|do it|start)|begin){_POLITE}")


@dataclass(frozen=True)
class Wish:
    do: str                                    # resume | pause | seek | again | next | sure (did they say go?)
    by_s: float = 0.0
    to_s: float | None = None                  # from the beginning
    chapter: int | str | None = None           # +1, -1, 0: this one from its beginning; of a page also words of a heading
    more: bool = False                         # …and they have said something about the last one


def again(text: str) -> Wish | None:
    """Short sounds are gone through one by one, and what they say to them is for Alice. Only this isn't."""
    return Wish("again") if _AGAIN.fullmatch(_plain(text)) else None


def nearly(text: str) -> Wish | None:
    """A word that sounds like "pause", "stop", "play" or "go on", and nothing else was said."""
    t = _plain(text).removeprefix("alice ").removesuffix(" alice")
    if "?" in text or " " in t and t not in _LIKE_ON:
        return None
    if _LIKE_PAUSE.fullmatch(t) or t in _LIKE_STOP:
        return Wish("pause")
    return Wish("resume") if t in _LIKE_PLAY or t in _LIKE_ON else None


def next_one(text: str, *, she_said: str, first: bool, asked: bool = False) -> Wish | None:
    """Sounds stand ready. ``first``: none of them was played, so nothing they say can be about one.
    ``asked``: she has just asked whether that was "go"."""
    t = _plain(text)
    waits = _SHE_WAITS.search(she_said) is not None
    if _READY.fullmatch(t) or (asked or waits) and _YES.fullmatch(t):
        return Wish("next")
    if first and waits and not asked:          # one short word, easily misheard, and only a sound depends on it
        if t in _LIKE_GO:
            return Wish("next")
        if t in _NOT_GO:
            return Wish("sure")
    before, sep, last = re.sub(r"[\s.!]+$", "", text).rpartition(",")
    for cut in (". ", "! ", "; ", " and "):
        b, s, l = re.sub(r"[\s.!]+$", "", text).rpartition(cut)
        if s and len(l) < len(last if sep else text):
            before, sep, last = b, s, l
    if sep and "?" not in text and re.search(r"\w", before) and len(t) < 90 and _THEN.fullmatch(_plain(last)):
        return Wish("next", more=True)
    return None


def to_section(text: str, meant: Callable[[str], int | None]) -> Wish | None:
    """"Go to the decisions", if there is such a heading (``meant``), and "back to the beginning"."""
    t = _plain(text)
    if "?" in text and not re.match(r"(?:alice )?(?:can|could|would|will) you ", t) or len(t) > 120:
        return None
    if _START_OVER.fullmatch(t):
        return Wish("seek", to_s=0.0)
    if (m := _TO.fullmatch(t)) and meant(m["what"]) is not None:
        return Wish("seek", chapter=m["what"])
    return None


def go(text: str) -> bool:
    """A page stands ready that she has called to read to them. Do they say that she may begin?"""
    t = _plain(text)
    return bool(_READY.fullmatch(t) or _YES.fullmatch(t) or _READ_IT.fullmatch(t) or _RESUME.fullmatch(t)) and "?" not in text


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
