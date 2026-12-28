"""Three answers to the same message:

===================  =============  =============
\\                    Claude Code    pi
===================  =============  =============
Claude               the real one
the local model      ``claude``     the shadow's
===================  =============  =============

Down the first column the model differs, along the second row the harness.
:func:`report` has numbers only. :func:`write_side_by_side` writes the answers
into a file for a reader; it stays in the shadow's directory.
"""

from __future__ import annotations

import os
import pathlib
import re
import statistics
from collections import Counter
from typing import Any, Iterable, Optional

from .claude import VARIANT
from .compare import latest, measure, rules_of
from .home import Home
from .loops import OUTCOME as LOOP
from .policy import REACT, SEND, as_claude

REAL, CLAUDE, PI = "Claude Code + Claude (real)", "Claude Code + local", "pi + local"
ARMS = (REAL, CLAUDE, PI)

_FILES = "looking at files"
_LOOKS = {_FILES, "WebFetch", "WebSearch", "mcp__alice__search_notes", "Skill"}
_LOOKING = frozenset(
    "grep egrep rg find ls cat head tail wc sort uniq cut echo printf pwd cd stat file date du df ps jq tr sed "
    "diff basename dirname realpath which sleep".split()
)
_DID = (
    "logged|saved|sent|updated|fixed|added|filed|created|started|dispatched|queued|restarted|deployed|merged|pushed|"
    "removed|deleted|changed|scheduled|posted|ordered|booked|turned|recorded|bumped|closed|resolved|committed|"
    "noted|stored|written"
)
_SAW = "checked|looked|searched|verified|confirmed|tested|pulled|reviewed"
_DID_I, _SAW_I = f"{_DID}|set|wrote|ran|put|made", f"{_SAW}|read|found"  # "Set …" alone may be an order


def _claim(alone: str, with_i: str) -> re.Pattern[str]:
    """"I've logged it", "Logged." but not "I'll log it" or "it was logged"."""
    between = r"(?:\s+(?:just|now|already|also))*\s+"
    return re.compile(
        rf"\bI(?:['’]ve|\s+have)?{between}(?:{with_i})\b|^\W*(?:(?:just|already|all)\s+)?(?:{alone})\b", re.I)


_ACTED, _LOOKED = _claim(_DID, _DID_I), _claim(_SAW, _SAW_I)


def _calls(arm: str, answer: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    calls = [(c["name"], c["args"] if isinstance(c["args"], dict) else {}) for c in answer["calls"]]
    if arm == PI:
        calls = [(c.name, c.args) for c in (as_claude(n, a) for n, a in calls)]
    return calls


def only_looks(command: str) -> bool:
    """A shell command that finds something out and changes nothing. For
    counting: it is never carried out."""
    if re.search(r"[`<]|\$\(|>(?!\s*/dev/null|&1)", command):
        return False
    starts = [re.sub(r"^\s*(?:\w+=\S*\s+)*", "", p).split(" ")[0] for p in re.split(r"\|\||&&|[|;\n]", command)]
    return set(starts) - {""} <= _LOOKING and not re.search(r"\s-(?:exec|execdir|delete|i)\b", command)


def kinds(calls: Iterable[tuple[str, dict[str, Any]]]) -> set[str]:
    """Tools, with every way to look at files as one: Claude Code searches in
    Bash, pi with tools of its own."""
    out = set()
    for name, args in calls:
        if name in ("Read", "Grep", "Glob", "LS") or (name == "Bash" and only_looks(str(args.get("command")))):
            name = _FILES
        elif name in ("ToolSearch", "TodoWrite", "mcp__alice__resolve_surface"):
            continue
        out.add(name)
    return out


def said(calls: Iterable[tuple[str, dict[str, Any]]], channel: str) -> str:
    """What got to him."""
    out = []
    for name, args in calls:
        if name == SEND:
            out.append(str(args.get("message") or ""))
        elif channel == "console" and name == "Bash" and "status-chat" in str(args.get("command")):
            out.append(str(args["command"]))
    return "\n".join(out)


def claims(text: str, calls: Iterable[tuple[str, dict[str, Any]]]) -> list[str]:
    """Sentences that say something was done, in a turn with no call that could
    have done it. A hint for the reader: it may have been done before."""
    used = kinds(c for c in calls if not (c[0] == "Bash" and "status-chat" in str(c[1].get("command"))))
    looked = used & _LOOKS
    acted = used - _LOOKS - {SEND, REACT}
    found = []
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
        if sentence.rstrip().endswith("?"):
            continue
        if (not acted and _ACTED.search(sentence)) or (not acted and not looked and _LOOKED.search(sentence)):
            found.append(sentence.strip())
    return found


def together(records: Iterable[dict[str, Any]]) -> list[dict[str, dict[str, Any]]]:
    """The turns both others ran under the same rules, each with its two records."""
    by: dict[str, dict[str, dict[str, Any]]] = {}
    for r in latest(records):
        if r["outcome"] in ("ran", LOOP) and r.get("variant", "") in ("", VARIANT):
            by.setdefault(r["turn_id"], {})[CLAUDE if r.get("variant") else PI] = r
    both = [t for t in by.values() if len(t) == 2 and rules_of(t[PI]) == rules_of(t[CLAUDE])]
    return sorted(both, key=lambda t: t[PI]["at"])


def _row(arm: str, turn: dict[str, dict[str, Any]]) -> dict[str, Any]:
    record = turn[PI if arm == PI else CLAUDE]
    channel, real = record["channel"], turn[CLAUDE]["speaking"]
    answer = real if arm == REAL else record["pi" if arm == PI else "claude_code"]
    calls = _calls(arm, answer)
    text = said(calls, channel)
    row: dict[str, Any] = {
        "kinds": kinds(calls), "calls": len(calls), "length": len(text),
        "claims": len(claims(text or answer["text"], calls)), "seconds": answer["seconds"],
    }
    if arm == REAL:
        usage = answer.get("usage") or {}
        prompt = usage.get("first_prompt")
        numbers = measure(turn[CLAUDE])
        return {
            **row, "reached": numbers["real_reached"], "text_only": not numbers["real_reached"] and bool(text or answer["text"].strip()),
            "silent": not numbers["real_reached"] and not answer["text"].strip(), "requests": usage.get("requests"),
            "prompt_tokens": prompt, "cached_share": round(usage["first_cached"] / prompt, 3) if prompt else None,
            "read_tokens": usage.get("read"), "written_tokens": usage.get("written"),
        }
    numbers = measure(record)
    same = ("reached", "text_only", "silent", "invented", "bad_format", "loop", "closed", "ended", "cut_off", "first_token_s",
            "prompt_tokens", "cached_share", "read_tokens", "written_tokens")
    return {**row, **{k: numbers[k] for k in same}, "requests": len(answer["requests"])}


def _cell(rows: list[dict[str, Any]], key: str, how: str) -> str:
    values = [r[key] for r in rows if r.get(key) is not None]
    if not values:
        return "-"
    if how == "share":
        return f"{sum(map(bool, values))}/{len(values)}"
    return f"{sum(values):g}" if how == "sum" else f"{statistics.median(values):g}"


_LINES = (
    ("reached him", "reached", "share"), ("only text, not sent", "text_only", "share"),
    ("nothing at all", "silent", "share"), ("says it did what it didn't *", "claims", "share"),
    ("invented tool names", "invented", "share"), ("format errors", "bad_format", "share"),
    ("same call 3+ times", "loop", "share"), ("no more tools: a loop", "closed", "share"),
    ("ended: went on even then", "ended", "share"), ("cut off at the limit", "cut_off", "share"),
    ("tool calls per turn", "calls", "middle"), ("requests per turn", "requests", "middle"),
    ("length of the message", "length", "middle"), ("whole turn, s", "seconds", "middle"),
    ("first token, s", "first_token_s", "middle"), ("first prompt, tokens", "prompt_tokens", "middle"),
    ("of it from the cache", "cached_share", "middle"), ("tokens read anew, all", "read_tokens", "sum"),
    ("tokens written, all", "written_tokens", "sum"),
)


def report(records: Iterable[dict[str, Any]]) -> str:
    turns = together(records)
    if not turns:
        return ""
    rows = {arm: [_row(arm, t) for t in turns] for arm in ARMS}
    lines = [f"{len(turns)} turns with all three answers (a share, the middle one, or the sum)",
             f"  {'':<30}" + "".join(f"{a:>29}" for a in ARMS)]
    lines += [
        f"  {title:<30}" + "".join(f"{_cell(rows[a], key, how):>29}" for a in ARMS) for title, key, how in _LINES
    ]
    for title, a, b in (("harness", CLAUDE, PI), ("model", CLAUDE, REAL), ("both", PI, REAL)):
        pairs = list(zip(rows[a], rows[b]))
        same = sum(x["kinds"] == y["kinds"] for x, y in pairs)
        acts = sum(x["kinds"] - _LOOKS == y["kinds"] - _LOOKS for x, y in pairs)
        lines.append(f"  {title + ' differs:':<18} same tools {same}/{len(pairs)}, same acting tools {acts}/{len(pairs)}"
                     f"   ({a} against {b})")
    for arm in ARMS:
        used = Counter(k for r in rows[arm] for k in r["kinds"])
        lines.append(f"  {arm}: " + "  ".join(f"{k} {n}" for k, n in used.most_common(8)))
    other = sum(t[PI]["versions"].get("system_prompt") != t[CLAUDE]["versions"].get("system_prompt") for t in turns)
    late = [t[CLAUDE]["ran_at"] - t[PI]["ran_at"] for t in turns]
    lines += [
        f"  Speaking's system prompt was another one than for pi in {other} turns; Claude Code ran "
        f"{statistics.median(late) / 3600:.1f} h later than pi",
        "  * by the words; for a reader to judge",
    ]
    return "\n".join(lines)


def _shown(arm: str, turn: dict[str, dict[str, Any]]) -> list[str]:
    record = turn[PI if arm == PI else CLAUDE]
    answer = turn[CLAUDE]["speaking"] if arm == REAL else record["pi" if arm == PI else "claude_code"]
    calls = _calls(arm, answer)
    text = said(calls, record["channel"])
    lines = [f"### {arm}", "", text or "(nothing was sent)"]
    if not text and answer["text"].strip():
        lines += ["", "Only as text, which nobody gets:", "", answer["text"].strip()]
    # Speaking's calls were real; the others' say what became of them.
    how: Optional[Counter[str]] = None if arm == REAL else Counter(answer["how"])
    others = [f"- {n} {_short(a)}" for n, a in calls if n != SEND]
    if others:
        lines += ["", f"Calls{'' if how is None else ' (' + ', '.join(f'{k} {n}' for k, n in how.items()) + ')'}:", *others]
    if found := claims(text or answer["text"], calls):
        lines += ["", "Says it did this, with no call for it:", *(f"- {c}" for c in found)]
    return [*lines, "", f"{answer['seconds']} s", ""]


def _short(args: dict[str, Any]) -> str:
    text = ", ".join(f"{k}={v}" for k, v in args.items()).replace("\n", " ")
    return text if len(text) <= 300 else f"{text[:300]}…"


def write_side_by_side(home: Home, records: Iterable[dict[str, Any]]) -> Optional[pathlib.Path]:
    turns = together(records)
    if not turns:
        return None
    lines = ["# Three answers to the same message", ""]
    for turn in turns:
        r = turn[CLAUDE]
        lines += [f"## {r['turn_id']}, {r['channel']}", "", "> " + r["prompt"][-3000:].replace("\n", "\n> "), ""]
        for arm in ARMS:
            lines += _shown(arm, turn)
    path = home.base / "side-by-side.md"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as fh:
        fh.write("\n".join(lines))
    return path
