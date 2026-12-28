"""Numbers from the records. No text of either answer leaves this module;
whether an answer is good is for a reader to judge."""

from __future__ import annotations

import re
import statistics
from collections import Counter
from typing import Any, Collection, Iterable, Optional

from .events import Message
from .policy import REACT, SEND, as_claude

#: Calls that serve the harness, not the request.
_HOUSEKEEPING = {"ToolSearch", "TodoWrite", "mcp__alice__resolve_surface"}
_LOOKS = {"Read", "Grep", "Glob", "LS", "WebFetch", "WebSearch", "mcp__alice__search_notes"}
_CALL_IN_TEXT = re.compile(r"<tool_call|<function=|<\|tool|^\s*\{\s*\"name\"\s*:", re.M)
_BAD_ARGS = re.compile(r"validation failed|InputValidationError|invalid arguments|unexpected token|not valid json", re.I)
LOOP = 3


def _reaches(channel: str, name: str, args: dict[str, Any]) -> bool:
    if name in (SEND, REACT):
        return True
    return channel == "console" and name == "Bash" and "status-chat" in str(args.get("command"))


def _message(calls: Iterable[tuple[str, dict[str, Any]]], channel: str) -> str:
    parts = []
    for name, args in calls:
        if name == SEND:
            parts.append(str(args.get("message") or ""))
        elif name == "Bash" and _reaches(channel, name, args):
            parts.append(str(args.get("command")))
    return "\n".join(parts)


def answer_of(record: dict[str, Any]) -> dict[str, Any]:
    """What pi did, or Claude Code with pi's model. Empty if it did not run."""
    return record.get("pi") or record.get("claude_code") or {}


def rules_of(record: dict[str, Any]) -> int:
    """The test's rules this turn had (:data:`.policy.RULES`)."""
    return int(record.get("rules") or 1)


def measure(record: dict[str, Any]) -> dict[str, Any]:
    """One turn that ran, in numbers."""
    channel, pi, real = record["channel"], answer_of(record), record["speaking"]
    ours = [(c["name"], c["args"]) for c in pi["calls"]]
    if "pi" in record:
        ours = [(c.name, c.args) for c in (as_claude(name, args) for name, args in ours)]
    theirs = [(c["name"], c["args"]) for c in real["calls"]]
    offered = set(pi["offered"])
    seen = Counter(repr((c["name"], c["args"])) for c in pi["calls"])
    pi_tools = {n for n, _ in ours} - _HOUSEKEEPING
    real_tools = {n for n, _ in theirs} - _HOUSEKEEPING
    requests = [r for r in pi["requests"] if r["usage"]]
    first = pi["requests"][0] if pi["requests"] else None
    sizes = [r["usage"]["read"] + r["usage"]["cached"] for r in requests]
    reached = any(_reaches(channel, n, a) for n, a in ours)
    return {
        "reached": reached,
        "real_reached": any(_reaches(channel, n, a) for n, a in theirs),
        # Said something, but only as text, which nobody gets.
        "text_only": not reached and bool(pi["text"].strip()),
        "silent": not reached and not pi["text"].strip(),
        "same_tools": pi_tools == real_tools,
        "same_acts": pi_tools - _LOOKS == real_tools - _LOOKS,
        "tools_missed": sorted(real_tools - pi_tools),
        "tools_extra": sorted(pi_tools - real_tools),
        "calls": len(ours),
        "real_calls": len(theirs),
        "how": pi["how"],
        "length": len(_message(ours, channel)),
        "real_length": len(_message(theirs, channel)),
        "invented": sorted({c["name"] for c in pi["calls"] if c["name"] not in offered}),
        "bad_format": sum(bool(_CALL_IN_TEXT.search(t)) for t in pi["texts"])
        + sum(bool(c.get("is_error") and _BAD_ARGS.search(c.get("result") or "")) for c in pi["calls"]),
        "loop": max(seen.values(), default=0) >= LOOP,
        "closed": bool(pi.get("loop")),  # see :mod:`.loops`
        "ended": bool((pi.get("loop") or {}).get("ended")),
        "cut_off": any(r["stop"] == "length" for r in pi["requests"]),
        "first_token_s": round(first["first"] - first["started"], 1) if first and first["first"] else None,
        "seconds": pi["seconds"],
        "real_seconds": real["seconds"],
        "prompt_tokens": sizes[0] if sizes else None,
        "cached_share": round(requests[0]["usage"]["cached"] / sizes[0], 3) if sizes and sizes[0] else None,
        "read_tokens": sum(r["usage"]["read"] for r in requests),
        "written_tokens": sum(r["usage"]["written"] for r in requests),
        # pi reads files later than Speaking did.
        "later_s": round(record["ran_at"] - record["at"]),
        "files_read": sum(c.get("changed") is not None for c in pi.get("answers", ())),
        "files_changed_since": sum(bool(c.get("changed")) for c in pi.get("answers", ())),
        # It looked at a file it seemed to have changed, and saw the old one.
        "undone": sum(bool(c.get("undone")) for c in pi.get("answers", ())),
        "unavailable": sorted({u.split(" ")[0] for c in pi.get("answers", ()) for u in c.get("unavailable") or ()}),
        "cut_tokens": record["history"]["cut_tokens"],
        "needed_from_cut": len(record["history"]["needed_from_cut"]),
    }


def latest(records: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """The last try of each turn: one that was stopped is done again."""
    last = {(r["turn_id"], r.get("variant", "")): r for r in records}
    return list(last.values())


def tally(
    messages: Iterable[Message], records: Iterable[dict[str, Any]], waiting: Collection[str] = ()
) -> str:
    """All messages of the owner in the event log, against what became of them.
    Counted from the log, not from what the runner believes."""
    by_turn = {r["turn_id"]: r for r in records if not r.get("variant")}
    counts: Counter[str] = Counter()
    joined: Counter[str] = Counter()
    for m in messages:
        r = by_turn.get(m.turn_id)
        if m.left_out:
            counts[f"left out ({m.left_out})"] += m.count
        elif m.turn_id in waiting:
            counts["waiting"] += m.count
        elif r is None:
            counts["NOT TRIED"] += m.count
        elif m.joined and "pi" in r:
            joined[m.turn_id] += m.count
        else:
            counts[r["outcome"]] += m.count
    for turn_id, count in joined.items():
        for f in by_turn[turn_id].get("follow_ups") or []:
            if f["how"]:
                counts["joined pi's turn" if f["how"] == "joined" else "joined after pi's answer"] += f["messages"]
                count -= f["messages"]
        if count > 0:
            counts["joined, NOT GIVEN to pi"] += count
    parts = ", ".join(f"{k} {v}" for k, v in counts.most_common())
    return f"his messages: {sum(counts.values())} = {parts or 'none'}"


def _share(rows: list[dict[str, Any]], key: str) -> str:
    n = sum(bool(r[key]) for r in rows)
    return f"{n}/{len(rows)} ({100 * n // len(rows)}%)"


def _middle(rows: list[dict[str, Any]], key: str) -> str:
    values = sorted(r[key] for r in rows if r[key] is not None)
    if not values:
        return "-"
    return f"{statistics.median(values):g} (from {values[0]:g} to {values[-1]:g})"


def report(records: Iterable[dict[str, Any]], *, variant: Optional[str] = "") -> str:
    records = [r for r in records if variant is None or r.get("variant", "") == variant]
    rules = Counter(rules_of(r) for r in records if answer_of(r))
    outcomes = Counter(r["outcome"] for r in records)
    done = [r for r in records if answer_of(r)]
    lines = [f"turns: {len(records)}  " + "  ".join(f"{k} {v}" for k, v in outcomes.most_common())]
    reasons = Counter(str(r["error"]).split(":")[0][:60] for r in records if r.get("error"))
    lines += [f"  failed: {n} x {reason}" for reason, n in reasons.most_common(5)]
    if len(rules) > 1:
        lines.append("  NOT ONE KIND: " + ", ".join(f"{n} turns under rules {v}" for v, n in sorted(rules.items())))
    if not done:
        return "\n".join(lines)
    rows = [measure(r) for r in done]
    for channel in ("signal", "console"):
        some = [m for m, r in zip(rows, done) if r["channel"] == channel]
        if some:
            lines += [
                f"{channel}, {len(some)} turns",
                f"  reached him             {_share(some, 'reached')}   Speaking {_share(some, 'real_reached')}",
                f"  only text, not sent     {_share(some, 'text_only')}",
                f"  nothing at all          {_share(some, 'silent')}",
            ]
    lines += [
        "all",
        f"  same tools              {_share(rows, 'same_tools')}",
        f"  same acting tools       {_share(rows, 'same_acts')}",
        f"  invented tool names     {_share(rows, 'invented')}",
        f"  format errors           {_share(rows, 'bad_format')}",
        f"  same call {LOOP}+ times      {_share(rows, 'loop')}",
        f"  no more tools: a loop   {_share(rows, 'closed')}, ended as it went on even then: {_share(rows, 'ended')}",
        f"  cut off at the limit    {_share(rows, 'cut_off')}",
        f"  calls per turn          {_middle(rows, 'calls')}   Speaking {_middle(rows, 'real_calls')}",
        f"  length of the message   {_middle(rows, 'length')}   Speaking {_middle(rows, 'real_length')}",
        f"  first token, s          {_middle(rows, 'first_token_s')}",
        f"  whole turn, s           {_middle(rows, 'seconds')}   Speaking {_middle(rows, 'real_seconds')}",
        f"  prompt, tokens          {_middle(rows, 'prompt_tokens')}",
        f"  of it from the cache    {_middle(rows, 'cached_share')}",
        f"  history cut             {_share(rows, 'cut_tokens')}, needed something from there: "
        f"{_share(rows, 'needed_from_cut')}",
    ]
    read, changed = (sum(r[k] for r in rows) for k in ("files_read", "files_changed_since"))
    lines += [
        f"  later than Speaking, s  {_middle(rows, 'later_s')}",
        f"  files read              {read}, changed since then {changed} "
        f"(in {sum(bool(r['files_changed_since']) for r in rows)} turns)",
    ]
    lines.append(f"  saw a made-up edit undone {_share(rows, 'undone')}")
    missing = Counter(u for r in rows for u in r["unavailable"])
    if missing:
        lines.append("  not available in the shell  " + "  ".join(f"{u} {n}" for u, n in missing.most_common(8)))
    how = Counter[str]()
    for r in rows:
        how.update(r["how"])
    lines.append("  tool results            " + "  ".join(f"{k} {v}" for k, v in how.most_common()))
    for title, key in (("missed", "tools_missed"), ("extra", "tools_extra")):
        tools = Counter(t for r in rows for t in r[key])
        if tools:
            lines.append(f"  {title:<8}" + "  ".join(f"{t} {n}" for t, n in tools.most_common(8)))
    return "\n".join(lines)
