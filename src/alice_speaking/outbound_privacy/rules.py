"""What never needs a model to be recognised, and the masking of credentials."""

from __future__ import annotations

import re
import unicodedata
from typing import Callable, Iterable, Optional

CREDENTIALS = "credentials"
CONTACTS = "contacts"
HOME = "home security"

_INVISIBLE = re.compile("[­​-‏‪-‮⁠-⁤﻿]")


def plain(text: str) -> str:
    """Full-width digits, invisible characters and the like can't hide anything."""
    return _INVISIBLE.sub("", unicodedata.normalize("NFKC", text or ""))


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def _is_card(found: str) -> bool:
    digits = [int(c) for c in _digits(found)]
    if not 13 <= len(digits) <= 19 or digits[0] not in (3, 4, 5, 6):
        return False
    doubled = [d if i % 2 == 0 else (d * 2 - 9 if d > 4 else d * 2) for i, d in enumerate(reversed(digits))]
    return sum(doubled) % 10 == 0


def _is_random(found: str) -> bool:
    """Capitals, small letters and digits all mixed: a key, not a word or a hash."""
    return bool(re.search(r"[a-z]", found) and re.search(r"[A-Z]", found) and len(re.findall(r"\d", found)) > 2)


def _is_callable(found: str) -> bool:
    """Toll-free numbers are printed on everything."""
    return not re.match(r"1?8(?:00|33|44|55|66|77|88)", _digits(found))


_SECRET_NAME = (
    r"(?:pass(?:word|code|phrase)|pwd|pin(?: ?code| number)?|(?:wi-?fi|api|secret|access|private) ?(?:key|token|secret)"
    r"|(?:door|gate|alarm|garage|entry|access|safe|lock|security) ?code|combination)"
)
_IS = r"(?:\s+(?:for|to|of|on|at)(?: \S+){1,4}?)?\s*(?:\bis\b|\bwas\b|'s|:|=)\s*"

Check = Optional[Callable[[str], bool]]
#: Name of the category, pattern (the secret is group ``s``, else the whole), test.
_CREDENTIALS: tuple[tuple[re.Pattern[str], Check], ...] = (
    (re.compile(r"(?<![\d-])(?!000|666|9)\d{3}[- ](?!00)\d{2}[- ](?!0000)\d{4}(?![\d-])"), None),
    (re.compile(r"(?<![\w./-])\d(?:[ -]?\d){12,18}(?![\w-])"), _is_card),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*-----|\Z)"), None),
    (re.compile(
        r"\b(?:sk-[\w-]{16,}|gh[pousr]_\w{20,}|github_pat_\w{20,}|glpat-[\w-]{16,}|xox[a-z]-[\w-]{10,}"
        r"|AKIA[A-Z0-9]{12,}|AIza[\w-]{20,}|eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]*)"), None),
    (re.compile(r"\bBearer\s+(?P<s>[\w.~+/=-]{16,})", re.I), None),
    (re.compile(r"[?&](?:token|key|secret|sig|signature|access_token|api_?key|auth|password)=(?P<s>[^\s&#]{6,})", re.I), None),
    (re.compile(r"\b[a-z][\w+.-]*://[^\s/:@]+:(?P<s>[^\s/@]+)@", re.I), None),
    (re.compile(r"(?<![\w/=.-])(?P<s>[A-Za-z0-9_+-]{24,}={0,2})(?![\w/=.-])"), _is_random),
    (re.compile(_SECRET_NAME + _IS + r"[\"'“`*]*(?P<s>[^\s\"'”`*]*\d[^\s\"'”`*]*)", re.I),
     lambda s: len(s.rstrip(".,;!?")) >= 4),
)
#: For masking only: "the password is swordfish" is for the model to stop.
_MASK_MORE = re.compile(_SECRET_NAME + _IS + r"[\"'“`*]*(?P<s>[^\s\"'”`*]{3,})", re.I)

_OTHER: tuple[tuple[str, re.Pattern[str], Check], ...] = (
    (CONTACTS, re.compile(
        r"(?<![\w.+/=-])(?:\+?\d{1,3}[ .-]?)?(?:\(\d{3}\)\s?|\d{3}[ .-])\d{3}[ .-]\d{4}(?![\w-])"), _is_callable),
    (CONTACTS, re.compile(r"(?<![\w+/=])\+\d(?:[ .-]?\d){7,14}(?!\w)"), _is_callable),
    (CONTACTS, re.compile(r"(?<![\w.+/=-])[2-9]\d{2}[2-9]\d{6}(?![\w-])"), _is_callable),
    (CONTACTS, re.compile(r"(?<![\w.@/:-])[\w.+-]+@(?:[\w-]+\.)+[a-z]{2,}\b", re.I), None),
    (CONTACTS, re.compile(
        r"\b\d{1,5}[a-z]?\s+(?:(?:[NSEW]|North|South|East|West)\.?\s+)?(?:[A-Z][\w'.-]*\s+){1,3}"
        r"(?:Street|St|Avenue|Ave|Road|Rd|Lane|Ln|Drive|Dr|Boulevard|Blvd|Court|Ct|Terrace|Highway|Hwy|Parkway|Pkwy)\b"),
     None),
    (HOME, re.compile(
        r"(?<![\w.])(?:10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2}"
        r"|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])(?:\.\d{1,3}){2})(?![\w.]*\d)"), None),
    (HOME, re.compile(r"\b[a-z][\w-]*\.(?:local|lan|internal|home\.arpa)\b(?!\()", re.I), None),
    (HOME, re.compile(
        r"(?<![\w/:.])(?:/(?:home|Users|root|state|mnt|srv|data)/[\w.-]+|~/[\w.-]+/[\w.-]+|[A-Z]:\\Users\\\w+)"), None),
)


def _found(pattern: re.Pattern[str], check: Check, text: str) -> Iterable[tuple[int, int]]:
    for m in pattern.finditer(text):
        span = m.span("s") if "s" in pattern.groupindex else m.span()
        if check is None or check(text[slice(*span)]):
            yield span


def find(text: str, said: Iterable[str] = ()) -> Optional[str]:
    """The category of the first thing in ``text`` that may not go out, unless
    exactly that was already said in the chat (``said``)."""
    text = plain(text)
    before = re.sub(r"[\s().-]", "", " ".join(plain(s) for s in said)).lower()

    def new(span: tuple[int, int]) -> bool:
        thing = re.sub(r"[\s().-]", "", text[slice(*span)]).lower()
        return not thing or thing not in before

    for pattern, check in _CREDENTIALS:
        if any(new(s) for s in _found(pattern, check, text)):
            return CREDENTIALS
    for category, pattern, check in _OTHER:
        if any(new(s) for s in _found(pattern, check, text)):
            return category
    return None


def _credential_spans(text: str) -> list[tuple[int, int]]:
    return [s for pattern, check in (*_CREDENTIALS, (_MASK_MORE, None)) for s in _found(pattern, check, text)]


def credentials(text: str) -> set[str]:
    """Every credential the patterns recognise in ``text``, to find it elsewhere.
    Not short plain words: "the password is your dog's name"."""
    text = plain(text)
    found = (text[slice(*s)].rstrip(".,;!?") for s in _credential_spans(text))
    return {s for s in found if len(re.findall(r"\w", s)) >= (4 if re.search(r"\d", s) else 6)}


def _again(secret: str) -> re.Pattern[str]:
    """The same secret, a number also with other separators."""
    if re.fullmatch(r"\d[\d .-]+", secret):
        return re.compile(r"(?<!\d)" + r"[ .-]?".join(_digits(secret)) + r"(?!\d)")
    return re.compile(r"(?<!\w)" + re.escape(secret) + r"(?!\w)", re.I)


def mask(text: str, also: Iterable[str] = (), *, keep_end: bool = True) -> tuple[str, bool]:
    """``text`` with credentials, card and social security numbers blacked out but
    for the last characters (``keep_end=False``: entirely), and whether there were
    any. ``also``: more of them, word for word. One that is recognised in one place
    is blacked out wherever it stands."""
    text = plain(text)
    spans = _credential_spans(text)
    for secret in {plain(a).strip() for a in also if isinstance(a, str)} - {""}:
        spans += [m.span() for m in re.finditer(re.escape(secret), text)]
        spans += [m.span() for m in _again(secret).finditer(text)]
    for secret in credentials(text):
        spans += [m.span() for m in _again(secret).finditer(text)]
    out, done = [], 0
    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    for start, end in merged:
        secret = text[start:end].rstrip(".,;!?")
        end = start + len(secret)
        keep = 0 if not keep_end else 4 if len(secret) >= 11 else 2 if len(secret) >= 8 else 1 if len(secret) >= 6 else 0
        out += [text[done:start], "•" * 6, secret[len(secret) - keep:] if keep else ""]
        done = end
    return "".join(out) + text[done:], bool(merged)
