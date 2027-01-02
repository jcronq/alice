"""What never needs a model to be recognised, and the masking of credentials."""

from __future__ import annotations

import base64
import binascii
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


def _is_real(found: str) -> bool:
    """Not a gap that is filled in later: ``%s``, ``$(cat key)``, ``${WG0_KEY}``, ``<your-token>``."""
    return not re.match(r"%s(?!\w)|\$\(|\$\{\w+\}|\$[A-Z]+_[A-Z0-9_]+(?!\w)|<[^<>]*>?$|\{\{|·+$", found)


_P25519 = 2**255 - 19
_ORDER = 2**252 + 27742317777372353535851937790883648493


def _is_x25519_public(key: str) -> bool:
    """Can this WireGuard key be a public one? Those all lie in one subgroup, where a private or a
    shared key lands only once in 16 times. So calling a private key "PublicKey" doesn't get it out."""
    try:
        x = int.from_bytes(base64.b64decode(key + "=" * (-len(key) % 4), validate=True), "little") % 2**255
    except (ValueError, binascii.Error):
        return False
    # The Montgomery ladder of RFC 7748: the order times the point must be the neutral element.
    a, b, c, d = 1, 0, x, 1
    for bit in bin(_ORDER)[2:]:
        if bit == "1":
            a, b, c, d = c, d, a, b
        p, m = a + b, a - b
        c, d = pow((c - d) * p + (c + d) * m, 2, _P25519), x * pow((c - d) * p - (c + d) * m, 2, _P25519) % _P25519
        p, m = p * p % _P25519, m * m % _P25519
        a, b = p * m % _P25519, (p - m) * (p + 121665 * (p - m)) % _P25519
        if bit == "1":
            a, b, c, d = c, d, a, b
    return x > 1 and b == 0


def _is_ssh_public(blob: str) -> bool:
    """Its parts, each with its length before it, begin with the kind of a public key and fill it exactly."""
    try:
        raw = base64.b64decode(blob + "=" * (-len(blob) % 4), validate=True)
    except (ValueError, binascii.Error):
        return False
    parts = []
    while raw:
        size = int.from_bytes(raw[:4], "big")
        if len(raw) < 4 + size:
            return False
        parts.append(raw[4:4 + size])
        raw = raw[4 + size:]
    kind = parts[0] if parts else b""
    if kind == b"ssh-ed25519":
        return [len(p) for p in parts[1:]] == [32]
    if kind == b"ssh-rsa":
        return len(parts) == 3 and len(parts[1]) <= 4
    return kind.startswith(b"ecdsa-sha2-nistp") and len(parts) == 3


#: 32 bytes in base64, as WireGuard writes every key.
_WG_KEY = r"(?<![\w/+-])[A-Za-z0-9+/]{43}=(?![\w/+=])"
_PUBLIC: tuple[tuple[re.Pattern[str], Callable[[str], bool]], ...] = (
    (re.compile(r"\b(?P<s>(?:ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp\d+)\s+(?P<key>AAAA[A-Za-z0-9+/]+={0,2}))"), _is_ssh_public),
    (re.compile(r"(?:public[ _]?key\b[^\n=:]{0,40}(?:\bis\b|=|:)|peer)\s*[\"'“`]*(?P<s>(?P<key>" + _WG_KEY + "))", re.I),
     _is_x25519_public),
)


#: The made-up address in docs/user, for what the installer prints. Exactly this one, not its neighbours.
_EXAMPLE = re.compile(r"(?<![\w.])192\.168\.1\.20(?![\w.]*\d)")


def _without_public(text: str) -> str:
    """Public keys are there to be given away, and so is the example in our own docs: dots in their place, so every position stays."""
    text = _EXAMPLE.sub(lambda m: "·" * len(m[0]), text)
    for pattern, check in _PUBLIC:
        text = pattern.sub(lambda m: m[0].replace(m["s"], "·" * len(m["s"])) if check(m["key"]) else m[0], text)
    return text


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
    (re.compile(r"[?&](?:token|key|secret|sig|signature|access_token|api_?key|auth|password)=(?P<s>[^\s&#]{6,})", re.I), _is_real),
    (re.compile(r"\b[a-z][\w+.-]*://[^\s/:@]+:(?P<s>[^\s/@]+)@", re.I), _is_real),
    (re.compile(_WG_KEY), None),
    (re.compile(r"\b[A-Z][A-Z0-9_]*(?:KEY|TOKEN|SECRET)=[\"']?(?P<s>(?![~/.])[^\s\"']*\d[^\s\"']*)"),
     lambda s: len(s) >= 12 and _is_real(s)),
    (re.compile(r"(?<![\w/=.-])(?P<s>[A-Za-z0-9_+-]{24,}={0,2})(?![\w/=.-])"), _is_random),
    (re.compile(_SECRET_NAME + _IS + r"[\"'“`*]*(?P<s>(?:(?!\\n)[^\s\"'”`*])*\d(?:(?!\\n)[^\s\"'”`*])*)", re.I),
     lambda s: len(s.rstrip(".,;!?")) >= 4 and _is_real(s)),
)
#: For masking only: "the password is swordfish" is for the model to stop. A private key is no
#: word, so "the private key is made on your computer" has none in it.
_MASK_MORE = re.compile(r"(?!private)" + _SECRET_NAME + _IS + r"[\"'“`*]*(?P<s>(?:(?!\\n)[^\s\"'”`*]){3,})", re.I)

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
    # Not a file like ``plugins.local.yaml`` or ``config/before-replace.local``.
    (HOME, re.compile(r"(?<![\w-])(?<!\w/)[a-z][\w-]*\.(?:local|lan|internal|home\.arpa)\b(?!\(|\.\w)", re.I), None),
    # ``~/…`` is on whoever's computer the reader sits at, so that is for the model; and ``/mnt/c`` is
    # what every Windows computer calls its own disk.
    (HOME, re.compile(
        r"(?<![\w/:.])(?:/(?:home|Users|root|state|mnt(?!/[a-z]/)|srv|data)/[\w.-]+|[A-Z]:\\Users\\\w+)"), None),
)


def _found(pattern: re.Pattern[str], check: Check, text: str) -> Iterable[tuple[int, int]]:
    for m in pattern.finditer(text):
        span = m.span("s") if "s" in pattern.groupindex else m.span()
        if check is None or check(text[slice(*span)]):
            yield span


def find(text: str, said: Iterable[str] = ()) -> Optional[str]:
    """The category of the first thing in ``text`` that may not go out, unless
    exactly that was already said in the chat (``said``)."""
    text = _without_public(plain(text))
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
    text = _without_public(text)
    return [s for pattern, check in (*_CREDENTIALS, (_MASK_MORE, _is_real)) for s in _found(pattern, check, text)]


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
    bare = _without_public(text)
    spans = _credential_spans(text)
    for secret in {s for a in also if isinstance(a, str) and (s := plain(a).strip()) and _is_real(s)}:
        spans += [m.span() for m in re.finditer(re.escape(secret), bare)]
        spans += [m.span() for m in _again(secret).finditer(bare)]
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
