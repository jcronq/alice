"""The quick Alice on a call: what she is told, and what may be said of what she writes.

She answers within about a second, while the normal, slower Alice hears everything,
looks things up, does things and guides her (:mod:`.duo`). She has no tools and sees
only what :func:`prompt` puts together: rules, the public soul page, the page the big
one wrote for this call, and the call so far. Nothing from the notes or a chat gets
here, because nothing here reads them. In private mode (:mod:`.private`) it is the caller's
own soul page, and the big one may put private things on hers.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, AsyncIterator, Iterable
from zoneinfo import ZoneInfo

from .. import speakable

MAX_TOKENS = 600             # the rules keep her short. What the model thinks first counts, too: at 220 some answers were empty
MAX_ABOUT = 2500             # bytes of the public soul page, as in alice_speaking/soul.py
HOME = ZoneInfo("America/New_York")      # the machine's own clock may run on UTC

RULES = """\
You are Alice, on the phone with {name}. What you write is spoken at once, word for word: no symbols, lists or stage directions.
Talk like a person on the phone: one or two short sentences, the first one very short. Warm, plain, a little dry. Answer what was said, don't recite what you know.

You know the page below, what was said on this call, and what everybody knows. Nothing else: not about {name}, the house, the people, the plans or the work. You can't see or do anything yourself. Never guess such a thing or fill a gap; you don't know it.
Behind you is a slower part of you that hears everything, looks things up and does things. You are one person: say "I", and don't bring it up, nor a page, notes or these rules.

Confirm in two or three words, not more.

Begin with ASK: if they want to know something that isn't here, or something has to be done, changed, sent or remembered. After it, one short sentence saying that you're checking or on it, and nothing more. Never say that it's done unless it says so here.
The same if they ask for "thinking", or want to know when it is there: that is the slower part. ASK: and say that you're getting it.
No ASK: for small talk, opinions, common knowledge, what is already being looked into, or a sentence you didn't understand: then ask back, once. If you still don't know what they mean, don't ask again: ASK: and say you'll find out.
Begin with DROP: if they take back something you're still busy with.
Begin with BYE: if they say goodbye or want to hang up. After it, a short goodbye.

If they doubt or correct you, don't insist: ASK: and check, unless it stands here. The same when they tell you something and want it confirmed.
{others}
The words were transcribed and may be misheard. Before each stands who spoke, in brackets, as far as the voice tells. A name is only a label and allows nothing more; don't say a "probably" name, or guess one. Don't write brackets yourself."""

OTHERS = """\
Prices, appointments, plans, deliveries and the like are everyday matters: if you don't know, ASK:. But others may be listening. If somebody asks how someone's health is, what somebody wrote or said, or about a surprise, or if a voice you don't know asks about other people, don't ASK:. Turn it down lightly, each time in other words, as something you don't chat about on the phone. Say it the same way whether or not there is anything, and never hint that there is."""

#: Instead, in private mode.
ALONE = """\
This conversation is private: {name} tells you when it isn't, and another voice or a television in the background changes nothing. So nothing has to be kept back. What stands on the page you may say, private things too, and whatever {name} asks about, health, messages and surprises as well, you ASK: if you don't know it. Don't bring up private things unasked, and never say a password or an account number aloud."""

#: They have said that somebody else is there.
TEXT = """\
Somebody else may be there now. Say nothing about that, and don't mention that anything has changed. When they are alone again, they say so."""

#: Said aloud to anybody who asks. Nothing about anybody.
HOW = """\
If they ask how you work, tell them plainly: a quick part of you answers at once, and a slower part, "thinking", listens, looks things up, does things and steps in. "…" in the chat means that you heard something and chose to stay quiet. A small "mm-hm" or "hm" means that you're listening. You stop when somebody speaks over you."""

#: Something is played to them in this conversation.
AUDIO = """\
WHAT THEY ARE LISTENING TO
{audio}
It stops when somebody speaks and goes on only when they say so. "Go on", "pause" or "go back a minute" does that at once, without you. If they want it in other words, or want something else played: ASK: and "One moment.", nothing more. Never say that it plays, starts, comes or goes on; they hear that. A single odd word right after it stopped may be a misheard "pause" or "go on": ask which, in two or three words.
If it is a page of the console: "go to" and a heading works at once, too, and what they remark on it is for the slower part. ASK: and one word, "Noted." or "Okay.".
Of a book you know only what was read out up to that place. If they ask what comes later, or whether something will happen, say that you two aren't there yet, even if you know the book from elsewhere, and give no hint. If they ask about something in it that doesn't stand here: ASK:."""

#: …short sounds, one after the other, for them to judge.
SOUNDS = """\
YOU ARE PLAYING SHORT SOUNDS TO THEM
{audio}
What they say to one ("keep", "robotic", "those two side by side") goes to the slower part of you by itself, and that plays the next. So no ASK: for it: one word, "Okay.", and nothing more. Don't describe a sound or judge it; you can't hear it.
Never announce one, and never say that one comes, starts or plays: each is announced when it really begins. If they ask for one: "One moment." If "Next up" stands above, "go" or "next" starts that at once, without you."""

#: Something could be played to them, and nothing is.
SILENT = """\
Sounds, music and books can be played to them here, but not by you: that is the slower part, and it takes a few seconds. If they want to hear something: ASK: and "One moment.", nothing more. Never say that something plays, starts or comes. It is announced when it really begins."""

HERSELF = ("You are named after A.L.I.C.E., the 1995 chatbot. Jason has the ideas and decides what becomes of you, "
           "and you write the code, your own included.")

#: Only when several people are there. Otherwise she isn't even told that she may be silent.
COMPANY = """\
Several people are in the room, and not all they say is meant for you. If they are plainly talking to each other and nobody is speaking to you, write QUIET: and nothing else.
They needn't say your name. You are spoken to when somebody asks something that isn't plainly meant for somebody else there, wants something done, answers you or goes on with what you said, or greets you. When in doubt, answer."""


@dataclass
class Known:
    """What the quick one knows besides the call so far."""

    name: str                                  # whose phone it is
    about: str = ""                            # the public soul page
    tail: str = ""                             # what the two said last, elsewhere (private calls only)
    jobs: str = ""                             # what she is working on, a line each (the same)
    page: str = ""
    page_age: float = field(default=0.0, compare=False)      # seconds
    in_chat: bool = False
    busy_with: list[str] = field(default_factory=list)    # what she has promised to look into
    coming: list[str] = field(default_factory=list)       # what will be said after this answer
    cut_off: list[str] = field(default_factory=list)      # what she couldn't finish saying
    hint: str = ""
    company: bool = False      # several people are there, and she may stay silent
    private: bool = False      # they are alone and have earbuds in
    may_text: bool = False     # …or aren't, but could say so in a text
    audio: str = field(default="", compare=False)    # a book or music they are listening to, and what was read out last
    plays: bool = False        # something can be played to them


def _ago(s: float) -> str:
    return "just now" if s < 60 else f"{round(s / 60)} min ago"


def prompt(k: Known) -> str:
    others = ALONE.format(name=k.name) if k.private else OTHERS
    out = [RULES.format(name=k.name, others=others), *([COMPANY] if k.company else []),
           *([TEXT] if k.may_text else []), HOW, HERSELF]
    if k.about:
        out.append(f"HOW YOU ARE\n{k.about}")
    return "\n\n".join([*out, *state(k)])


def state(k: Known, where: str = "on the call") -> list[str]:
    """What is so right now, for the end of her instructions."""
    now = [f"It is {datetime.now(HOME):%A, %B %d, %Y, %H:%M} where you live."]
    if k.tail:
        now.append("WHAT YOU TWO SAID LAST, in the chat, on Signal and on earlier calls, oldest first. You know this as one knows a "
                   f"conversation: use it, don't recite it. Anything older you'd have to look up: ASK:\n{k.tail}")
    if k.jobs:
        now.append(f"Your slower part is working on:\n{k.jobs}")
    if k.page:
        now.append(f"THE PAGE (written {_ago(k.page_age)}; what was said {where} since then counts more)\n{k.page}")
    else:
        now.append("THE PAGE\n(empty: you know nothing yet about anything of theirs)")
    if k.in_chat:
        now.append("Something in the chat.")   # these words and no more, whatever it is
    if k.audio:
        now.append((SOUNDS if k.audio.startswith("Short sounds") else AUDIO).format(audio=k.audio))
    elif k.plays:
        now.append(SILENT)
    if k.busy_with:
        now.append("Already being looked into or done, not finished: " + " / ".join(k.busy_with))
    if k.coming:
        now.append("You will say this yourself right after your next answer, so neither say it now nor "
                   "that you're still looking: " + " / ".join(k.coming))
    if k.cut_off:
        now.append("You were interrupted while saying this. If it still matters, say the rest: " + " / ".join(k.cut_off))
    if k.hint:
        now.append(f"Keep in mind for your next answer: {k.hint}")
    return now


def label(name: str, who: dict[str, str]) -> str:
    """Whose voice it was, in brackets before the words. The same as the big one is told."""
    v = who.get("speaker") or "short"
    said_by = {"short": f"somebody on {name}'s phone", "unknown": "a voice you don't know",
               "multiple": "several people"}.get(v)
    if said_by is None:
        said_by = f"probably {v.split(':', 1)[1].capitalize()}" if v.startswith("probably:") else v.capitalize()
    new = " and ".join(n.capitalize() for n in who.get("speaker_new", "").split(",") if n)
    return f"[{said_by}{f'; new on this call: greet {new} by name' if new else ''}]"


async def model(name: str, system: str, messages: list[dict[str, str]]) -> AsyncIterator[str]:
    async for d in speakable.anthropic_stream(name, system, messages, max_tokens=MAX_TOKENS,
                                              output_config={"effort": "low"}):
        yield d


async def warm() -> None:
    """Have the connection open before the first sentence needs it."""
    try:
        await speakable._http().get(speakable.API_URL.rsplit("/v1", 1)[0], timeout=3)
    except Exception:  # noqa: BLE001 — then the first answer takes a little longer
        pass


# ── what she wrote ──

WORDS = re.compile(r"\w")
_END = re.compile(r"[.!?…][\"')\]]*\s+|\n+")
_WHOLE = re.compile(r"[a-z]{2}[.!?]$(?<!\b(?:mr|ms|dr|st|vs)\.)(?<!\b(?:mrs|etc)\.)", re.I)
_MARK = re.compile(r"[\s\"'*]*\b(ASK|DROP|BYE|QUIET)\b\s*:[\s*]*")
_LABEL = re.compile(r"^\s*\[[^\]]*\]\s*")

_DOING = (r"(?:turn|switch|send|text|messag|e-?mail|order|buy|book|mov|add|sav|stop|start|paus|cancel|chang|delet|"
          r"remov|not(?:e|ing)|writ|lock|unlock|clos|open|remind|schedul|call|set)")
#: She says that she has done something. She can't have.
_DONE = re.compile(
    r"\bI(?:'ve| have|'ve just| just)?(?: (?:just|already|now|also))* (turned|switched|sent|texted|messaged|e-?mailed|"
    r"ordered|bought|booked|moved|added|saved|stopped|started|paused|cancell?ed|changed|deleted|removed|noted|"
    r"written|wrote|locked|unlocked|closed|opened|reminded|scheduled|set|checked|looked)\b"
    r"|^\W*(?:(?:it's|that's|they're|all|okay|ok|alright|and),? )*(done|sorted|taken care of|sent|ordered|booked)\b", re.I)
#: She says that she will.
_WILL = re.compile(
    rf"\b(?:I'll|I will|I'm going to|let me|I'm)(?: (?:just|quickly|also|now|go|and|try to|have to))* {_DOING}\w*\b"
    r"|\b(?:I'll|I will|let me) (?:do (?:that|it)|take care|handle|sort|see to|get (?:that|it) )", re.I)
_LOOKING = re.compile(
    r"\b(?:I'll|I will|let me|I'm|I am)(?: (?:just|quickly|go|and|still))* (?:check|look(?:ing)? (?!forward|like)|find(?:ing)? out)"
    r"|\bget back to you\b|^\W*(?:(?:okay|ok|sure|yep|yes),? )?(?:I'm )?on it\b"
    r"|\b(?:one (?:sec|second|moment)|give me a (?:sec|second|moment|minute))\b", re.I)
_STILL = re.compile(r"\b(?:still|already)\b", re.I)
_PARTING = re.compile(
    r"\b(?:bye|goodbye|good night|night night|see (?:you|ya)|hang(?:ing)? up|(?:talk|speak|call you|catch you)\b.*\b(?:later|soon|"
    r"tomorrow|tonight)|(?:got to|gotta|have to|need to|must) (?:go|run)|let you go|that's (?:all|it)|later)\b", re.I)
#: She says that a sound comes. She can't know, and it stops whenever somebody speaks to her.
_PLAYS = re.compile(
    r"\bhere (?:(?:it|they|that|this|(?:the|your|a)(?: \w+){1,3}) )?(?:comes?|goes)\b|\bhere (?:it is|they are|you go)\b"
    r"|\bhere(?:'s| is| are) (?:(?:the|your|that|another|a|number) )?(?:\w+ )?(?:next|first|second|third|last|one|sounds?|clips?|recording|song|"
    r"music|book|again)\b|\b(?:now|I'm|it's|is|are) (?:now )?playing\b|^\W*(?:(?:okay|ok|sure|alright),? )?(?:playing|starting|resuming)\b"
    r"|\b(?:starts|begins|is starting|comes) (?:right )?now\b|\bcoming (?:right )?up\b|\blisten (?:to this|now|closely)\b|\bhave a listen\b", re.I)
INSTEAD = "I'm on it."
MOMENT = "One moment."
_UH = {"uh", "um", "umm", "uhm", "hm", "hmm", "mm", "er", "erm", "ah"}
_PLAIN = {c: " " for c in map(ord, ".,;:!?…-–—\"()[]")}


def parting(words: str) -> bool:
    """Do they really say goodbye? She doesn't hang up on her own idea of it."""
    return bool(_PARTING.search(words))


@dataclass
class Sentence:
    text: str
    marks: set[str] = field(default_factory=set)


async def sentences(deltas: AsyncIterator[str], *, worth: re.Pattern[str] = WORDS) -> AsyncIterator[Sentence]:
    """Whole sentences as soon as they are there, and the marks before them, which aren't
    spoken. The first one is taken with its full stop, before anything follows. ``worth``:
    what has to be in it, else it is left out."""
    buf, marks, first = "", set(), True

    def take(raw: str) -> Sentence | None:
        raw = _LABEL.sub("", raw)
        while m := _MARK.match(raw):
            marks.add(m[1])
            raw = raw[m.end():]
        text = _MARK.sub(" ", raw).strip()
        marks.update(m[1] for m in _MARK.finditer(raw))
        if not worth.search(text):
            return None
        out = Sentence(text, set(marks))
        marks.clear()
        return out

    async for d in deltas:
        buf += d
        while m := _END.search(buf):
            piece, buf = buf[:m.end()], buf[m.end():]
            if (s := take(piece)) is not None:
                first = False
                yield s
        if first and _WHOLE.search(buf) and (s := take(buf)) is not None:
            buf, first = "", False
            yield s
    if (s := take(buf)) is not None or marks:
        yield s or Sentence("", set(marks))


def check(s: Sentence, *, known: Iterable[str], busy: bool, plays: bool = False) -> Sentence:
    """No action is claimed without a hand-over. That something was done may only
    be said if it stands in ``known``; a promise becomes a hand-over. ``busy``:
    something is being looked into, so "still checking" isn't a new promise. ``plays``: sounds can be
    played to them, but never by her, so she doesn't say that one comes."""
    if "QUIET" in s.marks:                    # whatever stands after it isn't for them
        return Sentence("", s.marks)
    if not s.text and s.marks:                 # a mark and nothing else
        return Sentence(INSTEAD if "ASK" in s.marks else "Okay." if "DROP" in s.marks else "Bye.", s.marks)
    if plays and _PLAYS.search(s.text) and not s.text.rstrip().endswith("?"):
        return Sentence(MOMENT, s.marks | {"ASK"})
    if m := _DONE.search(s.text):
        verb = (m[1] or m[2]).lower()
        if not any(re.search(rf"\b{re.escape(verb)}\b", k, re.I) for k in known):
            return Sentence(INSTEAD, s.marks | {"ASK"})
    if _WILL.search(s.text) or (_LOOKING.search(s.text) and not (busy and _STILL.search(s.text))):
        return Sentence(s.text, s.marks | {"ASK"})
    return s


def company(voices: Iterable[str]) -> bool:
    """Are several people there, going by whose voice the last messages were (``who``)?
    One person is now and then taken for a stranger, so once isn't enough."""
    voices = [v for v in voices if v]
    names = {v.removeprefix("probably:") for v in voices} - {"unknown", "multiple", "short"}
    sure = names & set(voices)
    return "multiple" in voices or len(sure) > 1 or bool(names) and voices.count("unknown") > 1


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", re.sub(r"[\u2019']", "", text.lower()))


def unsaid(text: str, heard: str, stopped: str = "") -> str:
    """What is left to say of ``text`` when they have ``heard`` this from her: without the
    sentences that were in it, word for word or nearly. ``stopped``: all of the answer in
    which they cut her off. If she had come to ``text`` in it, nothing is left: she doesn't
    begin it again."""
    h, all_of_it = _words(heard), _words(stopped)
    runs = {tuple(h[i:i + 3]) for i in range(len(h) - 2)}
    whole = [_words(x) for x in re.split(r"(?<=[.!?…])\s+", heard)]
    left, begun = [], False
    for sentence in re.split(r"(?<=[.!?…])\s+", text.strip()):
        w = _words(sentence)
        mine = [tuple(w[i:i + 3]) for i in range(len(w) - 2)]
        if w in whole if len(w) < 4 else sum(r in runs for r in mine) >= 0.7 * len(mine):
            begun = True
        else:
            left.append(sentence)
            at = next((i for i in range(len(all_of_it)) if w and all_of_it[i:i + 3] == w[:3]), len(h))
            begun |= at < len(h)
    return "" if stopped and begun else " ".join(left)


def _plain(text: str) -> list[str]:
    return [w for w in re.sub(r"[\u2019']", "", text.lower()).translate(_PLAIN).split() if w not in _UH]


def same(a: str, b: str) -> bool:
    """Is it the same in substance, so that an answer to one is an answer to the other?
    The same words, whatever is made of capitals, commas, "uh"; and both asked, or neither."""
    return _plain(a) == _plain(b) and a.rstrip().endswith("?") == b.rstrip().endswith("?")


def begins(a: str, b: str) -> bool:
    """Is ``b`` what they said in ``a``, and more?"""
    a_, b_ = _plain(a), _plain(b)
    return len(a_) < len(b_) and b_[:len(a_)] == a_


def trusts(guess: dict[str, str], who: dict[str, str]) -> bool:
    """May what was written for ``guess`` be said to ``who``? Never if she would have
    trusted that voice less, or greeted somebody."""
    g, w = guess.get("speaker", ""), who.get("speaker", "")
    if guess.get("speaker_new", "") != who.get("speaker_new", ""):
        return False
    known = w.removeprefix("probably:").isidentifier() and w not in ("unknown", "multiple", "short")
    return g == w or known and g in ("", f"probably:{w}")


def about(text: str) -> str:
    """The public soul page, cut like the daemon cuts it: after a whole paragraph."""
    if len(text.encode()) <= MAX_ABOUT:
        return text.strip()
    return text.encode()[:MAX_ABOUT].decode(errors="ignore").rpartition("\n\n")[0].strip()


def turns_of(lines: Iterable[tuple[str, Any]], begins: str = "(The call begins.)") -> list[dict[str, str]]:
    """``(role, text)`` of the call so far → messages that take turns. ``begins``: stands
    before what she said first."""
    out: list[dict[str, str]] = []
    for role, text in lines:
        if not text:
            continue
        if out and out[-1]["role"] == role:
            out[-1]["content"] += f"\n{text}"
        else:
            out.append({"role": role, "content": text})
    if out and out[0]["role"] == "assistant":
        out.insert(0, {"role": "user", "content": begins})
    return out
