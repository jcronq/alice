"""Who is talking on a call: from the sound of each sentence to what Alice and the chat are told.

The models, the voiceprints and the splitting of a sentence into speakers are the
console's own (speaker.py, diarize.py). What is different on a call is the judging. A
sentence over the phone is often too short, and sounds too little like a voiceprint
made at the console, to say much by itself. But everybody on a call speaks into the
same phone in the same room, so two sentences of it are easy to compare. Those that
are alike count as one voice, and its name is decided on all it has said so far.

* A sentence like a voice that has been named is that person's, however short.
* One that isn't begins a voice of its own. It gets a name only by its own sound.
* "A voice nobody knows" needs enough speech to say so. Until then it is somebody.

The voices of a call are kept in memory, and only until it is over.

A name is a label. What Alice may say and do on a call doesn't depend on it.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable

import numpy as np

from .. import diarize, speaker, voice
from .learn import Lesson
from .private import surely_not

log = logging.getLogger("alice-console.calls")

RATE = speaker.RATE
# All limits are from scripts/call_voice_eval.py (``calls``); see docs/components/signal_calls.md.
# How much of a sentence is looked at. The voiceprint model needs 0.1 s for 3 s of
# speech, 0.5 s for 9 s; the splitting is quick only up to 10 s at a time.
PIECE_S = 3.0
SPLIT_S = 10.0
SPLIT_FROM_S = diarize.MIN_CLIP_S
NOBODY_S = 0.3               # the splitting hears a second speaker in the echo; there is nothing of them
SHORTEST_S = 0.6             # less speech than this is compared with nothing
COUNTS_S = 1.0               # …and less than this teaches nothing about a voice
# The same voice as earlier on this call? The more was said, by the voice so far and
# in this sentence, the more alike they have to be.
ALIKE_NEW = 0.48             # the voice has said less than KNOWN_S
ALIKE = ((2.0, 0.54), (3.5, 0.57), (999.0, 0.63))    # (this sentence shorter than, how alike)
KNOWN_S = 5.0
ALIKE_PERHAPS = 0.40         # not enough to count as that voice, enough for "probably"
SAME_SENTENCE = 0.30         # two speakers in one sentence, or two halves of it
ONE_VOICE = 0.66             # two voices of this call turn out to be the same
# Compared with the voiceprints, on all that a voice has said: averaging makes
# everybody's score go up, a guest's too. So SURE is as high as it has to be for a
# guest to get somebody's name no more often than when each sentence was judged alone.
SURE = 0.70
STILL = 0.56                 # …and this is enough to go on being sure
PROBABLE = ((4.0, 0.48), (10.0, 0.52), (9999.0, 0.56))        # (said less than, how close)
UNKNOWN = ((4.0, -1.0), (10.0, 0.30), (9999.0, 0.36))         # further away than this
CLEARLY = 0.05               # …this much more than like anybody else's
LEARNED_LESS = 0.14          # what was learned on the phone counts for this much less
MAX_VOICES = 8
SOMEBODY = "Somebody"
SENTENCES = 4                # so many of the last ones can still be heard again
RECENT = 3                   # what they ask for has to be among the last messages
HANGS_S = 10.0               # looking at a sentence takes longer than this: it won't come any more


@dataclass(eq=False)
class Voice:
    """Somebody on this call."""

    sum: Any
    speech_s: float = 0.0
    name: str = ""                     # for sure

    @property
    def print(self) -> Any:
        return speaker._unit(self.sum)

    def add(self, emb: Any, speech_s: float, sign: int = 1) -> None:
        self.sum = self.sum + sign * emb * min(speech_s, 2 * PIECE_S)
        self.speech_s += sign * speech_s


@dataclass(eq=False)
class Counted:
    """What one sentence has added to the voices, as far as it was heard."""

    heard: int                         # samples
    added: list[tuple[int, Any, float, str]] = field(default_factory=list)    # voice, sound, seconds, its name before


@dataclass(eq=False)
class Part:
    """What one speaker said of a sentence."""

    segments: list[tuple[float, float]]
    speech_s: float
    emb: Any = None                    # None: too little to compare
    perhaps: str = ""                  # rather like the voice of this person on this call


def _embed(emb: Any, x: Any, pool: ThreadPoolExecutor) -> list[Any]:
    """The beginning and the end of a longer sentence, each on its own."""
    n = int(PIECE_S * RATE)
    return [pool.submit(emb.embed, y) for y in ([x[:n], x[-n:]] if len(x) > n * 4 // 3 else [x])]


def _unit_sum(embs: list[Any]) -> Any:
    return speaker._unit(np.sum(embs, axis=0))


def _split(x: Any) -> list[tuple[list[tuple[float, float]], Any]]:
    """Who speaks when in up to SPLIT_S: for each speaker the segments, and the
    sound of them without what several said at once. Empty: one speaker."""
    d = diarize.diarizer()
    if d is None or len(x) <= SPLIT_FROM_S * RATE:
        return []
    segs = diarize.clamp(d.segments(x), len(x) / RATE)
    both = diarize.overlaps(segs)
    out = []
    for who in sorted({s for _a, _b, s in segs}):
        mine = [(a, b) for a, b, s in segs if s == who]
        alone = [x[int(a * RATE):int(b * RATE)] for m in mine for a, b in diarize._minus(*m, both)]
        out.append((mine, np.concatenate(alone) if alone else np.zeros(0, dtype="float32")))
    return out if len(out) > 1 else []


def parts(x: Any, speech_s: float, emb: Any) -> list[Part]:
    """A sentence by speaker. Usually that is one."""
    with ThreadPoolExecutor(4) as pool:
        n = max(1, int(np.ceil(len(x) / (SPLIT_S * RATE))))
        windows = np.array_split(x, n)
        whole = _embed(emb, x, pool)
        found = [f.result() for f in [pool.submit(_split, w) for w in windows]]
        halves = [f.result() for f in whole]
        one = Part([(0.0, len(x) / RATE)], speech_s, _unit_sum(halves))
        if not any(found) and (len(halves) == 1 or np.dot(*halves) >= SAME_SENTENCE):
            return [one]
        out: list[Part] = []
        at = 0.0
        for w, speakers in zip(windows, found):
            for segs, y in speakers or [([(0.0, len(w) / RATE)], w)]:
                sp = speaker.speech_seconds(y)
                if speakers and sp < NOBODY_S:
                    continue
                e = _unit_sum([f.result() for f in _embed(emb, y, pool)]) if sp >= SHORTEST_S else None
                segs = [(at + a, at + b) for a, b in segs]
                same = [p for p in out if e is not None and p.emb is not None and np.dot(e, p.emb) >= SAME_SENTENCE]
                if same:
                    p = max(same, key=lambda p: float(np.dot(e, p.emb)))
                    p.emb = speaker._unit(p.emb * p.speech_s + e * sp)
                    p.speech_s += sp
                    p.segments += segs
                else:
                    out.append(Part(segs, sp, e))
            at += len(w) / RATE
    if len(out) > 1:
        return out
    # One speaker after all. If its two ends still don't sound alike, nobody can tell.
    return [one if len(halves) == 1 or np.dot(*halves) >= SAME_SENTENCE else Part(one.segments, speech_s)]


def _display(people: dict[str, Any], name: str) -> str:
    return people[name].get("display") or name.capitalize()


def _scores(emb: Any, people: dict[str, Any]) -> dict[str, float]:
    """How like each person, by the better of their voiceprints. One learned on the phone
    is closer to every voice on a phone, so it counts for a little less."""
    out = speaker.score_all(emb, people)
    for name, s in speaker.score_all(emb, speaker.phone_prints()).items():
        if name in out:
            out[name] = max(out[name], round(s - LEARNED_LESS, 4))
    return out


def _bar(bars: tuple[tuple[float, float], ...], speech_s: float) -> float:
    return next(bar for up_to, bar in bars if speech_s < up_to)


class Voices:
    def __init__(self, *caller: str) -> None:
        self._met = {c.lower() for c in caller}        # the greeting was for them
        self._new: dict[str, None] = {}                # surely here, and not greeted yet
        self._guess: dict[str, str] = {}               # what was said of the last message
        self._voices: dict[int, Voice] = {}
        self._last = 0
        self._now: dict[int, int] = {}                 # a voice that turned out to be another → that one
        self._counted: dict[Any, Counted] = {}         # the last sentences
        self._lock = threading.Lock()
        self._over = False
        self._caller = {c.lower() for c in caller}
        self._asked: dict[int, tuple[str, set[int | None]]] = {}    # the last messages, and their voices
        self._lesson: Lesson | None = None
        self._alarm = ""                               # private mode has to end: why
        self._looking: dict[int, float] = {}           # sentences being looked at, since when

    # ── is it only the person whose phone this is? ──

    def owner(self) -> str:
        """Under which name they have enrolled. "": they haven't, or nobody can tell voices apart."""
        if speaker.embedder() is None or diarize.diarizer() is None:
            return ""
        return self._enrolled_as(speaker.enrolled()) or ""

    def _enrolled_as(self, people: dict[str, Any]) -> str | None:
        return next((k for k, p in people.items() if {k, str(p.get("display") or "").lower()} & self._caller), None)

    def alarm(self) -> str:
        """Since this was last asked: was a voice heard that is surely not theirs
        ("another voice"), several ("several voices"), or could nobody tell ("unknown")? A
        sentence counts as soon as it was looked at, also if its message has long gone out."""
        with self._lock:
            why, self._alarm = self._alarm, ""
            if any(time.monotonic() - t > HANGS_S for t in self._looking.values()):
                why = why or "unknown"
            return why

    def _notice(self, out: dict[str, Any] | None) -> None:
        if out is None or not (me := self.owner()):
            self._alarm = "unknown"
        elif len((out.get("diar") or {}).get("labels") or ()) > 1:
            self._alarm = "several voices"
        elif surely_not(out["speaker"], me):
            self._alarm = "another voice"

    # ── from the sound ──

    def judge(self, x: Any, speech_s: float, sentence: Any = None, heard: int = 0) -> dict[str, Any] | None:
        """:meth:`_judge`, and what follows from it for private mode."""
        me = threading.get_ident()
        with self._lock:
            self._looking[me] = time.monotonic()
        out = None                                     # if it fails, nobody can tell
        try:
            out = self._judge(x, speech_s, sentence, heard)
        finally:
            with self._lock:
                self._looking.pop(me, None)
                self._notice(out)
        return out

    def _judge(self, x: Any, speech_s: float, sentence: Any = None, heard: int = 0) -> dict[str, Any] | None:
        """Whose sentence is this (16 kHz, silence cut out)? In a thread of its own.
        ``None``: nobody is enrolled, so there is nothing to compare with.

        With a pause in it a sentence comes several times, each time from its beginning:
        ``sentence`` is the same then, and ``heard`` (samples) grows. It counts once, as
        it was heard last."""
        people, emb = speaker.enrolled(), speaker.embedder()
        if not people or emb is None:
            return None
        t0 = time.perf_counter()
        out: dict[str, Any] = {"speaker": "short", "speech_s": round(speech_s, 2), "id_on": True}
        if speech_s >= SHORTEST_S:
            found = parts(np.asarray(x, dtype="float32"), speech_s, emb)
            with self._lock:
                if self._over or not self._again(sentence, heard):
                    return out
                self._name(found, people, out, sentence)
        out["ms"] = round((time.perf_counter() - t0) * 1000, 1)
        speaker._log_scores({"ts": time.time(), "kind": "identify", "phone": True, "decision": out["speaker"],
                             **{k: out[k] for k in ("speech_s", "scores", "alike", "voice_s", "ms") if k in out}})
        return out

    def _again(self, sentence: Any, heard: int) -> bool:
        """Take back what this sentence has added so far. ``False``: more of it has
        been counted already, and this was only slower."""
        if sentence is None:
            return True
        before = self._counted.pop(sentence, None)
        if before is not None and before.heard > heard:
            self._counted[sentence] = before
            return False
        for key, emb, speech_s, name in reversed(before.added if before else []):
            key = self._same(key)
            if (v := self._voices.get(key)) is None:
                continue
            v.add(emb, speech_s, -1)
            v.name = name
            if v.speech_s < 0.01:              # it has said nothing else
                del self._voices[key]
        if self._lesson is not None and before is not None:
            self._lesson.unhear(sentence)
        self._counted[sentence] = Counted(heard)
        for old in list(self._counted)[:-SENTENCES]:
            del self._counted[old]
        return True

    def _add(self, key: int, p: Part, sentence: Any) -> None:
        v = self._voices[key]
        if sentence is not None:
            self._counted[sentence].added.append((key, p.emb, p.speech_s, v.name))
        v.add(p.emb, p.speech_s)

    def _name(self, found: list[Part], people: dict[str, Any], out: dict[str, Any], sentence: Any) -> None:
        """Put the parts of a sentence down to the voices of this call, and name them."""
        labels: dict[int, dict[str, Any]] = {}
        segments = []
        for n, p in enumerate(found):
            key = self._place(p, people, out, sentence)
            label = self._label(self._voices.get(key), people)
            if p.perhaps and label["speaker"] == "short":
                label = {"speaker": "probably:" + p.perhaps, "display": _display(people, p.perhaps)}
            if key is None:
                key = -1 - n                       # too little to compare
            labels[key] = label
            segments += [(a, b, key) for a, b in p.segments]
        if len(labels) == 1:
            [(key, label)] = labels.items()
            out.update(label)
            if self._lesson is not None and len(found) == 1 and key == self._same(self._lesson.voice):
                self._lesson.hear(found[0].emb, found[0].speech_s, sentence)
            if key in self._voices:
                v = self._voices[key]
                out.update(voice=key, voice_s=round(v.speech_s, 2), scores=_scores(v.print, people))
        else:                          # voice.py writes the lines; if it can't, it is somebody
            out["diar"] = {"segments": sorted(segments), "labels": {
                k: {"display": SOMEBODY, **d} if d["speaker"] == "short" else d for k, d in labels.items()}}

    def _place(self, p: Part, people: dict[str, Any], out: dict[str, Any], sentence: Any) -> int | None:
        if p.emb is None:
            return None
        own = _scores(p.emb, people)
        best = max(own, key=own.get)
        like = sorted(((float(np.dot(p.emb, v.print)), k) for k, v in self._voices.items()), reverse=True)
        if like:
            out["alike"] = round(like[0][0], 3)
        for score, k in like:
            v = self._voices[k]
            if v.name and best != v.name and own[best] >= SURE:
                continue               # it is like that voice, but more like somebody else's
            if score < (_bar(ALIKE, p.speech_s) if v.speech_s >= KNOWN_S else ALIKE_NEW):
                if score >= ALIKE_PERHAPS and v.name in people:
                    p.perhaps = v.name
                break
            if p.speech_s >= COUNTS_S:
                self._add(k, p, sentence)
                self._merge(k)
            return k
        if p.speech_s < COUNTS_S:
            return None
        if len(self._voices) == MAX_VOICES:
            del self._voices[min(self._voices, key=lambda k: self._voices[k].speech_s)]
        self._last += 1
        self._voices[self._last] = Voice(np.zeros_like(p.emb))
        self._add(self._last, p, sentence)
        return self._last

    def _merge(self, k: int) -> None:
        v = self._voices[k]
        for j, w in list(self._voices.items()):
            if j != k and np.dot(v.print, w.print) >= ONE_VOICE and not (v.name and w.name and v.name != w.name):
                v.sum, v.speech_s, v.name = v.sum + w.sum, v.speech_s + w.speech_s, v.name or w.name
                del self._voices[j]
                self._now[j] = k

    @staticmethod
    def _label(v: Voice | None, people: dict[str, Any]) -> dict[str, Any]:
        """The verdict on a voice, on all it has said."""
        if v is None:
            return {"speaker": "short"}
        scores = _scores(v.print, people)
        best = max(scores, key=scores.get)
        if v.name in people and scores[v.name] >= STILL and scores[best] - scores[v.name] < CLEARLY:
            best = v.name              # once named, always named, unless that is clearly wrong
        elif scores[best] >= SURE and all(scores[best] - x >= CLEARLY for k, x in scores.items() if k != best):
            v.name = best
        else:
            v.name = ""
        if not v.name and scores[best] < _bar(PROBABLE, v.speech_s):
            return {"speaker": "unknown" if scores[best] < _bar(UNKNOWN, v.speech_s) else "short"}
        return {"speaker": best if v.name else "probably:" + best, "score": scores[best],
                "display": _display(people, best)}

    def _same(self, k: int) -> int:
        while k in self._now:
            k = self._now[k]
        return k

    # ── for a message ──

    def who(self, tokens: list[dict[str, Any]], text: str, turn: int = 0) -> dict[str, str]:
        """What to say about the voice(s) in a message made of the sentences
        with these voice tokens. Empty: nobody can tell, so it is somebody on
        the caller's phone."""
        said = [speaker.consume_token(t.get("token")) or {"speaker": "short"} for t in tokens]
        verdict = self._verdict(said, text)
        self._asked[turn] = text, {r.get("voice") for r in said}
        for old in sorted(self._asked)[:-RECENT]:
            del self._asked[old]
        if verdict == "short":
            return {}
        self._guess = {"speaker": verdict}
        self._new.update(self._unmet(verdict, text))
        return self._told(verdict, self._new)

    def likely(self, verdict: str | None, text: str) -> dict[str, str]:
        """What ``who`` is going to say, from the recogniser's verdict."""
        return {} if verdict in (None, "", "short") else self._told(verdict, {**self._new, **self._unmet(verdict, text)})

    def guess(self, *, brief: bool) -> dict[str, str]:
        """…and before there is one: probably the same voice as last time. Never more than
        that: what is written for a voice she is sure of can't be said to one she isn't.
        Of a ``brief`` word nobody can tell."""
        v = self._guess.get("speaker", "")
        if brief or not v:
            return {}
        return {"speaker": v if ":" in v or v in ("unknown", "multiple") else "probably:" + v}

    @staticmethod
    def _told(verdict: str, new: dict[str, None]) -> dict[str, str]:
        return {"speaker": verdict, **({"speaker_new": ",".join(new)} if new else {})}

    def _unmet(self, verdict: str, text: str) -> dict[str, None]:
        return dict.fromkeys(n for n in self._sure(verdict, text) if n not in self._met)

    def _verdict(self, said: list[dict[str, Any]], text: str) -> str:
        if len(said) == 1:
            [r] = said
            if r["speaker"] == "multiple" and " ".join(text.split()) != " ".join(str(r.get("text") or "").split()):
                return "unknown"           # not the lines the recogniser wrote
            return r["speaker"]
        # Too little to compare says nothing against the others.
        said = [r for r in said if r["speaker"] != "short" or r.get("voice") is not None]
        if not said:
            return "short"
        voices = {self._same(r["voice"]) if r.get("voice") is not None else None for r in said}
        if len(voices) == 1 and None not in voices:
            return said[-1]["speaker"]     # one voice, and by now most is known of it
        verdicts = {r["speaker"] for r in said}
        if len(verdicts) == 1 and "multiple" not in verdicts:
            return verdicts.pop()
        names = {v.removeprefix("probably:") for v in verdicts}
        if len(names) == 1:
            return "probably:" + names.pop()
        # Several people. Not one of them may lend the others a name.
        return "short" if names <= {"short", *speaker.enrolled()} and "short" in names else "unknown"

    def answered(self) -> None:
        """They hear her answer. Until then a greeting may have been cut off."""
        self._met.update(self._new)
        self._new.clear()

    @staticmethod
    def _sure(verdict: str, text: str) -> list[str]:
        people = speaker.enrolled()
        if verdict != "multiple":
            return [verdict] if verdict in people else []
        # The recogniser wrote the lines; "Name?:" is a guess.
        heads = {line.partition(":")[0] for line in text.splitlines()}
        return [slug for slug, p in people.items() if (p.get("display") or slug.capitalize()) in heads]

    # ── learning ──

    def learn(self, turn: int, *, stop: bool = False) -> dict[str, Any]:
        """Alice wants to learn the voice that has just asked for it (or to stop doing
        so). Whether she may is decided here: only for the person whose phone this is,
        never for a voice that is somebody else's or that nobody knows, and never
        because of a few unclear sounds."""
        with self._lock:
            lesson = self._lesson
            if stop:
                self._lesson = None if lesson is None or lesson.going_on else lesson
                return {"ok": lesson is not None and lesson.going_on, "state": "stopped"}
            if lesson is not None and lesson.going_on:
                return {"ok": True, "state": "listening", "heard_s": round(lesson.speech_s)}
            people = speaker.enrolled()
            person = self._enrolled_as(people)
            if person is None:
                return {"ok": False, "error": "not_enrolled"}
            text, asked = self._asked.get(turn, ("", set()))
            voices = {self._same(k) for k in asked if k is not None}      # None: a sound too short to compare
            words = re.findall(r"\w+", text.lower())
            if len(words) < 3 or (voice.stt_lang() == "en" and not {"voice", "voiceprint"} & set(words)):
                return {"ok": False, "error": "unclear"}
            if len(voices) != 1 or (v := self._voices.get(*voices)) is None:
                return {"ok": False, "error": "unclear"}
            if self._label(v, people)["speaker"] not in (person, "probably:" + person, "short"):
                return {"ok": False, "error": "not_them"}
            self._lesson = Lesson(person, *voices)
            return {"ok": True, "state": "begins"}

    def mind(self, say: Callable[[str], Any]) -> None:
        with self._lock:
            if self._lesson is not None:
                self._lesson.mind(say)

    def forget(self) -> None:
        """The call is over."""
        with self._lock:
            self._over = True
            self._voices.clear()
            self._counted.clear()
            if self._lesson is not None:
                self._lesson.over()
                self._lesson = None
