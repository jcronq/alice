"""A note from the inbox that tells of a meal, a workout, a weight, a reminder … becomes an event:
one line in ``memory/events.jsonl`` and one in the daily of that day.

Both drains use it. The memory worker calls :func:`write`; thinking runs

    python3 -m alice_thinking.note_event <note> --type meal [--when …] [--data '{"kcal": 350}']

* ``data.text`` is always what was said. Fields beside it come from the note's frontmatter, from its text where that
  is unmistakable, and from who calls. What only says something about the note (:data:`ABOUT_THE_NOTE`) isn't data.
* ``ts`` is when it happened, as far as the note says, else when it was told. Never when it was drained.
* Both or neither, and once: the event carries ``from_note``. The new daily lies ready before the event is appended,
  and takes its place after it. If that is interrupted between the two, the next run finds the event and adds only
  the line.

It prints no text of a note: the output stands in a log.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import json
import os
import pathlib
import re
import shutil
import sys
from typing import Any, Mapping, Optional

from alice_thinking import vault_lock
from core import note_fields
from indexer.yaml_lite import split_frontmatter

TYPES = ("meal", "workout", "weight", "lift", "waist", "reminder", "error", "note")
#: These happened at a time the note may name. A reminder's text rather names what it is for.
_TIMED = ("meal", "workout", "weight", "lift", "waist")
_WHEN = ("ts", "when", "time", "at")

#: Frontmatter that is about the note and not about what happened.
ABOUT_THE_NOTE = frozenset({
    "tag", "tags", "type", "note_type", "kind", "route", "target", "title", "slug", "aliases", "status", "priority",
    "created", "updated", "last_accessed", "access_count", "processed_at", "became", "subject", "principal", "source",
    *_WHEN, *note_fields.KEYS})

#: The fields of ``memory/EVENTS-SCHEMA.md`` that a note's text may give.
_NUMBERS = {"meal": ("kcal", "protein_g"), "workout": ("duration_min",), "weight": ("lbs", "kg")}
_WORDS = {"meal": ("meal", "items"), "workout": ("split", "completed", "notes"), "weight": ("scale",),
          "reminder": ("for_ts",), "error": ("component", "message")}
_ONE_OF = {"meal": ("breakfast", "lunch", "dinner", "snack", "shake"), "completed": ("true", "false")}

_N = r"(?<![\d.,–-])(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)"
_SAID = {
    "kcal": (rf"{_N}\s*(?:kcal|cal(?:orie)?s?)\b",),
    "protein_g": (rf"{_N}\s*g(?:rams)?\s+(?:of\s+)?protein\b", rf"\bprotein:?\s+{_N}\s*g\b"),
    "lbs": (rf"{_N}\s*(?:lbs?|pounds)\b",),
    "kg": (rf"{_N}\s*kg\b",),
    "duration_min": (rf"\b(?:took|lasted|in)\s+{_N}\s*min", rf"(?:^|[,:;(])\s*{_N}\s*min(?:utes|s)?\s*(?:[,;.)]|$)"),
    "meal": (r"^\W*(breakfast|lunch|dinner|snack|shake)\b", r"\bfor\s+(?:an?\s+|my\s+)?(breakfast|lunch|dinner|snack)\b"),
    "split": (r"^\W*workout:\s*(upper|lower|full)\b", r"\b(upper|lower|full)(?:[ -]body)?\s+(?:workout|day|session)\b"),
}
#: "down 2 lbs" isn't what the scale said.
_A_CHANGE = re.compile(r"\b(?:down|up|lost|gained|from|goal|target|under|over|another)(?:\s+(?:is|of|by|about))?:?\s*$", re.I)

_CLOCK = re.compile(
    r"(?:\b(?P<day>yesterday|last night)(?:\s+(?:morning|afternoon|evening))?,?\s+)?(?:(?P<at>\b(?:at|around|about)\s|@)\s*)?"
    r"(?<![\d:.,])(?P<h>\d{1,2})(?::(?P<m>[0-5]\d))?(?:\s*(?P<half>[ap])\.?m\b)?(?![\d:])", re.I)
_STAMP = re.compile(r"^(\d{4}-\d\d-\d\d-\d{6})(?!\d)")
_TRAILER = re.compile(r"\n+(?:---\n+)?processed_at:.*\Z", re.S)
_SLACK = datetime.timedelta(minutes=5)


class NotWritten(ValueError):
    """What was asked for can't be an event. Nothing was changed."""


@dataclasses.dataclass(frozen=True)
class Written:
    record: dict[str, Any]
    daily: pathlib.Path
    #: False: it was there already, from this very note.
    new: bool


# -- when it happened -------------------------------------------------------------------------


def _moment(raw: Any) -> Optional[datetime.datetime]:
    """A full date and time, with its offset. ``None`` for anything else."""
    text = str(raw or "").strip()
    if not re.match(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d", text):
        return None
    try:
        at = datetime.datetime.fromisoformat(re.sub(r"[Zz]$", "+00:00", text))
    except ValueError:
        return None
    # Without an offset it is local time. UTC is how a program wrote it, not anybody's clock.
    return at if at.utcoffset() else at.astimezone()


def _told(front: Mapping[str, Any], name: str) -> datetime.datetime:
    if at := _moment(front.get("created")):
        return at
    if m := _STAMP.match(name):
        try:
            at = datetime.datetime.strptime(m[1], "%Y-%m-%d-%H%M%S").replace(tzinfo=datetime.timezone.utc)
            return at.astimezone()
        except ValueError:
            pass
    return datetime.datetime.now().astimezone().replace(microsecond=0)


def _named_time(text: str, told: datetime.datetime) -> Optional[datetime.datetime]:
    """The one time of day the text names, before it was told. ``None`` if there are several, or it may be another."""
    found = {}
    for m in _CLOCK.finditer(text):
        if m["half"] or m["m"] and (m["at"] or not text[:m.start()].strip()):
            found[(m["day"] or "").lower(), int(m["h"]), int(m["m"] or 0), (m["half"] or "").lower()] = m
    if len(found) != 1 or re.search(r"\btomorrow\b", text, re.I):
        return None
    [((day, hour, minute, half), m)] = found.items()
    if half:
        if not 1 <= hour <= 12:
            return None
        hours = [hour % 12 + (12 if half == "p" else 0)]
    elif hour > 23:
        return None
    else:
        hours = [hour] if hour > 12 or m["h"][0] == "0" else [hour % 12, hour % 12 + 12]
    fits = []
    for h in hours:
        at = told.replace(hour=h, minute=minute, second=0, microsecond=0)
        if day and not (day == "last night" and h < 5):
            at -= datetime.timedelta(days=1)
        elif at > told + _SLACK and told.hour < 4:
            at -= datetime.timedelta(days=1)             # told after midnight, of the evening before
        if at <= told + _SLACK:
            fits.append(at)
    return fits[0] if len(fits) == 1 else None


def happened(kind: str, front: Mapping[str, Any], text: str, name: str, when: str = "") -> datetime.datetime:
    """``when``: what the caller read out of the note, a full time, or ``HH:MM``: the last one before it was told."""
    told = _told(front, name)
    for raw in filter(None, (when, *(front.get(k) for k in _WHEN))):
        at = _moment(raw)
        if at is None and (m := re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", str(raw).strip())):
            at = told.replace(hour=int(m[1]), minute=int(m[2]), second=0, microsecond=0)
            if at > told + _SLACK:
                at -= datetime.timedelta(days=1)
        if at is not None and at <= told + _SLACK:
            return at
        if raw == when:
            raise NotWritten("--when is a time before it was told: with its offset (2026-01-31T08:15:00-05:00), or HH:MM")
    if kind not in _TIMED:
        return told
    if at := _named_time(text, told):
        return at
    # Only the day is told. The hour stays that of the telling.
    return told - datetime.timedelta(days=1) if re.match(r"\W*(yesterday|last night)\b", text, re.I) else told


# -- what happened ----------------------------------------------------------------------------


def _number(raw: Any) -> Any:
    text = str(raw).strip().replace(",", "")
    if isinstance(raw, bool) or not re.fullmatch(r"-?\d+(\.\d+)?", text):
        return raw
    return float(text) if "." in text else int(text)


def _written_out(key: str, text: str) -> str:
    """``key: value`` or ``key=value`` in the text."""
    m = re.search(rf'(?:^|[\s,;(]){key}\s*(?P<is>[=:])\s*(?:"(?P<quoted>[^"\n]*)"|(?P<word>[^\s,;)]+))', text, re.I)
    if m is None:
        return ""
    whole = m["is"] == ":" and m["word"] and key in ("items", "notes", "message")
    return (text[m.start("word"):].split("\n")[0].split(";")[0] if whole else m["quoted"] or m["word"] or "").strip()


def fields_in(kind: str, text: str) -> dict[str, Any]:
    """The known fields that the text gives beyond doubt. Two different numbers for one field are none."""
    out: dict[str, Any] = {}
    for key in (*_WORDS.get(kind, ()), *_NUMBERS.get(kind, ())):
        value: Any = _written_out(key, text)
        if key in _ONE_OF:
            value = value.lower() if value.lower() in _ONE_OF[key] else ""
        if key in _NUMBERS.get(kind, ()) and not isinstance(value := _number(value), (int, float)):
            value = ""
        if value == "":
            for pattern in _SAID.get(key, ()):
                said = {m[1].lower() for m in re.finditer(pattern, text, re.I)
                        if not (kind == "weight" and _A_CHANGE.search(text[:m.start()]))}
                if said:
                    value = _number(said.pop()) if len(said) == 1 else ""
                    break
        if value != "":
            out[key] = value == "true" if key == "completed" else value
    return out


def _data(kind: str, front: Mapping[str, Any], text: str, name: str, given: Mapping[str, Any]) -> dict[str, Any]:
    numbers = _NUMBERS.get(kind, ())
    own = {k: _number(v) if k in numbers else v for k, v in front.items()
           if k not in ABOUT_THE_NOTE and isinstance(v, (str, int, float)) and v != ""}
    data = {**fields_in(kind, text), **own, **{k: v for k, v in given.items() if k not in ABOUT_THE_NOTE}}
    text = text or str(front.get("text") or "")
    if kind == "reminder" and "for_ts" not in data:
        told = _told(front, name)
        data.update({"for_ts": front[k] for k in _WHEN if (at := _moment(front.get(k))) and at > told + _SLACK})
    return {**({"text": text} if text else {}), **{k: v for k, v in data.items() if k != "text"}}


def _subject(kind: str, front: Mapping[str, Any], whose: note_fields.NoteFields) -> str:
    """``unknown`` for several people, nobody, or a note that doesn't say. An error or a remark may be the machine's
    own."""
    if front.get("subject"):
        return str(front["subject"])
    return note_fields.SYSTEM if whose.of == (note_fields.SYSTEM,) and kind in ("error", "note") else whose.person


# -- the two places ---------------------------------------------------------------------------


def new_daily(day: str) -> str:
    return (f"---\ntitle: {day}\ntags: [daily]\ncreated: {day}\nupdated: {day}\nlast_accessed: {day}\naccess_count: 0\n"
            f"---\n\n# {day}\n\n")


def _line(record: Mapping[str, Any], name: str, behind: str) -> str:
    at = datetime.datetime.fromisoformat(record["ts"])
    here = at.astimezone()
    zone = (here if here.utcoffset() == at.utcoffset() else at).tzname()
    said = str(record["data"].get("summary") or record["data"].get("text") or "").strip() or pathlib.Path(name).stem
    return f"- **{at:%H:%M} {zone}** — {record['type']}: {said.splitlines()[0]}{behind}"


def _from_this(events: pathlib.Path, note: str) -> Optional[dict[str, Any]]:
    wanted = json.dumps(note, ensure_ascii=False).encode()
    if not events.is_file():
        return None
    with events.open("rb") as fh:
        for raw in fh:
            if wanted in raw:
                try:
                    row = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("from_note") == note:
                    return row
    return None


def _append(events: pathlib.Path, record: Mapping[str, Any]) -> None:
    """In one write. A line somebody left half written stays a line of its own."""
    line = (json.dumps(record, ensure_ascii=False) + "\n").encode()
    with events.open("ab+", buffering=0) as fh:
        if fh.seek(0, os.SEEK_END):
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) != b"\n":
                line = b"\n" + line
        if fh.write(line) != len(line):
            raise OSError("events.jsonl: the line was only partly written")
        os.fsync(fh.fileno())


def write(mind: pathlib.Path, front: Mapping[str, Any], body: str, name: str, kind: str, *, source: str,
          when: str = "", given: Optional[Mapping[str, Any]] = None, words: str = "", part: int = 1) -> Written:
    """``name``: the note's file name, by which its event is known. ``words``: the part of the text this event is
    about, and ``part``: which one, if the note tells of several."""
    if kind not in TYPES:
        raise NotWritten(f"no such type: {kind}")
    text = _TRAILER.sub("", "\n" + body).strip()
    if words:
        if " ".join(words.split()) not in " ".join(text.split()):
            raise NotWritten("--text has to be the note's own words")
        text = words.strip()
    whose = note_fields.read(front)
    note = name if part == 1 else f"{name}#{part}"
    record = {
        "ts": happened(kind, front, text, name, when).isoformat(timespec="seconds"),
        "type": kind,
        "subject": _subject(kind, front, whose),
        "data": _data(kind, front, text, name, given or {}),
        "source": str(front.get("source") or source),
        "from_note": note,
    }
    if len(whose.of) > 1:
        record["of"] = list(whose.of)                     # one of them; the note doesn't say which
    record.update({k: v for k, v in whose.as_dict().items() if k in ("heard", "ring", "between_us", "confidential")})

    events = mind / "memory" / "events.jsonl"
    events.parent.mkdir(parents=True, exist_ok=True)
    with vault_lock.acquire(events):
        there = _from_this(events, note)
        record = there or record
        day = record["ts"][:10]
        daily = mind / "cortex-memory" / "dailies" / f"{day}.md"
        line = _line(record, name, note_fields.named(whose, note_fields.owner_names(mind)))
        with vault_lock.acquire(daily):
            old = daily.read_text(encoding="utf-8") if daily.is_file() else new_daily(day)
            if there and line in old.split("\n"):
                return Written(record, daily, new=False)
            ready = daily.with_name(f".{daily.name}.tmp")
            try:
                ready.write_text(old + ("" if old.endswith("\n") else "\n") + line + "\n", encoding="utf-8")
                if daily.is_file():
                    shutil.copymode(daily, ready)
                if not there:
                    _append(events, record)
                os.replace(ready, daily)
            finally:
                ready.unlink(missing_ok=True)
    return Written(record, daily, new=not there)


# -- for thinking -----------------------------------------------------------------------------


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="note_event", description="Make an event of a note in the inbox: events.jsonl and the daily, once.")
    ap.add_argument("note", type=pathlib.Path, help="the note's file, before it is moved to .consumed/")
    ap.add_argument("--type", required=True, choices=TYPES)
    ap.add_argument("--when", default="", help="when it happened, if the note says so: a full time with offset, or HH:MM (the last one before it was told)")
    ap.add_argument("--data", default="{}", help="known fields that the note gives, as a JSON object (memory/EVENTS-SCHEMA.md)")
    ap.add_argument("--text", default="", help="if the note tells of several things: the note's own words about this one")
    ap.add_argument("--part", type=int, default=1, help="and which one it is: 1, 2, …")
    ap.add_argument("--mind", type=pathlib.Path, default=pathlib.Path.home() / "alice-mind")
    args = ap.parse_args(argv)
    try:
        given = json.loads(args.data)
        if not isinstance(given, dict):
            raise ValueError
    except ValueError:
        ap.error("--data has to be a JSON object")
    if args.part < 1:
        ap.error("--part counts from 1")
    note = args.note.expanduser()
    if not note.is_absolute() and not note.is_file():
        note = args.mind / "inner" / "notes" / note
    try:
        front, body = split_frontmatter(note.read_text(encoding="utf-8"))
        done = write(args.mind, front, body, note.name, args.type, source="thinking", when=args.when, given=given,
                     words=args.text, part=args.part)
    except (NotWritten, OSError) as exc:
        print(f"note_event: not written: {exc}", file=sys.stderr)
        return 1
    print(f"{'written' if done.new else 'there already'}: {args.type} at {done.record['ts']}, events.jsonl and dailies/{done.daily.name}; "
          f"fields: {', '.join(done.record['data']) or 'none'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
