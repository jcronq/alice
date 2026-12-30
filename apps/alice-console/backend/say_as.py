"""How the voice says words that it would get wrong: "mm", "shh", "hitchhiker".

Only for the sound. It is done where the sound is made (``KokoroTTS.synth`` in voice.py), so it
holds for the page, the app, calls and reading aloud, and the text on screen, in the chat and in
"what they heard of it" stays as written.

Two lists, word → how it is said; this machine's wins:

    assets/say-as.json      comes with the repo: words, never names of people
    say-as.json             next to voice.json, this machine's own (scripts/say-as.sh); it is
                            read again when it changes, so an entry counts from the next sentence

A word is written in small letters and also stands for "Word", "words" and "word's"; "o+" is one
or more of that letter, and "-" is also a space. A word itself goes before a
pattern. Capitals of up to three letters are taken for an
abbreviation and left alone ("MM"). How it is said is another spelling, or phonemes in slashes,
as Kokoro knows them. A number after one is how long it is held, in 40ths of a second. What is in
[ ] is said with the lips closed; what is in { } is said and then left out, for a sound that Kokoro
only knows after a vowel: "p{ˈʌ}f6" is the end of "puff".

Why the brackets: Kokoro opens its mouth on every "m" that stands alone, and it sounds like "ma",
"um" or "mama". Held by the model itself, an "m" keeps the melody of its sentence, and what is
over 430 Hz, which a closed mouth doesn't let out, is taken away for just that word.

A word that is said two ways, "I live here" and "it's live", is by_context.py's, unless it stands in a list.
"""
from __future__ import annotations

import json
import logging
import re
import threading
from pathlib import Path
from typing import Any, Callable, NamedTuple

from . import by_context

log = logging.getLogger("alice-console.say_as")

SHIPPED = Path(__file__).resolve().parents[1] / "assets" / "say-as.json"
MARK = "↓"               # before a word that something is done to; Kokoro knows it, eSpeak never writes it
STAND_IN = "zoob", re.compile(r"(?<![^\s;:,.!?—…\"“”()])z[ˈˌ]?uːb(?![^\s;:,.!?—…\"“”()])")      # a word no text has, and what eSpeak makes of it
#: A hum that is all there is to say comes out open and wavering. So it is said as the
#: beginning of this, and the rest is cut off in the pause.
AFTER = ", ðæt smˈɛlz ɡˈʊd."

_NUMBER = (r"\d+(?:[.,]\d+)*|[½¼¾⅛]|zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|twenty|"
           r"thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|half|few|several|many|per|a|each")
_MM = re.compile(rf"(?<![\w.])({_NUMBER})(\s*-?\s*)mm(?![\w'’]|-[a-z])|(?<![\w/:])mm(?=\s+of\b|[²³])", re.I)


def units(text: str) -> str:
    """"5 mm" and "a few mm of rain" are millimetres; "an mm" and "Mm." are hums."""
    def said(m: "re.Match[str]") -> str:
        if m[0].endswith("MM"):
            return m[0]
        n, gap = m[1] or "", m[2] or ""
        one = n.lower() in ("1", "one", "a", "per", "each") or "-" in gap
        return f"{n}{gap or ' ' * bool(n)}millimeter{'' if one else 's'}"
    return _MM.sub(said, text)


class Sound(NamedTuple):
    """Phonemes of one word, and what is done to them."""
    held: dict[int, int]                    # which one → frames of 1/40 s
    spans: tuple[tuple[int, int, str], ...]  # from, to, "[" or "{"


def _read(notation: str) -> tuple[str, Sound]:
    plain, held, spans, begun = "", {}, [], []
    for part in re.findall(r"\d+|.", notation):
        if part.isdigit():
            held[len(plain) - 1] = int(part)
        elif part in "[{":
            begun = [len(plain), part]
        elif part in "]}":
            spans.append((begun[0], len(plain), begun[1]))
        else:
            plain += part
    return plain, Sound(held, tuple(spans))


def _pattern(word: str) -> str:
    return re.sub(r"(\\-|\\ )", "[- ‑]", re.escape(word.lower())).replace(r"\+", "+").replace("'", "['’]")


def _plural(phonemes: str) -> str:
    end = phonemes.rstrip("]}0123456789")[-1:]
    return phonemes + ("ᵻz" if end in "szʃʒʧʤ" else "s" if end in "ptkfθ" else "z")


class Words:
    """The two lists put together."""

    def __init__(self, entries: dict[str, str]) -> None:
        self.entries = entries
        self._says = sorted(entries.items(), key=lambda e: -len(e[0]))
        self._find = re.compile(r"(?<![\w/:'’])(?:" + "|".join(f"({_pattern(w)})" for w, _ in self._says)
                                + r")(['’]?s)?(?![\w]|[/:]\w|['’]\w)", re.I) if entries else None

    def respelt(self, text: str) -> tuple[str, list[str]]:
        """The text for the phonemizer, and what each stand-in in it stands for."""
        own: list[str] = []

        def said(m: "re.Match[str]") -> str:
            which = next(i for i in range(len(self._says)) if m[i + 1] is not None)
            word, s, how = m[which + 1], m[len(self._says) + 1] or "", self._says[which][1]
            how = self.entries.get((word + s).lower()) or self.entries.get(word.lower(), how)   # "psst" before "ps+t"
            if (word + s).lower() in self.entries:
                s = ""
            if word.isupper() and 1 < len(word) <= 3:
                return m[0]
            if not how.startswith("/"):
                return (how[:1].upper() + how[1:] if word[:1].isupper() else how) + s
            how = how.strip("/")
            own.append(_plural(how) if s else how)
            return STAND_IN[0]

        text = units(text)
        return (self._find.sub(said, text) if self._find else text), own

    def phonemes(self, text: str, phonemize: Callable[[str], str]) -> tuple[str, list[Sound]]:
        """What Kokoro gets, and what is to be done to each word in it that has a MARK."""
        text, own = self.respelt(text)
        espeak, phonemize = phonemize, lambda t: by_context.phonemes(t, espeak)      # "live", "read": as they're meant
        out = phonemize(text)
        if not own:
            return out, []
        sounds: list[Sound] = []
        plain = []
        for how in own:
            each = [_read(w) for w in how.split()]
            sounds += [x for _, x in each if x.held or x.spans]
            plain.append(" ".join(MARK * bool(x.held or x.spans) + w for w, x in each))
        if len(STAND_IN[1].findall(out)) == len(own):
            it = iter(plain)
            return STAND_IN[1].sub(lambda m: next(it), out), sounds
        parts = text.split(STAND_IN[0])           # eSpeak drew one together with its neighbour
        out = " ".join(x for a, b in zip(parts, [*plain, ""]) for x in (phonemize(a).strip() if a.strip() else "", b) if x)
        return re.sub(r"\s+(?=[;:,.!?…])", "", out), sounds


def _load(path: Path) -> dict[str, str]:
    try:
        got = json.loads(path.read_text())
        return {str(k).strip().lower(): str(v).strip() for k, v in got.items() if str(k).strip() and str(v).strip()}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, AttributeError) as e:
        log.warning("say_as: %s can't be read: %s", path.name, type(e).__name__)
        return {}


_now: tuple[Any, Words] | None = None


def words(own: Path) -> Words:
    """The lists as they are now. ``own``: this machine's file."""
    global _now
    seen = (own, *(p.stat().st_mtime_ns if p.exists() else 0 for p in (SHIPPED, own)))
    if _now is None or _now[0] != seen:
        shipped, mine = _load(SHIPPED), _load(own)
        try:
            made = Words({**mine, **{w: how for w, how in shipped.items() if w not in mine}})
        except (re.error, IndexError) as e:
            log.warning("say_as: %s is left out: %s", own.name, e)
            made = Words(shipped)
        _now = (seen, made)
    return _now[1]


# ─── in the model ────────────────────────────────────────────────────────

MARKS = ";:,.!?—…\"“”()"
_SUM = b"/encoder/predictor/ReduceSum_output_0"     # how long each phoneme is, before ``speed``
USUAL = 3.0                                         # that of an "m" which stands alone: 2 to 4
EARLY = 1560                                        # samples: a sound is heard so long before its place


def with_lengths(model: bytes) -> bytes | None:
    """Kokoro's file, but ``speed`` may be a number for each phoneme, and it says how long they are.

    The graph divides the lengths by ``speed`` one by one anyway; only its input is declared
    to be a single number. That "1" becomes "any", in as many bytes, and an output is appended,
    which protobuf reads as a part of the same graph. ``None``: this isn't the file we know."""
    at = model.rfind(b"\x0a\x05speed\x12")
    dim = model.find(b"\x0a\x02\x08\x01", at, at + 40)
    if at < 0 or dim < 0 or _SUM not in model:
        return None
    out = b"\x0a" + bytes([len(_SUM)]) + _SUM
    graph = b"\x62" + bytes([len(out)]) + out
    return b"".join((model[:dim + 2], b"\x12\x00", model[dim + 4:], b"\x3a", bytes([len(graph)]), graph))


def closed(x: Any, start: int, end: int, rate: int = 24000) -> Any:
    """``x`` with the lips closed between two samples."""
    import numpy as np

    start, end, pad, ramp = max(0, start), min(len(x), end), 1200, int(.018 * rate)
    a, b = max(0, start - pad), min(len(x), end + pad)
    n = 1 << (b - a - 1).bit_length()
    gain = np.maximum(1 / np.sqrt(1 + (np.fft.rfftfreq(n, 1 / rate) / 430) ** 6), .02)
    y = np.fft.irfft(np.fft.rfft(x[a:b], n) * gain, n)[:b - a]
    here = np.zeros(b - a)
    here[(0 if start == 0 else start - a):(b - a if end == len(x) else end - a)] = 1
    bell = np.hanning(2 * ramp + 1)
    here = np.convolve(np.pad(here, ramp, mode="edge"), bell / bell.sum(), "valid")
    out = x.copy()
    out[a:b] = x[a:b] * (1 - here) + y * here
    return out


def without(x: Any, start: int, end: int) -> Any:
    """``x`` without what is between two samples; 5 ms of the one side go over into the other."""
    import numpy as np

    start, end = max(0, start), min(len(x), end)
    n = min(120, start, len(x) - end)
    if n <= 0:
        return np.concatenate([x[:start], x[end:]])
    up = np.linspace(0, 1, n)
    return np.concatenate([x[:start - n], x[start - n:start] * (1 - up) + x[end:end + n] * up, x[end + n:]])


class Session:
    """Kokoro's session, which does to the words with a MARK what ``sounds`` says, one after another."""

    def __init__(self, session: Any) -> None:
        self._s = session
        self.vocab: dict[str, int] = {}
        self.sounds: list[Sound] = []
        self.cut = False                         # only the hums before AFTER are wanted
        self.here = threading.local()            # ``runs``, if this thread wants to know when what is said (word_times.py)

    def _note(self, said: str, edge: Any, sound: Any) -> None:
        if (runs := getattr(self.here, "runs", None)) is not None:
            runs.append((said, edge, sound))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._s, name)

    def get_outputs(self) -> list[Any]:
        return self._s.get_outputs()[:1]

    def run(self, names: Any, inputs: dict[str, Any], options: Any = None) -> list[Any]:
        import numpy as np

        audio = [self._s.get_outputs()[0].name]
        key = "tokens" if "tokens" in inputs else "input_ids"
        tokens, mark = inputs[key], self.vocab.get(MARK)
        back = {v: k for k, v in self.vocab.items()}
        if mark not in tokens[0]:
            if getattr(self.here, "runs", None) is None:
                return self._s.run(audio, inputs, options)
            x, long = self._s.run([*audio, _SUM.decode()], inputs, options)      # it makes them anyway
            frames = np.maximum(1, np.round(np.asarray(long, "float64").ravel() / np.ravel(inputs["speed"])))
            n = np.asarray(x).size
            self._note("".join(back.get(int(t), " ") for t in tokens[0]),
                       np.concatenate([[0], np.cumsum(frames)]) * n / frames.sum(), np.asarray(x).ravel())
            return [x]
        at, places = 0, []
        for t in tokens[0]:
            if t == mark:
                places.append(at)
            else:
                at += 1
        found = list(zip(places, self.sounds))
        del self.sounds[:len(places)]
        tokens = tokens[:, tokens[0] != mark]
        inputs = {**inputs, key: tokens}
        said = "".join(back.get(int(t), " ") for t in tokens[0])      # the ends are 0
        # How long the model would make them it says only together with the sound. So the first
        # try takes the usual length of an "m" for it, and another is made if that was far off.
        base = float(np.ravel(inputs["speed"])[0])
        held = {at + i: frames for at, sound in found for i, frames in sound.held.items()}
        speed = np.full(len(said), base)
        for i, frames in held.items():
            speed[i] = base * USUAL / frames
        for _ in range(2):
            x, long = self._s.run([*audio, _SUM.decode()], {**inputs, "speed": speed.astype("float32")}, options)
            long = np.asarray(long, "float64").ravel()
            frames = np.maximum(1, np.round(long / speed))
            if all(.55 * n <= frames[i] <= 1.5 * n for i, n in held.items()):
                break
            for i, n in held.items():
                speed[i] = long[i] / n
        x = np.asarray(x)
        y = x.ravel().astype("float64")
        edge = np.concatenate([[0], np.cumsum(frames)]) * len(y) / frames.sum()
        now = edge                                 # …where they are when that is done
        for at, sound in reversed(found):          # from the end: leaving something out moves what follows
            for a, b, kind in reversed(sound.spans):
                s, e = int(edge[at + a]) - EARLY, int(edge[at + b]) - EARLY
                if kind == "{":
                    n = len(y)
                    y = without(y, s - 480, e + 480)          # with the glides into and out of it
                    now = np.where(now > e, now - (n - len(y)), now)
                    continue
                if said[at + b] in MARKS or not said[at + b:].strip():
                    e += EARLY + 900                          # it dies away in the pause
                y = closed(y, s, e)
        if self.cut:
            y = y[:int(edge[said.rindex(AFTER)]) + 900]
            y[-600:] *= np.cos(np.linspace(0, np.pi / 2, 600)) ** 2
            said = said[:said.rindex(AFTER)]
        self._note(said, now, y)
        return [y.astype(x.dtype).reshape((*x.shape[:-1], len(y)))]


def only_hums(phonemes: str, sounds: list[Sound]) -> bool:
    return len(re.findall(rf"[^\s{re.escape(MARKS)}]+", phonemes)) == len(sounds) > 0 and all(
        any(kind == "[" for *_, kind in x.spans) for x in sounds)
