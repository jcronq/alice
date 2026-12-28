"""Summaries of the same session in numbers: length, headings, and which names,
numbers, dates and paths they share, lack or made up.

A count, no judgement: "683k" for 682,959 counts as made up, and a wrong
sentence out of true words does not. Speaking's own summary goes through the
same count, as the measure for the others.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable, Optional

_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
_MONTH = r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?"
_DATES = (
    (re.compile(r"\b\d{4}-(\d\d)-(\d\d)(?!\d)"), lambda m: (int(m[1]), int(m[2]))),
    (re.compile(rf"\b{_MONTH} (\d{{1,2}})(?:st|nd|rd|th)?\b(?!:)", re.I), lambda m: (_month(m[1]), int(m[2]))),
    (re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\.? {_MONTH}\b", re.I), lambda m: (_month(m[2]), int(m[1]))),
)
_EXT = r"\.(?:py|md|jsonl?|ya?ml|js|ts|tsx|css|html|sh|log|txt|png|jpg|mp[34]|wav|conf|toml|db)\b"
_PATH = re.compile(  # "chat/voice" is none
    r"(?<![\w/])(?:~|\.{1,2})?/(?:[\w.@+-]+/)*[\w.@+-]*[\w-]" rf"|(?<![\w/])(?:[\w@+-][\w.@+-]*/)*[\w-][\w.-]*?{_EXT}"
)
_ID = re.compile(r"#\d+|\b(?=[\w-]*\d)(?=[\w-]*[A-Za-z])[A-Za-z0-9][\w-]{2,}\b")
_NUMBER = re.compile(r"(?<![\w.,:/#-])\d[\d,]*(?:[.:]\d+)*(?![\w/-])")
_NAME = re.compile(r"(?<=[a-z0-9,;:)(\"'’] )(?:[A-Z][\w'’]*[a-z][\w'’-]*|[A-Z]{2,})\b")
_LISTED = re.compile(r"^\s*(?:[-*]\s*)?(?:\*\*)?\d+[.)]\s", re.M)
#: A line that is only a title has words in capitals that are no names.
_TITLE = re.compile(r"^\s*(?:#+ .*|\*\*[^*\n]{1,60}\*\*:?|\d+\. [^.\n]{1,60})\s*$", re.M)
_WORD = re.compile(r"[\w-]+")
_NOT_NAMES = {"i", "i'm", "i've", "i'll", "i'd", "he", "she", "the", "none", "and", "not"}
_FILES = re.compile(r"\n*<(read-files|modified-files)>\n(.*?)\n</\1>", re.S)
KINDS = ("dates", "paths", "ids", "numbers", "names")


def _month(name: str) -> int:
    return _MONTHS.index(name[:3].lower()) + 1


def _path(p: str) -> str:
    return re.sub(r"^(?:~|/home/[^/]+)/", "", p).strip("/").lower()


def _name(n: str) -> str:
    return re.sub(r"['’]s?$", "", n.lower())


def split_files(summary: str) -> tuple[str, dict[str, int]]:
    """pi puts the files that were read and changed behind its own summary."""
    files = {m[1]: len(m[2].splitlines()) for m in _FILES.finditer(summary)}
    return _FILES.sub("", summary).strip(), files


def specifics(text: str) -> dict[str, set[str]]:
    """What can be looked up elsewhere, by kind and in one spelling."""
    found: dict[str, set[str]] = {k: set() for k in KINDS}
    text = _LISTED.sub("\n", _TITLE.sub("", text))
    for pattern, read in _DATES:
        for m in pattern.finditer(text):
            month, day = read(m)
            found["dates"].add(f"{month:02d}-{day:02d}")
        text = pattern.sub(" ", text)
    for kind, pattern, plain in (
        ("paths", _PATH, _path),
        ("ids", _ID, str.lower),
        ("numbers", _NUMBER, lambda n: n.replace(",", "")),
        ("names", _NAME, _name),
    ):
        found[kind] = {plain(m) for m in pattern.findall(text)}
        if kind != "names":
            text = pattern.sub(" ", text)
    found["names"] -= _NOT_NAMES
    found["numbers"] = {n for n in found["numbers"] if len(n) > 1}
    return found


class Text:
    """A long text to look specifics up in."""

    def __init__(self, text: str) -> None:
        self._dates = {f"{m:02d}-{d:02d}" for p, read in _DATES for m, d in map(read, p.finditer(text))}
        self._lower = text.lower()
        plain = re.sub(r"(?<=\d),(?=\d{3})", "", self._lower)
        self._words = set(_WORD.findall(plain)) | set(re.findall(r"\d+(?:[.:]\d+)+", plain))
        self._words |= {part for w in self._words if "-" in w or "_" in w for part in re.split("[-_]", w)}

    def has(self, kind: str, item: str) -> bool:
        if kind == "dates":
            return item in self._dates
        if kind == "paths" or item.startswith("#"):
            return re.search(re.escape(item) + r"(?!\w)", self._lower) is not None
        return item in self._words or (kind == "names" and "'" in item and item in self._lower)


def missing(found: dict[str, set[str]], other: Text) -> dict[str, list[str]]:
    return {k: sorted(i for i in items if not other.has(k, i)) for k, items in found.items()}


def asked_headings(prompt: str) -> list[str]:
    """The sections ``speaking.compact`` asks for: its numbered lines."""
    return re.findall(r"^\d+\. (.+?) — ", prompt, re.M)


def _plain(line: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", line.lower().replace("’", "").replace("'", "")).strip()


def has_heading(summary: str, heading: str) -> bool:
    """At the start of a line, whatever is around it."""
    wanted = _plain(heading)
    return any(re.sub(r"^\d+ ", "", _plain(line)).startswith(wanted) for line in summary.splitlines())


def _count(lists: dict[str, list[str]]) -> int:
    return sum(map(len, lists.values()))


def measure(
    summary: str, *, headings: Iterable[str], source: Text, system: Text, real: Optional[str] = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The numbers of one summary, and the words behind them. The second part
    is private like the summary."""
    body, files = split_files(summary)
    headings = list(headings)
    found = specifics(body)
    unknown = missing(found, source)
    numbers: dict[str, Any] = {
        "characters": len(body),
        "words": len(body.split()),
        "headings": f"{sum(has_heading(body, h) for h in headings)}/{len(headings)}",
        "files_listed": files,
        "specifics": {k: len(v) for k, v in found.items()},
        "not_in_session": {k: len(v) for k, v in unknown.items()},
        # Known from the system prompt, not from the talk.
        "of_them_in_system_prompt": _count(unknown) - _count(
            {k: [i for i in v if not system.has(k, i)] for k, v in unknown.items()}
        ),
    }
    words: dict[str, Any] = {"not_in_session": unknown}
    if real is not None:
        theirs = specifics(real)
        lost, added = missing(theirs, Text(body)), missing(found, Text(real))
        total, mine = sum(map(len, theirs.values())), sum(map(len, found.values()))
        numbers["real_ones_here"] = f"{total - _count(lost)}/{total}"
        numbers["own_ones_in_real"] = f"{mine - _count(added)}/{mine}"
        words |= {"only_in_real": lost, "only_here": added}
    return numbers, words


# -- questions ----------------------------------------------------------------


def _squeeze(text: str) -> str:
    return " ".join(_WORD.findall(text.lower().replace(",", "")))


def read_questions(reply: str, source: str, limit: int) -> list[dict[str, str]]:
    """The usable ones: the answer is in the session and not in the question."""
    out = []
    known = f" {_squeeze(source)} "
    for line in reply.splitlines():
        try:
            row = json.loads(line.strip().rstrip(","))
            question, answer = str(row["question"]), str(row["answer"])
        except (ValueError, KeyError, TypeError):
            continue
        key = _squeeze(answer)
        if key and f" {key} " in known and key not in _squeeze(question):
            out.append({"kind": str(row.get("kind") or ""), "question": question, "answer": answer})
    return out[:limit]


def read_answers(reply: str, questions: list[dict[str, str]]) -> list[dict[str, str]]:
    """``right`` when all words of the wanted answer are there; ``other`` may
    still be right in other words."""
    given = {int(n): text.strip() for n, text in re.findall(r"^\W*(\d+)\W*[.:)]\W*(.+)$", reply, re.M)}
    out = []
    for n, q in enumerate(questions, 1):
        text = given.get(n, "")
        said = set(_squeeze(text).split())
        if text and set(_squeeze(q["answer"]).split()) <= said:
            verdict = "right"
        else:
            verdict = "unknown" if not text or "unknown" in said else "other"
        out.append({"answer": text, "verdict": verdict})
    return out
