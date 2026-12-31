"""The net for passwords, keys and tokens in what people write to Alice.

A secret belongs on the console's Secrets page. One that comes in a chat all the
same is cut out before anything writes the message down, and is kept nowhere:
:data:`MARK` stands in its place, and :func:`note` tells Alice what to say. See
``docs/components/secrets.md``.

It goes by known key formats and by plain wording ("password: X", "the password
is X"). A wrong cut damages an ordinary message, so when in doubt the text stays.

Nothing in here logs or raises a piece of the text. Stdlib only: the daemon and
the status site import it, the console loads the file by its path.
"""

from __future__ import annotations

import logging
import os
import re
from bisect import bisect_right
from pathlib import Path
from typing import Any, Iterator, NamedTuple, Optional

log = logging.getLogger(__name__)

MARK = "[secret removed]"
#: The switch: a file of this name in ``inner/status-server`` of the mind (next to
#: ``console-url``), holding "off". Read on every use, so no restart is needed.
SWITCH = "secret-net"
#: Text files up to this size are looked through.
MAX_FILE = 512 * 1024


class Cut(NamedTuple):
    text: str
    #: What was cut, as ``(start, end)`` in the text as it was.
    spans: list[tuple[int, int]]


# -- known formats ----------------------------------------------------------

_KEYS = [re.compile(p) for p in (
    r"(?<![A-Za-z0-9])gh[opusr]_[A-Za-z0-9][A-Za-z0-9_.-]{28,}[A-Za-z0-9]",  # GitHub
    r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{40,}",
    r"(?<![A-Za-z0-9_-])sk-ant-[A-Za-z0-9_-]{20,}",  # Anthropic
    r"(?<![A-Za-z0-9_-])sk-(?:proj|svcacct|admin|None)-[A-Za-z0-9_-]{20,}",  # OpenAI
    r"(?<![A-Za-z0-9_-])sk-(?:or-v1-)?[A-Za-z0-9]{32,}(?![A-Za-z0-9])",
    r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])",  # AWS
    r"(?<![A-Za-z0-9])xox[abeoprs](?:\.xox[bp])?-(?=[A-Za-z-]*\d)[A-Za-z0-9-]{16,}",  # Slack
    r"(?<![A-Za-z0-9])xapp-\d-[A-Za-z0-9-]{20,}",
    r"(?<=hooks\.slack\.com/services/)T[A-Z0-9]{6,}/B[A-Z0-9]{6,}/[A-Za-z0-9]{16,}",
    r"(?<![A-Za-z0-9_-])AIza[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])",  # Google
    r"(?<![A-Za-z0-9_-])GOCSPX-[A-Za-z0-9_-]{20,}",
    r"(?<![A-Za-z0-9_-])ya29\.[A-Za-z0-9_.-]{30,}",
    r"(?<![A-Za-z0-9/])1//0[A-Za-z0-9_-]{30,}",
)]
_AWS_ID = _KEYS[5]
_AWS_SECRET = re.compile(r"(?<![A-Za-z0-9/+=])(?=[^\s]*[a-z])(?=[^\s]*[A-Z])(?=[^\s]*\d)[A-Za-z0-9/+]{40}(?![A-Za-z0-9/+=])")
_JWT = re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{16,}")
# A whole block, or one whose end is missing: then as far as it looks like one.
_PEM = re.compile(
    r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----"
    r"(?:(?:(?!-----BEGIN)[\s\S]){40,20000}?-----END [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----"
    r"|(?:(?:\s|\\n)*[A-Za-z0-9+/=]{24,})+(?:\s*[A-Za-z0-9+/=]+\s*\Z)?)"
)
_URL = re.compile(r"\b[a-z][a-z0-9+.-]{1,20}://[^\s<>\"'`]+", re.I)
_URL_LOGIN = re.compile(r"\b[a-z][a-z0-9+.-]{1,20}://[^\s/:@<>\"'`]*:([^\s/@<>\"'`]{3,})@", re.I)
_BEARER = re.compile(r"\b(?:bearer|basic)\s+(?=[A-Za-z._~+/=-]*\d)([A-Za-z0-9._~+/=-]{20,})", re.I)
#: Somebody's example, not a key.
_EXAMPLE = re.compile(r"example|your|redacted|placeholder|x{5,}|\.{3}|1234567890?abcdef|abcdefgh", re.I)


def _made_up(key: str) -> bool:
    return bool(_EXAMPLE.search(key)) or len(set(key[-24:])) < 8


# -- wording ----------------------------------------------------------------

_PASSWORD = r"pass[ -]?(?:word|phrase)|passwd|pwd|pw|pass[ -]?code|psk"
_PIN = r"(?<!gpio )(?<!gpio-)(?<!gpio_)pin(?:[ -]?(?:code|number))?|puk|(?:alarm|door|gate|garage|entry|safe|lock|security|cabin|keypad)[ -]?code"
_KEY = (
    r"(?:(?:secret|private|api|app|access|auth|account|license|licence|encryption|signing|deploy|master|bot|client|"
    r"session|refresh|bearer|personal)[ _-]?){1,3}(?:key|token|secret)|apikey|token|secret"
)
#: Something in front of it, as in DB_PASSWORD or "wifi-password".
_HEAD = r"(?<![A-Za-z0-9])(?:[A-Za-z0-9]{1,30}[_-]){0,5}"
_LABEL = re.compile(
    rf"{_HEAD}(?:(?P<password>{_PASSWORD})|(?P<pin>{_PIN})|(?P<key>{_KEY}))(?![A-Za-z0-9])", re.I
)
#: What stands between the name of it and the value. ``for the router`` may come first.
_LINK = re.compile(
    r"(?:_[A-Za-z0-9_]{1,20})?[\"'*`]{0,3}"
    r"(?P<about>[ \t]+(?:for|of|to|on|at|in)[ \t]+[^\n.,;:=?!\"]{1,60}?|[ \t]*\([^()\n]{1,60}\)|)"
    r"(?:(?P<sign>[ \t]*(?::=|=>|->|→|[:=：])[*_]{0,2}[ \t]*(?:\r?\n[ \t]*)?|[ \t]+[-–—][ \t]+)"
    r"|(?P<verb>(?:[ \t]+(?:is|was|will[ \t]be|=)|['’]s)(?:[ \t]+(?:now|still|currently|just|simply|actually|again))?[ \t]*:?[ \t]+))",
    re.I,
)
#: "change the password to X"
_TO = re.compile(r"(?:[ \t]+(?:for|of|on)[ \t]+[^\n.,;:=?!\"]{1,60}?)?[ \t]+to:?[ \t]+")
_CHANGED = re.compile(r"\b(?:set|sets|change|changed|changing|update|updated|reset|switched|make|made)\b[^\n.;:!?]{0,40}$", re.I)
#: "use password X", "psk X", "X is the wifi password": only for what can't be a word.
_NEXT = re.compile(r"[ \t]+(?=[^\s]*[a-z])(?=[^\s]*\d)(?=[^\s]*(?:[A-Z]|[^\sA-Za-z\d.,;:)]))(?=\S{8})(?![A-Z]{2,}-?\d)(?!\S*[\"(])")
_DIGITS = re.compile(r"(?<![A-Za-z0-9])(?:passcode|puk|pin code)[ \t]+(\d{4,8})(?![\w.-])", re.I)
#: "password hunter2" and nothing else on the line.
_ALONE = re.compile(rf"^[ \t]*(?:[\w'-]+[ \t]+)?(?:{_PASSWORD})[ \t]+(?=\S*[a-z])(?=\S*\d)(\S{{6,64}})[ \t]*\r?$", re.I | re.M)
_BEFORE = re.compile(
    rf"(?<!\S)(?=\S*\d)(?=\S*[A-Za-z])(\S{{6,64}})[ \t]+is[ \t]+(?:the|our|my|your)[ \t]+(?:[\w'-]+[ \t]+){{0,3}}?"
    rf"(?:{_PASSWORD})(?![A-Za-z0-9])(?![ \t]+[a-z])", re.I
)
_LOGIN = re.compile(r"\b(?:user(?:[ _-]?name)?|login|e-?mail|account|usr)[ \t]*[:=][^\n]{1,80}?[\s,;/|]+pass(?P<sign>[ \t]*[:=][ \t]*)", re.I)
_QUOTED = re.compile(r"\"([^\"\n]{1,200})\"|“([^”\n]{1,200})”|„([^“”\n]{1,200})[“”]|`([^`\n]{1,200})`|'([^'\n]{1,200})'(?![A-Za-z])|‘([^’\n]{1,200})’(?![A-Za-z])")
_WORD = re.compile(r"\S{1,4096}")
#: "correct horse battery staple", up to the end of the line.
_PHRASE = re.compile(r"[A-Za-z]{2,14}(?:[ -][A-Za-z]{2,14}){2,24}(?=[ \t]*[.!]?[ \t]*(?:\r?\n|$))")

#: What a sentence about a password goes on with. None of these is one.
_TALK = frozenset("""
a about above absent across after again against all almost already alright also always am an and annoying another any
anything anywhere apparently are as asked at available awful back bad banned based be because been before behind being
below best better between beyond blank blocked both bogus box broken but by bypassed called can cancelled cant case
cause changed changeme characters chars clear clearly close code common complete completely complex compromised confusing
correct could coming crap crazy critical current currently cut data date days dead default definitely desktop did
different digits disabled do docs does doing done dont down dumb due each easy either else email empty encrypted enough
entirely error even ever every everyone everything everywhere exactly expired expiring exposed extra extremely failing
false famous fine first five for forever forgot forgotten found four free from full fun funny garbage generated generic
getting give given global going gone good got great guest had handled hard has hashed have he her here hers hidden his
hopeless how however huge i if illegal important in incorrect indeed inside insane into invalid is isnt it its itself
just kept key keychain kind known lame last later least left legit less let letters like likely line linked list literally
live local locked long longer lost lots low lowercase made mandatory manual many matching may maybe me mandatory
meaningless mine missing mixed more most much must my name necessary need needed needs never new next nice no nobody
nonsense none nope nor not nothing now null numbers obvious obviously odd off ok okay old on once one only open optional
or other ours out outdated over page part partly perfect perhaps phone pinned plain please pointless possibly prefilled
present pretty private probably prompt proper public put quite random rather ready really recent recorded refused
rejected remembered required reset revoked ridiculous right rotated safe same saved secret secure secured see seems
sent separate set seven shared she short should shown silly similar simple six slow so some somebody someone something
somewhere soon sorry spelled standard static still stolen stored string strong stupid such super supposed sure
symbols synced taken taped temporary ten terrible that the their theirs them then there these they thing this those
three through till tiny to today together tomorrow tonight too true trivial try two type unable unchanged under unique
unknown unless unlikely unset unsafe until up updated uppercase us use used useless user valid value very via visible
want was way we weak weird well were what whatever when where whether which while who whole whose why will with within
without wont word words worked working works worse worst would written wrong yeah yep yes yesterday yet you your yours
bitwarden dashlane facebook gmail github google icloud keepass keepassxc lastpass netflix onepassword 1password signal
apple amazon paypal account address app browser button device entry field file form generator hash hint login logout
manager link message notes number policy prompt question reminder request rules screen section settings sheet sticker
table text tool update vault website shorter easier harder simpler nicer safer stronger weaker newer older column property parameter argument variable input output object boolean integer
""".split())
_TALK_END = re.compile(r"(?:ed|ing|able|ible|ful|less|ous|ive|ly|ical|ant|ent|ory|ier|iest)$")

_NOT_ONE = re.compile(
    r"""
    [*•.·xX?_#\-–—…]+                                   # ***** xxxx ____ -----
    | [<{(\[$%].* | .*\$\{.* | .*\{\{.*                   # <password> ${X} {{ x }} $X
    | [A-Za-z_][\w.]*[(\[].*                             # getpass() os.environ["X"]
    | (?:~|\.{1,2})?/.* | [A-Za-z]:\\.*                  # paths
    | [\w.+-]+@[\w-]+(?:\.[\w-]+)+                       # mail addresses
    | [A-Za-z][\w+.-]*://.* | (?:www\.)?[\w-]+(?:\.[\w-]+)*\.(?:com|org|net|io|dev|local|gov|edu)(?:/.*)?
    | [\w-]+(?:\.[\w-]+)*\.(?:txt|md|py|js|ts|sh|json|jsonl|ya?ml|toml|ini|cfg|conf|env|pdf|docx?|xlsx?|csv|pem|key|crt|png|jpe?g|heic|html?|log|zip|kdbx?)
    | [A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+                      # SOME_VARIABLE_2
    | [a-z]+(?:[_.][a-z]+)+                              # some_name, cfg.password
    | \d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}(?:T.*)? | \d{1,2}:\d{2}(?::\d{2})?(?:[ap]m)?   # dates, times
    | v?\d+(?:\.\d+)+[\w.+-]* | v\d+\w*                  # versions
    | [~≥≤<>]?\d+(?:[-–]\d+)?[+%°kKmMgG]? | [$€£]\d.*    # numbers (a PIN is looked at before this)
    | \d+(?:st|nd|rd|th|s|x|ms|h|hrs?|[kmgt]i?b)
    | \d+-?(?:characters?|chars?|digits?|letters?|words?|bytes?|bits?|times|years?|months?|weeks?|days?|hours?|minutes?|mins?|seconds?|secs?)
    | \+\d[\d-]{6,}                                      # phone numbers
    | [A-Za-z]+['’](?:s|t|re|ll|ve|d|m)
    """,
    re.X,
)
_SLUG = re.compile(r"[a-z]+(?:[-_.:/]?(?:[a-z]+|\d{1,4}))*")  # gpt-4-turbo, github-token-2


def _plain(value: str, *, ends: bool) -> bool:
    """Is a value made of letters only a password? ``ends``: nothing comes after it."""
    parts = re.split(r"[-–']", value.lower())
    if len(value) < 4 or (not ends and len(parts) < 4):
        return False
    if any(p in _TALK for p in parts):
        return False
    return len(parts) > 3 or not _TALK_END.search(value.lower())


def _is_value(value: str, kind: str, *, ends: bool, quoted: bool, prose: bool) -> bool:
    if MARK[:7] in value or "[REDACTED" in value or "￼" in value or _made_up_value(value):
        return False
    if kind == "pin":
        return bool(re.fullmatch(r"\d{4,8}[#*]?", value))
    if kind == "password" and re.fullmatch(r"\d{4,20}", value):
        return ends and not re.fullmatch(r"(?:19|20)\d\d", value)
    if _NOT_ONE.fullmatch(value) or re.sub(r"['’]s$", "", value.lower()) in _TALK:
        return False
    if kind == "key":
        return (
            len(value) >= 12 and re.search(r"\d", value) is not None and re.search(r"[A-Za-z]", value) is not None
            and not re.search(r"\s", value) and not _SLUG.fullmatch(value)
        )
    if re.search(r"\s", value):  # in quotes
        words = re.findall(r"[a-z0-9]+", value.lower())
        return prose and len(words) > 2 and not any(w in _TALK for w in words)
    if re.fullmatch(r"[^\W\d_]+(?:[-–'][^\W\d_]+)*", value):
        if re.search(r"[a-z][A-Z]", value) and value.lower() not in _TALK and len(value) > 7:
            return prose
        return prose and _plain(value, ends=ends or quoted)
    return len(value) >= 4 and sum(c.isalnum() for c in value) >= 3


def _made_up_value(value: str) -> bool:
    return bool(re.search(r"\byour|example|placeholder|redacted|x{5,}|\*{3}", value, re.I))


def _value(text: str, at: int, kind: str, prose: bool, *, sure: bool) -> Optional[tuple[int, int]]:
    """Where the value is that begins at ``at``, if there is one. ``sure``: after
    a sign or "is". Else only what can't be a word of a sentence counts."""
    if m := _QUOTED.match(text, at):
        inner = next(i for i in range(1, 7) if m[i] is not None)
        return m.span(inner) if _is_value(m[inner], kind, ends=True, quoted=True, prose=prose) else None
    m = _WORD.match(text, at)
    if m is None:
        return None
    if kind == "password" and sure and prose and (p := _PHRASE.match(text, at)):
        words = re.split(r"[ -]", p[0].lower().removeprefix("correct "))
        if not any(w in _TALK for w in words):
            return p.span()
    raw = m[0]
    # What closes the sentence, the bracket or the line of code isn't part of it.
    value = raw.rstrip(".,;:)]}>\"'”’*`") if kind != "key" else re.split(r"[\"'`,;)\]}]", raw)[0].rstrip(".:*")
    value = value.rstrip("?") if value.rstrip("?!").isalpha() else value
    if not value:
        return None
    bare = value.rstrip("!") if value.rstrip("!").isalpha() else value
    after = text[at + len(value):]
    ends = re.match(
        r"[ \t]*(?:[.,;)!\"'*]|\r?\n|$|(?:all|in)[ \t](?:lower|upper|caps|one)|no spaces|one word|with an? |lower ?case|capital)",
        after, re.I,
    ) is not None
    if not sure and bare.isalpha():
        return None
    if re.match(r"\d", value) and re.match(r"[ \t]*-?(?:characters?|chars?|digits?|letters|words|days?|weeks?|months?|years?|times|bytes|bits)\b", after, re.I):
        return None
    if not _is_value(bare, kind, ends=ends, quoted=False, prose=prose):
        return None
    return at, at + len(value)


def _in(spans: list[tuple[int, int]], at: int) -> bool:
    i = bisect_right(spans, (at, float("inf"))) - 1
    return i >= 0 and at < spans[i][1]


def _by_wording(text: str, prose: bool) -> Iterator[tuple[int, int]]:
    links = [m.span() for m in _URL.finditer(text)]
    for m in _LABEL.finditer(text):
        if _in(links, m.start()):
            continue
        kind = m.lastgroup or ""
        link = _LINK.match(text, m.end())
        if link:
            found = _value(text, link.end(), kind, prose, sure=not link["about"].lstrip().startswith("in "))
            if found:
                yield found
                continue
        to = _TO.match(text, m.end())
        if to and _CHANGED.search(text[max(0, m.start() - 60):m.start()]):
            if found := _value(text, to.end(), kind, prose, sure=False):
                yield found
        if kind == "password" and (after := _NEXT.match(text, m.end())):
            if found := _value(text, after.end(), kind, prose, sure=False):
                yield found
    for m in _DIGITS.finditer(text):
        yield m.span(1)
    for m in (*_BEFORE.finditer(text), *_ALONE.finditer(text)):
        if _is_value(m[1].strip("\"'`*"), "password", ends=True, quoted=False, prose=prose):
            yield m.span(1)
    for m in _LOGIN.finditer(text):
        if found := _value(text, m.end(), "password", prose, sure=False):
            yield found
    for m in _BEARER.finditer(text):
        if not _made_up(m[1]):
            yield m.span(1)


def _by_format(text: str) -> Iterator[tuple[int, int]]:
    for p in _KEYS:
        for m in p.finditer(text):
            if not _made_up(m[0]):
                yield m.span()
    if any(not _made_up(m[0]) for m in _AWS_ID.finditer(text)):
        yield from (m.span() for m in _AWS_SECRET.finditer(text))
    for m in _PEM.finditer(text):
        yield m.span()
    # A link to sign in or to unsubscribe often carries one, and has to stay a link.
    links = [m.span() for m in _URL.finditer(text)]
    for m in _JWT.finditer(text):
        if not _in(links, m.start()):
            yield m.span()
    for m in _URL_LOGIN.finditer(text):
        if not _NOT_ONE.fullmatch(m[1]) and not _made_up_value(m[1]) and m[1].lower() not in (
            "pass", "password", "passwd", "pwd", "secret", "token",
        ):
            yield m.span(1)


def cut(text: str, *, prose: bool = True) -> Cut:
    """``text`` without the secrets in it. ``prose=False``: a file, where a plain
    word after "password" is more likely a program or a story than a password."""
    spans: list[tuple[int, int]] = []
    for s, e in sorted({*_by_format(text), *_by_wording(text, prose)}):
        if spans and s <= spans[-1][1]:
            spans[-1] = (spans[-1][0], max(e, spans[-1][1]))
        else:
            spans.append((s, e))
    out, at = [], 0
    for s, e in spans:
        out += [text[at:s], MARK]
        at = e
    return Cut("".join([*out, text[at:]]), spans)


# -- what the callers need --------------------------------------------------


def enabled(folder: Path) -> bool:
    """On, unless the owner has switched it off in ``folder``."""
    try:
        return (Path(folder) / SWITCH).read_text(encoding="utf-8").strip().lower() not in ("off", "false", "no", "0")
    except (OSError, UnicodeDecodeError):
        return True


def clean(value: Any) -> Any:
    """Every text in ``value`` (a text, a list, a dict) cut. When the net itself
    fails, ``value`` comes back as it is: a message must always arrive."""
    try:
        return _clean(value)
    except Exception as exc:  # noqa: BLE001
        log.error("secret net failed, a message went through unchecked: %s", type(exc).__name__)
        return value


def _clean(value: Any) -> Any:
    if isinstance(value, str):
        return cut(value).text
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return {k: _clean(v) for k, v in value.items()} if isinstance(value, dict) else value


def clean_file(path: Path) -> bool:
    """Cut the secrets out of a text file, where it stands. True when there were
    any. Never raises; anything but a text file of a sensible size is left alone."""
    try:
        path = Path(path)
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_FILE:
            return False
        text = path.read_bytes().decode("utf-8")
        if "\0" in text:
            return False
        found = cut(text, prose=False)
        if found.spans:
            overwrite(path, found.text)
        return bool(found.spans)
    except UnicodeDecodeError:
        return False
    except Exception as exc:  # noqa: BLE001
        log.error("secret net failed on an attachment: %s", type(exc).__name__)
        return False


def overwrite(path: Path, text: str) -> None:
    """In place, so that the old content isn't left in a file nobody lists."""
    data = text.encode("utf-8")
    with path.open("r+b") as f:
        f.write(data.ljust(path.stat().st_size, b"\0"))
        f.flush()
        os.fsync(f.fileno())
        f.truncate(len(data))


def secrets_page() -> bool:
    """Does this install have the page? The app of an owner's install doesn't (sandbox/docker-compose.app.yml says so)."""
    return os.environ.get("ALICE_SECRETS_PAGE", "").strip().lower() != "off"


def note(name: str, *, owner: str = "", group: bool = False) -> str:
    """For Alice, with a message something was cut out of. ``owner``: the owner's
    name when ``name`` is somebody else, who doesn't have the Secrets page."""
    text = (
        f"(Something that looked like a password or key was cut out of this before it was written down: \"{MARK}\". "
        "You don't have it and can't get it back; it isn't kept anywhere. "
    )
    if not secrets_page():
        text += (
            f"Say so to {name}. There is no safe place yet to give you a password or key, so don't ask for it again. "
            f"Only the sign-in or key for your AI model has one: {owner or name} enters it in the app, under their "
            "picture, then Credentials."
        )
    elif owner:
        text += (
            f"Say so to {name}. {name} can't enter it either: only {owner} has the Secrets page in the console, so "
            f"{owner} has to put it in there."
        )
    else:
        text += f"Tell {name} to enter it in the console instead: their picture, then Secrets (/#secrets)."
    if group:
        text += " Everybody in the group has seen it, so it has to be changed first."
    return text + " It is still in the chat on their own device. If it was nothing secret, ask for it in other words.)"
