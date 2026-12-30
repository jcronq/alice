"""When each written word of a sentence is said, for a screen that shows her words as she says them.

Kokoro knows how long it makes every phoneme (``say_as.Session`` writes it down). Those are put
together to the words of the text, and the words of the text to what stands on the screen, which may
be written differently ("$5" is said "five dollars"). Without them, with another voice or a model
file nobody knows, the length of the sound is shared out by letters. ``by`` says which it was.

What a client gets is one number for each word of the written text, split at white space:
milliseconds from the beginning of the sound. docs/components/words_as_spoken.md
"""
from __future__ import annotations

import io
import re
import wave
from difflib import SequenceMatcher
from typing import Any, NamedTuple

from . import say_as

RATE = 24000
VOICE, LENGTH = "voice", "length"
#: What a break is worth in letters, and the silence at the ends of a sound (measured for the game, docs/TELLING.md there).
STOP, COMMA, PARAGRAPH = 10, 6, 8
LEAD_S, TAIL_S = 0.15, 0.3
_MARKS = say_as.MARKS
_LETTER = re.compile(r"\w")


class Said(NamedTuple):
    """The words that are said, and when each begins (s)."""

    words: list[tuple[str, float]]
    seconds: float
    by: str


def has_letters(word: str) -> bool:
    return _LETTER.search(word) is not None


def _bare(word: str) -> str:
    return re.sub(r"[\W_]+", "", word).lower()


def _size(word: str) -> float:
    """About how many sounds a word has. A digit is a word of its own."""
    return sum(4.0 if c.isdigit() else 1.0 for c in word if c.isalnum()) or 0.0


def spread(text: str, seconds: float) -> Said:
    """Only from the length of the sound."""
    at, now, before = [], 0.0, ""
    for m in re.finditer(r"\S+", text):
        if before:
            bare = before.rstrip("\"“”'’)*]")
            now += 1 + (STOP if bare[-1:] in tuple(".!?…") else COMMA if bare[-1:] in tuple(",;:") else 0)
            now += PARAGRAPH if "\n\n" in text[at[-1][2]:m.start()] else 0
        at.append((m[0], now, m.end()))
        now += _size(m[0])
        before = m[0]
    lead = min(LEAD_S, seconds * .1)
    talk = max(0.0, seconds - lead - min(TAIL_S, seconds * .1))
    return Said([(w, lead + (x / now * talk if now else 0)) for w, x, _ in at], seconds, LENGTH)


# ── from the voice ──

def _groups(phonemes: str, edges: Any) -> list[tuple[str, float]]:
    """The phonemes of each word, and where they begin."""
    return [(m[0], float(edges[m.start() + len(m[0]) - len(m[0].lstrip(_MARKS))])) for m in re.finditer(r"\S+", phonemes)
            if m[0].strip(_MARKS)]


def _ends(word: str) -> str:
    """The mark after which there is a pause."""
    return m[1] if (m := re.search(r"([.,!?;:…])[\"“”'’)*\]]*$", word)) else ""


def fit(text: str, groups: list[tuple[str, float]]) -> list[tuple[str, float]] | None:
    """Which phonemes belong to which word? Mostly one after the other; but "of the" is said as one
    word, and "2026" as three. The marks stand in both, and a long word has many sounds."""
    words = [w for w in text.split() if has_letters(w)]
    n, m = len(words), len(groups)
    if not n or not m:
        return None
    want = [_ends(w) for w in words]
    has = [_ends(g) for g, _ in groups]
    if n == m and all(a == b or not a for a, b in zip(want, has)):
        return [(w, t) for w, (_, t) in zip(words, groups)]
    size = [_size(w) for w in words]
    long = [len(re.sub(r"[ˈˌː\W]", "", g)) for g, _ in groups]
    inf = float("inf")
    cost = [[inf] * (m + 1) for _ in range(n + 1)]
    back: dict[tuple[int, int], tuple[int, int]] = {}
    cost[0][0] = 0.0
    steps = [(1, k) for k in range(1, 9)] + [(2, 1), (3, 1), (1, 0)]
    for i in range(n):
        for j in range(max(0, i * m // n - 12), min(m, i * m // n + 12) + 1):
            if (c := cost[i][j]) == inf:
                continue
            for a, b in steps:
                if i + a > n or j + b > m:
                    continue
                x, y = sum(size[i:i + a]), sum(long[j:j + b])
                new = c + abs(x - y) / (2 + max(x, y)) * 2 + .4 * (a + b - 2 if b else 4)
                if b:
                    new += 1.5 * (want[i + a - 1] != has[j + b - 1]) + 1.5 * sum(map(bool, has[j:j + b - 1] + want[i:i + a - 1]))
                if new < cost[i + a][j + b]:
                    cost[i + a][j + b], back[i + a, j + b] = new, (i, j)
    if cost[n][m] == inf:
        return None
    out: list[tuple[str, float]] = []
    i, j = n, m
    while i:
        i0, j0 = back[i, j]
        t0 = groups[min(j0, m - 1)][1]
        t1 = groups[j][1] if j < m else t0 + .07 * long[-1]
        all_, so_far = sum(size[i0:i]) or 1, 0.0
        part = []
        for k in range(i0, i):                 # several in one: by letters
            part.append((words[k], t0 + (t1 - t0) * so_far / all_))
            so_far += size[k]
        out[:0] = part
        i, j = i0, j0
    return out


def from_voice(text: str, runs: list[tuple[str, Any, Any]], samples: int) -> Said | None:
    """``runs``: what the model was asked for one after the other: phonemes, where each begins (samples),
    and the sound. ``samples``: how much came out of it, with the silence at the ends taken away."""
    try:
        from kokoro_onnx.trim import trim
    except ImportError:                        # no Kokoro here, only a stand-in, which cuts nothing off
        def trim(x: Any) -> Any:
            return x, (0, len(x))

    cut = []
    for phonemes, edges, sound in runs:
        x, (head, _) = trim(sound)
        cut.append((phonemes, edges, int(head), len(x)))
    if not cut:
        return None
    gap = max(0.0, samples - sum(c[3] for c in cut)) / max(1, len(cut) - 1)
    groups, begun = [], 0.0
    for phonemes, edges, head, length in cut:
        groups += [(g, max(0.0, begun + min(length, max(0.0, t - say_as.EARLY - head))) / RATE)
                   for g, t in _groups(phonemes, edges)]
        begun += length + gap
    words = fit(text, groups)
    return None if words is None else Said(words, samples / RATE, VOICE)


def seconds_of(wav: bytes) -> float:
    with wave.open(io.BytesIO(wav)) as w:
        return w.getnframes() / w.getframerate()


def make(tts: Any, text: str) -> tuple[bytes, Said]:
    """The sound of ``text``, and when its words are said."""
    said = None
    if hasattr(tts, "timed"):
        wav, said = tts.timed(text)
    else:
        wav = tts.synth(text)
    return wav, said or spread(text, seconds_of(wav))


# ── onto what is written ──

def onto(written: str, said: Said) -> list[int]:
    """For each word on the screen (``written.split()``) when to show it, in ms. Words that are said
    otherwise than they are written come in step with what is said in their place."""
    words = written.split()
    mine = [i for i, w in enumerate(words) if has_letters(w)]
    if not mine or not said.words:
        return [0] * len(words)
    if len(mine) == len(said.words):
        at = [t for _, t in said.words]
    else:
        at = [0.0] * len(mine)
        spoken = [_bare(w) for w, _ in said.words]
        times = [*(t for _, t in said.words), max(said.seconds - min(TAIL_S, said.seconds * .1), said.words[-1][1])]
        i = j = 0
        blocks = SequenceMatcher(None, [_bare(words[k]) for k in mine], spoken, autojunk=False).get_matching_blocks()
        for a, b, n in blocks:
            sizes = [_size(words[mine[k]]) or 1 for k in range(i, a)]
            for k in range(i, a):              # …between two that are the same: by letters
                at[k] = times[j] + (times[b] - times[j]) * sum(sizes[:k - i]) / sum(sizes)
            at[a:a + n] = times[b:b + n]
            i, j = a + n, b + n
    out = [-1.0] * len(words)
    for k, t in zip(mine, at):
        out[k] = t
    for k, t in enumerate(out):                # a dash comes with the word before it
        if t < 0:
            out[k] = out[k - 1] if k else 0.0
    return [max(0, round(max(out[:k + 1]) * 1000)) for k in range(len(out))]


def reach(written: str, at: int, sentence: str) -> int:
    """She says ``sentence``, which may be reworded: up to where in ``written`` is that, from ``at`` on?
    ``at``, if nothing of it is there."""
    want = [b for w in sentence.split() if (b := _bare(w))]
    here = [(m.end(), _bare(m[0]), m[0]) for m in re.finditer(r"\S+", written[at:])]
    here = [x for x in here if x[1]][:len(want) * 2 + 12]
    blocks = SequenceMatcher(None, want, [x[1] for x in here], autojunk=False).get_matching_blocks()
    good = [b for b in blocks if b.size > 1 or b.size and len(want[b.a]) > 3 or b.size == len(want) > 0]
    if not good:
        return at
    last, over = good[-1].b + good[-1].size - 1, len(want) - good[-1].a - good[-1].size
    if over and _ends(here[last][2]) not in tuple(".!?…"):      # it ends in other words ("five dollars" for "$5."): to the end of the sentence
        last = next((k for k in range(last + 1, min(len(here), last + over + 3)) if _ends(here[k][2]) in tuple(".!?…")), last)
    return at + here[last][0]
