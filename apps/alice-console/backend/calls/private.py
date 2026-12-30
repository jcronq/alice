"""Private mode: only he hears her, so on this call she may say private things.

For whoever the settings name (``speaking.calls.private``) a call from or to their own number is
private from the first word. He says when it isn't: "not private", "somebody's here", "earbuds
out", or by greeting somebody else, with any name or none (:func:`said`). Then she is careful, as
if a stranger were listening, until he says or texts that they are alone again, or says goodbye to
whom he has greeted. The next call is private again. Another voice, a child or a television changes
nothing: voices are recognised too badly to decide it.

When in doubt whether he meant that somebody is there, it ends; when in doubt whether they
are gone, it stays careful. Whether a call is private is known here and nowhere else
(``Call.private``). What he texts comes over ``bridge.sock`` from Alice's daemon, which knows whose
text it is (alice_speaking/call_private.py). "Not private", texted before a call, counts for the
next one, for half an hour.

What was private, of either of them, is written down in one place only, for the person whose call it
was (:mod:`.kept`). In the chat, and in what the status page gets, :data:`SAID` stands for it. Alice
gets the words over ``bridge.sock``.
"""
from __future__ import annotations

import re
import time
from typing import Any

ARMED_S = 1800.0             # so long a text counts before a call
AHEAD_S = 60.0               # the phone's clock may be ahead of ours by this much
#: Instead of what was said in private.
SAID = "(said in private)"
#: Said when it ends in the middle of a call. It tells nobody that there was anything.
NEUTRAL = "Sorry, lost my thread for a second."
#: A voice that isn't his says that they are alone.
TEXT_IT = 'I can\'t tell that it\'s you. Text me "private" on Signal.'

# ── what he says about who is there ──

_BUDS = r"(?:ear ?(?:buds?|phones?|pieces?)|head ?(?:phones|set)|air ?pods)"
_OTHERS = r"(?:some(?:body|one)(?: else)?|people|company|visitors?|guests?|a (?:guest|visitor|friend|stranger)|others)"
_FILL = r"(?:hey|ok|okay|so|well|oh|alright|all right|yes|yeah|no|now|alice|hold on|hang on|wait|sorry|by the way|careful|just so you know)"
#: Anywhere in what he says.
_OFF = re.compile(
    rf"\b(?:not|isn ?t|aren ?t|no longer|stop being|never) (?:\w+ )?private\b|\bprivate(?: mode)? (?:is )?(?:off|over)\b"
    rf"|\b(?:turn|switch) off private\b"
    rf"|\b{_OTHERS} (?:is|s|are|re|has|just|came|walked|can|might|may|could)(?: \w+){{0,3}} (?:here|there|in|with (?:me|us)|listening|listen|hear(?:ing)?|over|around|coming|room)\b"
    rf"|\b(?:we have|i have|i ve got|we ve got|there (?:is|s|are)) {_OTHERS}\b|\b(?:i m|we re|i am|we are) not alone\b|\bnot just us\b"
    rf"|\b(?:you re|you are|i put you|i ll put you|putting you) on (?:the )?(?:speaker|loudspeaker)\w*\b"
    rf"|\b{_BUDS}(?: (?:is|are|now|both|back|just|fell|came|coming))* (?:out|off)\b|\b(?:took|taking|take|pulled) (?:\w+ ){{0,2}}{_BUDS} (?:out|off)\b"
    r"|\b(?!(?:nobody|one|it|that|this|which|what|where|who|there|here|you|i|alice) )\w+ (?:is|s|are|re|has|just)(?: (?:just|now|also|back|right|still|all))*"
    r" (?:here|home|in the (?:room|car|house|kitchen)|with (?:me|us)|listening|walked in|came (?:in|home|back)|come in|next to me)\b(?! (?:to|too late))"
    r"|\b(?:in|at|on) (?:(?:the|a|my) )?\w+ with (?!(?:you|it|that|this|the|a|my|alice) )\w+|\b(?:in the car|here|sitting|out) with (?!you\b|it\b|that\b|this\b)\w+"
    r"|\b(?:don t|not|never) (?:\w+ ){0,3}(?:out loud|aloud)\b"
    rf"|\bnobody else should hear\b|\bnot (?:so loud|in front of)\b|\b(?:watch|mind) (?:what you say|your words)\b")
#: All that he says, or it doesn't count.
_ON = re.compile(
    rf"(?:{_FILL} )*(?:(?:it s |its |it is |we re |were |i m |im |now )*(?:just|only) (?:us|me|the two of us|you and me)(?: here)?"
    rf"|(?:he|she|they|everybody|everyone|\w+) (?:s|is|are|re|has|have) (?:all )?(?:gone|left)|(?:he|she|they|everybody|everyone) left"
    rf"|(?:he|she|they)(?:re|s) (?:all )?gone"
    rf"|(?:it s |its |it is |we re |you re |this is )?private(?: mode)?(?: on)?|(?:it s |we re |go |back to )private"
    rf"|(?:i m|im|we re|i am|we are) alone|(?:nobody|no one)(?: else)?(?: s| is)? (?:here|there|around|listening)|the coast is clear|(?:you )?(?:can|may) (?:talk|speak) (?:freely|openly)"
    rf"|(?:(?:i|ive|i ve|have|had|got|put|just|my|the|both) )*{_BUDS}(?: (?:is|are|now|both|back))* in(?: my ears?)?)"
    rf"(?: (?:again|now|alice|here|okay|ok))*")
_HELLO = r"(?P<hello>hello|hi|hiya|hey|howdy|good (?:morning|afternoon|evening)|welcome (?:home|back)|there you are|come (?:on )?in)"
_BYE = r"(?:bye(?: ?bye)?|good ?bye|good night|night night|see you(?: later| soon| tomorrow)?|see ya|take care|have fun|sleep (?:well|tight))"
#: What may stand before it.
_LEAD = r"(?:(?:oh|ah|okay|ok|well|so|and|yeah|yes|wait|sorry|hold on|hang on|one (?:sec|second|moment|minute)|just a (?:sec|second|moment|minute)|excuse me|look|hey) )*"
_GREETS = re.compile(rf"{_LEAD}{_HELLO}(?: (?P<rest>.*))?", re.I)
_LEAVES = re.compile(rf"{_LEAD}(?:love you )?{_BYE}(?: (?P<rest>.*))?", re.I)
_HER = frozenset("alice ellis elis allis alis alys ellice siri google alexa".split())
#: Said to somebody, though it is no name.
_DEAR = frozenset(("mama mom mommy mum dad daddy papa grandma grandpa nana honey sweetie sweetheart sweetpea darling dear love babe baby buddy "
                   "bud kiddo pumpkin sunshine princess guys girls boys kids folks everyone everybody all y'all man dude friend neighbor little "
                   "beautiful handsome my").split())
#: No name either: she is told something, or asked.
_WORDS = frozenset((
    "i i'm i've i'll i'd we we're we've you you're he she it it's its they that that's this there these those the a an and or but so then if when "
    "where what what's who who's why how how's which can could would will do does did is are am was were have has had should may might let let's "
    "please to from for in on at of with about again now just no not yes yeah ok okay well um uh oh look listen wait stop tell say said give get "
    "go add turn play remind call send open close put make set find check show read start quick quickly one two real really thanks thank by my "
    "your our his her their some any every maybe actually also anyway nice good great sorry back up down out over here today tonight tomorrow "
    "remember hello hi hey world").split())


def _plain(text: str) -> str:
    return " ".join(re.findall(r"\w+", re.sub(r"['’]", " ", text.lower())))


def _somebody(rest: str, *, sure: bool) -> bool:
    """Does this begin with somebody who isn't her? ``sure``: only a name with a capital will do,
    or a word such as "honey"."""
    words = re.findall(r"[\w'’-]+", rest)
    while words and words[0].lower() in ("and", "to", "my", "there", "again", "little"):
        words = words[1:]
    if not words:
        return False
    first = words[0].lower().replace("’", "'")
    if first in _HER:                          # "Hi Alice and Sam"
        return len(words) > 2 and words[1].lower() == "and" and _somebody(" ".join(words[2:]), sure=sure)
    if first in _DEAR - {"my", "little", "all"}:
        return True
    if first in _WORDS:
        return False
    return words[0][0].isupper() or (not sure and len(words) == 1)


def _clauses(text: str) -> "list[tuple[str, str]]":
    """The pieces between marks, each with the mark after it. "Hi, Sam" is one."""
    text = re.sub(rf"\b({_HELLO.replace('?P<hello>', '?:')}|{_BYE}), (?=\S)", r"\1 ", text, flags=re.I)
    parts = re.split(r"([.,!?;:…\n—–]+)", text)
    return [(c.strip(), (parts[i + 1:i + 2] or [""])[0]) for i, c in enumerate(parts) if i % 2 == 0 and c.strip()]


def said(text: str, *, first: bool = False) -> str:
    """What this says about who is there: ``"off"`` (somebody is, or it isn't private),
    ``"on"`` (nobody is any more), ``"greets"`` somebody else, or says ``"bye"`` to them. Else "".
    ``first``: the first words of a call, in which a bare "hello" is for her."""
    plain = _plain(text)
    if _ON.fullmatch(plain) and "?" not in text:
        return "on"
    if _OFF.search(plain):
        return "off"
    pieces = _clauses(text)
    for c, mark in pieces:
        m = _GREETS.fullmatch(c)
        if m is None:
            continue
        rest, hello = m["rest"] or "", m["hello"].lower()
        if hello.startswith(("there", "come")) and not rest:
            continue
        if _somebody(rest, sure=hello == "hey" and len(rest.split()) > 1):
            return "greets"
        bare = not re.sub(r"\bthere\b", "", rest, flags=re.I).strip()
        if bare and not first and hello != "hey" and "?" not in mark and len(pieces) == 1:
            return "greets"
    for c, _mark in pieces:
        m = _LEAVES.fullmatch(c)
        if m is not None and _somebody(m["rest"] or "", sure=False):
            return "bye"
    return ""


def surely_not(verdict: Any, person: str) -> bool:
    """Is that a voice that is surely not ``person``'s, or several? "Probably" somebody and
    "too short to tell" are neither."""
    v = str(verdict or "short")
    return v not in ("short", person) and not v.startswith("probably:")


def somebody_else(verdict: Any, *people: str) -> bool:
    """Is it the voice of another one she knows? Not being recognised proves nothing."""
    v = str(verdict or "short")
    return v not in ("short", "unknown", *people) and not v.startswith("probably:")


class Texts:
    """What was texted before a call. Times are those of the clock, in seconds."""

    def __init__(self) -> None:
        self._careful: dict[str, float] = {}

    @staticmethod
    def too_late(at: Any) -> bool:
        """``at``: when it was texted, by the phone's clock."""
        now = time.time()
        return (isinstance(at, bool) or not isinstance(at, (int, float))
                or not now - ARMED_S < at < now + AHEAD_S)

    def careful(self, person: str) -> None:
        """The next call isn't private."""
        self._careful[person] = time.time()

    def private(self, person: str) -> None:
        """…or it is after all."""
        self._careful.pop(person, None)

    def use(self, person: str) -> bool:
        """A call with them begins. Is it private?"""
        at = self._careful.pop(person, None)
        return at is None or time.time() - at > ARMED_S
