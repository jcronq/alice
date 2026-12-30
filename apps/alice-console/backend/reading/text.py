"""A page (Markdown) → what is said, sentence by sentence, with the silence before each.

Nothing is left out or summed up, and no model is asked: rules only, so the same page is always
the same sound. What makes no sense by ear is named instead: addresses, code, pictures.
"""
from __future__ import annotations

import re
from datetime import date

from .. import speakable as _sp

# Seconds of silence.
SENTENCE, ITEM, HEADING = 0.15, 0.35, 0.7
FIRST = 90                   # a first piece longer than this is cut at a comma: it is waited for
LONG = 280                   # the voice loses its breath (and its limit is 510 phonemes)
ROWS = 40                    # of one table
MOST = 150_000               # characters: about two and a half hours

Piece = "tuple[str, float]"  # (what is said, the silence before it)

_EXT = r"(?:py|js|mjs|ts|tsx|css|html?|json|jsonl|md|txt|ya?ml|toml|ini|cfg|conf|env|sh|log|csv|pdf|png|jpe?g|gif|svg|webp|mp[34]|m4[ab]|wav|zip|gz|service|onnx|bin|db|sql|rs|go|lock)"
_LINK = "the link on the page"
_BARE_LINK = re.compile(r"https?://|www\.|mailto:", re.I)
_TAG = re.compile(r"</?[a-zA-Z][^<>]*>")
_PATH = re.compile(r"(?<![\w/])(?:~|\.{1,2})?/[\w@.+-]+(?:/[\w@.+-]*)+|(?<![\w/])[\w@.+-]+/(?:[\w@.+-]+/)*[\w@+-]+\." + _EXT + r"\b")
_ISO = re.compile(r"\b(20\d\d|19\d\d)-(\d\d)-(\d\d)\b(?:T(\d\d:\d\d)\S*)?")
_SHORT = [(re.compile(p, re.I if p.islower() else 0), r) for p, r in (
    (r"\be\.\s?g\.,?", "for example"), (r"\bi\.\s?e\.,?", "that is"), (r"\betc\.(?=\s+[a-z(]|[,;)])", "and so on"),
    (r"\bvs\.?(?=\s)", "versus"), (r"\bapprox\.", "about"), (r"\bca\.\s(?=\d)", "about "), (r"\bincl\.", "including"),
    (r"\bw/o\b", "without"), (r"\bNo\.\s(?=\d)", "number "), (r"\b(Mr|Mrs|Ms|Dr|St|Prof)\.", r"\1"))]
_UNITS = {"ms": "milliseconds", "s": "seconds", "sec": "seconds", "min": "minutes", "h": "hours", "hrs": "hours", "kg": "kilograms", "g": "grams",
          "lb": "pounds", "lbs": "pounds", "km": "kilometers", "cm": "centimeters", "mm": "millimeters", "KB": "kilobytes",
          "kB": "kilobytes", "MB": "megabytes", "GB": "gigabytes", "TB": "terabytes", "GiB": "gigabytes", "MiB": "megabytes", "kHz": "kilohertz", "MHz": "megahertz",
          "GHz": "gigahertz", "Hz": "hertz", "kWh": "kilowatt hours", "kW": "kilowatts", "W": "watts", "V": "volts"}
_UNIT = re.compile(r"(?<![\w.])(\d[\d.,]*)\s?(" + "|".join(sorted(_UNITS, key=len, reverse=True)) + r")\b(?!['’/])")
_SIGNS = [(re.compile(p), r) for p, r in (
    (r"\s*(?:→|->|⇒|=>)\s*", " to "),
    (r"\s*(?:≥|>=)\s*(?=\d)", " at least "), (r"\s*(?:≤|<=)\s*(?=\d)", " at most "), (r"(?:(?<=\s)|^)<\s?(?=\d)", "less than "),
    (r"(?:(?<=\s)|^)>\s?(?=\d)", "more than "), (r"\s*(?:≠|!=)\s*", " is not "), (r"(?<=\s)={1,3}(?=\s)", "equals"),
    (r"(?<=\w)/(?=(?:day|week|month|year|hour|night|person)\b)", " per "), (r"(?<![\w&])#(?=\d+\b)", "number "), (r"§\s*(?=\d)", "section "), (r"(?<=\d)\s?–\s?(?=\d)", " to "),
    (r"(?:(?<=\s)|(?<=\()|^)[-−](?=\d)", "minus "), (r"\s+[—–]\s+|(?<=\w)—(?=\w)|\s--\s", ", "),
    (r"(?<=[A-Za-z]{3})\s?/\s?(?=[A-Za-z]{3})", " or "), (r"\s·\s|\s•\s", ", "), (r"(?<=\w)_(?=\w)", " "))]
_RANGE = re.compile(r"(?<![\w.-])(\d{1,3})-(\d{1,3})(?![\w-]|\.\d)")
_CELL = {"✅": "yes", "✔": "yes", "✔️": "yes", "✓": "yes", "x": "yes", "[x]": "yes", "❌": "no", "✗": "no", "✘": "no", "⏳": "in progress",
         "⬜": "not started", "☐": "not started", "[ ]": "not started", "⚠": "careful", "⚠️": "careful"}
_NOTHING = re.compile(r"[\s\-–—.·/]*|n/a", re.I)
_SPLIT = re.compile(r"([.!?…][\"'”’)\]]*)\s+(?=[\"'“‘(\[]*[A-Z0-9])")
_ITEM = re.compile(r"^(\s*)([-*+•]|\d{1,3}[.)])\s+(.*)$")
_HEAD = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
_FENCE = re.compile(r"^\s*(?:>\s?)*(`{3,}|~{3,})\s*(\w*)")
_RULE = re.compile(r"^\s{0,3}(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,})$")


def _file(path: str) -> str:
    """Of a path, its last part: "review dot js"."""
    name = path.rstrip("/").rpartition("/")[2].lstrip("~.") or "a folder"
    return re.sub(r"\.(?=\w)", " dot ", re.sub(r"[_-]+", " ", name))


def _code(s: str) -> str:
    s = s.strip()
    if _BARE_LINK.match(s):
        return _LINK
    if re.fullmatch(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})", s):
        return "a color"
    if _PATH.fullmatch(s):
        return _file(s)
    if len(s.split()) > 6 or re.search(r"\s--?\w|[|$;{}<>]|\w\(.|&&|\s=\s|\w=\S", s):
        return "some code on the page"
    return re.sub(r"\(\)$", "", s)


def _date(m: "re.Match[str]") -> str:
    try:
        d = date(int(m[1]), int(m[2]), int(m[3]))
    except ValueError:
        return m[0]
    return f"{d:%B} {d.day}, {d.year}" + (f", {m[4]}" if m[4] else "")


def inline(t: str) -> str:
    """One paragraph, cell or heading, for the ear."""
    kept: list[str] = []

    def keep(m: "re.Match[str]") -> str:                # so that no later rule sees inside it
        kept.append(_code(m[1] or m[2]))
        return f"\x00{len(kept) - 1}\x00"

    t = re.sub(r"``\s?(.+?)\s?``|`([^`]+)`", keep, t)
    t = re.sub(r"\\([!-/:-@\[-`{-~])", r"\1", t)
    t = re.sub(r"<(?:https?://|mailto:)[^>\s]+>", _LINK, t)
    t = re.sub(r"!\[([^\]]*)\]\((?:[^()]|\([^()]*\))*\)", lambda m: f" Picture: {m[1].strip()}. " if re.search(r"\w\s+\w", m[1]) else " ", t)
    t = re.sub(r"\[\^[^\]]+\]", "", t)
    t = re.sub(r"\[\[([^\]|]+)(?:\|([^\]]*))?\]\]", lambda m: m[2] or re.sub(r"[_-]+", " ", m[1].rpartition("/")[2]), t)
    t = re.sub(r"\[((?:[^\[\]]|\[[^\[\]]*\])*)\]\((?:[^()]|\([^()]*\))*\)", lambda m: _LINK if _BARE_LINK.match(m[1].strip()) else m[1], t)
    t = re.sub(r"\[([^\[\]]+)\]\[[^\]]*\]", r"\1", t)
    t = _TAG.sub(lambda m: ", " if m[0].lower().startswith("<br") else "" if re.match(r"</?(?:b|i|u|em|strong|code|a|span|sub|sup|kbd|mark|small|s|del)\b", m[0], re.I) else " ", t)
    t = _sp._LINK.sub(lambda m: m[0] if _PATH.fullmatch(m[0]) else _LINK, t)
    t = _PATH.sub(lambda m: _file(m[0]), t)
    t = re.sub(r"\x00(\d+)\x00", lambda m: kept[int(m[1])], t)
    t = _ISO.sub(_date, t)
    for pat, rep in _SHORT + _SIGNS:
        t = pat.sub(rep, t)
    t = _RANGE.sub(lambda m: f"{m[1]} to {m[2]}" if int(m[1]) < int(m[2]) else m[0], t)
    t = re.sub(r"(?<=\w)\.(?=" + _EXT + r"\b)", " dot ", t)
    t = _UNIT.sub(lambda m: f"{m[1]} {_UNITS[m[2]][:-1] if m[1] == '1' and _UNITS[m[2]].endswith('s') else _UNITS[m[2]]}", t)
    for pat, word in _sp._STATUS:
        if pat.match(t.strip()):
            t = f"{word}: {pat.sub('', t.strip(), count=1)}"
            break
    t = _sp.for_ears(_sp._words(t)).replace("in the chat", "on the page")
    return re.sub(r"(?:,\s*){2,}", ", ", t).strip(" ,;")


def _sentences(t: str, first: bool) -> list[str]:
    out: list[str] = []
    for s in _SPLIT.sub(r"\1\n", t).split("\n"):
        most = FIRST if first and not out else LONG
        while len(s) > most:                            # at the last pause that fits, else at a space
            at = max(s.rfind(c, 20, most) for c in (", ", "; ", ": "))
            if at < 0 and most == FIRST:
                most = LONG
                continue
            at = at if at > 0 else s.rfind(" ", 20, most)
            if at < 0:
                at = most - 1
            out.append(s[:at + 1].strip())
            s, most = s[at + 1:].strip(), LONG
        out.append(s)
    return [s for s in out if re.search(r"\w", s)]


def _cells(line: str) -> list[str]:
    line = re.sub(r"`[^`]*`", lambda m: m[0].replace("|", "\x01"), line.strip())
    line = re.sub(r"(?<!\\)\|$", "", line.removeprefix("|"))
    return [c.strip().replace("\\|", "|").replace("\x01", "|") for c in re.split(r"(?<!\\)\|", line)]


def _table(lines: list[str]) -> list[str]:
    """Each row is a sentence or a few. With two columns the names aren't needed."""
    rows = [_cells(ln) for ln in lines if not _sp._TABLE_SEP.match(ln)]
    if not rows:
        return []

    def say(cell: str) -> str:
        return _CELL.get(cell) or ("" if _NOTHING.fullmatch(cell) else inline(cell))

    head, body = [inline(c).rstrip(".:") for c in rows[0]], rows[1:]
    out = []
    if not body:
        return [_sp._end(", ".join(h for h in head if h))]
    if len(head) > 2 and len(body) > 1:
        out.append(f"A table with {len(body)} rows: {', '.join(h for h in head if h)}.")
    for row in body[:ROWS]:
        said = [say(c) for c in row]
        if not any(said):
            continue
        name = said[0]
        if re.fullmatch(r"\d+", name):
            name = f"{head[0] or 'Number'} {name}"
        rest = []
        for i, v in enumerate(said[1:], 1):
            h = head[i] if i < len(head) else ""
            if v:
                rest.append(v if len(head) <= 2 or not h or v.lower().startswith(h.lower()) else f"{h}: {v}")
        if len(rest) == 1 and name and len(head) <= 2:
            out.append(_sp._end(f"{name.rstrip('.:')}: {rest[0]}"))
        else:
            out.append(" ".join(_sp._end(x) for x in [name, *rest] if x))
    if len(body) > ROWS:
        out.append(f"And {len(body) - ROWS} more rows on the page.")
    return out


def pieces(md: str) -> "list[Piece]":
    """Everything that is said, in order."""
    return with_headings(md)[0]


def with_headings(md: str) -> "tuple[list[Piece], list[tuple[int, str]]]":
    """…and which of it is a heading: (number of the piece, how it reads on the page)."""
    md = (md or "").replace("\r\n", "\n")
    md = re.sub(r"\A---\n.*?\n---\s*?\n", "", md, flags=re.S)
    md = re.sub(r"<!--.*?-->|<(script|style)\b.*?</\1\s*>", "", md, flags=re.S | re.I)
    cut = len(md) > MOST
    lines = (md[:MOST].rpartition("\n")[0] or md[:MOST] if cut else md).split("\n")
    out: "list[Piece]" = []
    heads: list[tuple[int, str]] = []
    para: list[str] = []
    pause, codes = ITEM, 0

    def say(t: str, before: float, after: float = ITEM) -> None:
        nonlocal pause
        for n, s in enumerate(_sentences(_sp._end(t), not out)):
            out.append((s, 0.0 if not out else SENTENCE if n else max(pause, before)))
            pause = after

    def heading(raw: str) -> None:
        at, title = len(out), inline(raw)
        say(re.sub(r"^(\d{1,2})[.)]?\s+(?=\S)", r"Part \1: ", title), HEADING, HEADING)
        if len(out) > at:
            heads.append((at, title))

    def flush() -> None:
        if para:
            t = " ".join(para)
            para.clear()
            say(_sp._end(inline(t)), ITEM)

    i = 0
    while i < len(lines):
        ln = lines[i]
        i += 1
        if m := _FENCE.match(ln):
            flush()
            while i < len(lines) and not re.match(rf"^\s*(?:>\s?)*{m[1][0]}{{{len(m[1])},}}\s*$", lines[i]):
                i += 1
            i += 1
            codes += 1
            say("There is a diagram on the page." if m[2].lower() == "mermaid" else "There is some code here, on the page." if codes == 1 else "More code, on the page.", ITEM)
            continue
        ln = re.sub(r"^\s*(?:>\s?)+", "", ln)
        if not ln.strip():
            flush()
        elif m := _HEAD.match(ln):
            flush()
            heading(m[2])
        elif para and re.match(r"^\s{0,3}(=+|-{2,})\s*$", ln):        # underlined: a heading, too
            t = inline(" ".join(para))
            para.clear()
            say(t, HEADING, HEADING)
        elif _RULE.match(ln):
            flush()
            pause = HEADING
        elif "|" in ln and (ln.strip().startswith("|") or i < len(lines) and "|" in lines[i] and _sp._TABLE_SEP.match(lines[i])):
            flush()
            block = [ln]
            while i < len(lines) and "|" in lines[i]:
                block.append(re.sub(r"^\s*(?:>\s?)+", "", lines[i]))
                i += 1
            for row in _table(block):
                say(row, ITEM)
        elif re.match(r"^\s*\[[^\]]+\]:\s*\S+", ln):                   # where a link leads
            flush()
        elif m := _ITEM.match(ln):
            flush()
            t = m[3]
            if box := re.match(r"\[([ xX])\]\s+", t):
                t = f"{'Not done yet' if box[1] == ' ' else 'Done'}: {t[box.end():]}"
            para.append(f"Number {m[2][:-1]}: {t}" if m[2][0].isdigit() else t)
        elif m := re.match(r"^\s*\[!(\w+)\]\s*$", ln):                  # > [!NOTE]
            flush()
            para.append(f"{m[1].capitalize()}:")
        else:
            para.append(ln.strip())
    flush()
    if cut:
        out.append(("The page goes on, but this is as far as I read it out.", HEADING))
    return out, heads


def length_s(said: "list[Piece]") -> float:
    """About how long it takes, before it is made: rather too long than too short.
    Digits and capitals are few letters and many words."""
    return sum(before + 0.2 + len(s) / 17 + 0.16 * len(re.findall(r"\d", s)) + 0.12 * len(re.findall(r"(?<=[A-Z])[A-Z]", s)) for s, before in said)
