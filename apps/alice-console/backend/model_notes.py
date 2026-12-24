"""Notes on every AI model we have tried: one YAML file per model.

The files live in ``$ALICE_MIND/inner/models/`` (never in this repo). This
module is the whole format: the console's "Model notes" page reads through
:func:`page_view`, and ``bin/model-note`` writes through :func:`main`, so the
two cannot drift. Standard library + PyYAML only.

``private: true`` keeps a model out of the page completely, and errs that way:
any value but false / absent counts as private, a file that doesn't parse is
left out, and a claim or pick in another note that names a private model is
dropped (:func:`page_view`). The page is never told that anything was left out.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

import yaml

# id → heading. The order is the page's order.
JOBS: dict[str, str] = {
    "chat": "Chat and thinking",
    "coding": "Coding",
    "embedding": "Finding notes by meaning",
    "reranking": "Sorting search results",
    "vision": "Looking at pictures",
    "picture": "Making pictures",
    "picture-editing": "Editing pictures",
    "picture-tools": "Picture helpers",
    "faces": "Faces",
    "video": "Making video",
    "speech": "Speaking",
    "transcription": "Writing down speech",
    "voices": "Telling voices apart",
    "sound": "Sound effects",
    "music": "Music",
}
STATUSES = ("in use", "on the shelf", "rejected", "removed", "unknown")
# tested: a comparison, benchmark or judged result of ours is on record.
# used: it ran in real work, but nobody wrote down how well it did.
# none: downloaded or set up, no test on record.
TESTED = ("tested", "used", "none")
BASES = ("ours", "maker")
CLAIM_LISTS = ("speed", "strengths", "weaknesses", "lessons", "compared")
TEXT_FIELDS = ("version", "size", "quantisation", "licence", "runs_on", "memory", "tried", "status_note")
KEYS = {"id", "name", "job", "also", "status", "tested", "private", "aliases", "sources", "updated",
        *CLAIM_LISTS, *TEXT_FIELDS}
PICKS = "picks.yaml"
_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,79}$")
_DATE = re.compile(r"^\d{4}(-\d{2}(-\d{2})?)?$")


def is_private(note: dict) -> bool:
    return note.get("private", False) is not False


def check(note: Any, stem: str = "") -> list[str]:
    """What is wrong with one note, in words; [] when it's fine."""
    if not isinstance(note, dict):
        return ["not a mapping"]
    out = []
    nid = note.get("id")
    if not isinstance(nid, str) or not _ID.match(nid):
        out.append("id: lower-case letters, digits, . _ - only")
    elif stem and nid != stem:
        out.append(f"id {nid!r} does not match the file name")
    if not str(note.get("name") or "").strip():
        out.append("name is missing")
    also = note.get("also") or []
    if not isinstance(also, list):
        out.append("also: must be a list")
        also = []
    for j in [note.get("job"), *also]:
        if j not in JOBS:
            out.append(f"job {j!r}: one of {', '.join(JOBS)}")
    if note.get("status") not in STATUSES:
        out.append(f"status {note.get('status')!r}: one of {', '.join(STATUSES)}")
    if note.get("tested") not in TESTED:
        out.append(f"tested {note.get('tested')!r}: one of {', '.join(TESTED)}")
    if not isinstance(note.get("private", False), bool):
        out.append("private: true or false")
    for k in sorted(set(note) - KEYS):
        out.append(f"unknown field {k!r}")
    ours = 0
    for field in CLAIM_LISTS:
        rows = note.get(field) or []
        if not isinstance(rows, list):
            out.append(f"{field}: must be a list")
            continue
        for i, c in enumerate(rows, 1):
            where = f"{field} {i}"
            if not isinstance(c, dict) or not str(c.get("text") or "").strip():
                out.append(f"{where}: needs a text")
                continue
            if not str(c.get("source") or "").strip():
                out.append(f"{where}: needs a source")
            if c.get("basis", "ours") not in BASES:
                out.append(f"{where}: basis is ours or maker")
            elif c.get("basis", "ours") == "ours":
                ours += 1
                if not _DATE.match(str(c.get("date") or "")):
                    out.append(f"{where}: needs the source's date (YYYY-MM-DD)")
            if field == "compared" and not str(c.get("against") or "").strip():
                out.append(f"{where}: needs 'against'")
    if note.get("tested") == "tested" and not ours:
        out.append("tested, but no claim of ours to show for it")
    return out


def _read(path: Path) -> Any:
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None


def load(root: Path) -> tuple[list[dict], dict[str, list[str]]]:
    """(sound notes, {file name: problems}). Private ones included."""
    notes, bad = [], {}
    for p in sorted(root.glob("*.yaml")):
        if p.name == PICKS:
            continue
        note = _read(p)
        problems = check(note, p.stem)
        if problems:
            bad[p.name] = problems
        else:
            notes.append(note)
    return notes, bad


def _squash(text: Any) -> str:
    """Letters and digits only: "Some-Model 7B" and "some model_7b" are one name."""
    return re.sub(r"[\W_]+", "", str(text).lower())


def _private_names(root: Path) -> list[str]:
    """Every name a private model goes by, from the raw files: a private note
    with a mistake in it still counts."""
    names: set[str] = set()
    for p in root.glob("*.yaml"):
        if p.name == PICKS:
            continue
        note = _read(p)
        if not isinstance(note, dict):
            names.add(p.stem)
        elif is_private(note):
            aliases = note.get("aliases")
            names.update([p.stem, str(note.get("name") or ""), str(note.get("id") or ""),
                          *(map(str, aliases) if isinstance(aliases, list) else [])])
    return sorted({s for s in map(_squash, names) if len(s) > 2})


def page_view(root: Path) -> dict:
    """What the page shows. Private models leave no trace: not as a row, a
    count, a pick, or a mention in someone else's note."""
    hidden = _private_names(root)

    def clean(v: Any) -> bool:
        text = _squash(v)
        return not any(n in text for n in hidden)

    models = []
    for n in load(root)[0]:
        if is_private(n) or not clean(n["name"]) or not clean(n["id"]):
            continue
        row = {"id": n["id"], "name": str(n["name"]), "job": n["job"], "also": list(n.get("also") or []),
               "status": n["status"], "tested": n["tested"], "updated": str(n.get("updated") or "")}
        for k in TEXT_FIELDS:
            row[k] = str(n[k]) if n.get(k) and clean(n[k]) else ""
        for k in CLAIM_LISTS:
            row[k] = [{"text": str(c["text"]), "source": str(c["source"]), "date": str(c.get("date") or ""),
                       "basis": c.get("basis", "ours"), "against": str(c.get("against") or "")}
                      for c in n.get(k) or [] if clean(c)]
        row["sources"] = [str(s) for s in n.get("sources") or [] if clean(s)]
        models.append(row)
    by_id = {m["id"]: m for m in models}
    raw = _read(root / PICKS)
    picks = []
    for job in JOBS:
        p = (raw if isinstance(raw, dict) else {}).get(job)
        if not isinstance(p, dict) or not clean(p):
            continue
        ref = {k: by_id.get(p.get(k)) for k in ("pick", "runner_up")}
        if not ref["pick"] and p.get("pick"):
            continue
        picks.append({"job": job, "reason": str(p.get("reason") or ""),
                      "runner_up_reason": str(p.get("runner_up_reason") or ""),
                      "source": str(p.get("source") or ""), "date": str(p.get("date") or ""),
                      **{k: {"id": m["id"], "name": m["name"]} if m else None for k, m in ref.items()}})
    models.sort(key=lambda m: (STATUSES.index(m["status"]), TESTED.index(m["tested"]), m["name"].lower()))
    return {"jobs": [{"id": j, "title": t} for j, t in JOBS.items() if any(m["job"] == j for m in models)],
            "titles": JOBS, "picks": picks, "models": models}


# ---- bin/model-note ---------------------------------------------------------

class _Dumper(yaml.SafeDumper):
    def increase_indent(self, flow=False, indentless=False):   # indent list items: easier to hand-edit
        return super().increase_indent(flow, False)


def _write(path: Path, data: dict) -> None:
    text = yaml.dump(data, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=100)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _root() -> Path:
    return Path(os.environ.get("ALICE_MIND") or Path.home() / "alice-mind") / "inner" / "models"


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="model-note",
        description="Record what we know about an AI model. The console's Model notes page shows it.",
        epilog='example: model-note update kokoro-v1 --good "clear at 1.1x" --source "PR 812" --date 2026-12-20')
    sub = p.add_subparsers(dest="cmd", required=True)
    for cmd, text in (("add", "start a note on a new model"), ("update", "add to a note, or change its status")):
        s = sub.add_parser(cmd, help=text)
        s.add_argument("id", help="file name without .yaml: lower-case name, version and size")
        s.add_argument("--name", required=cmd == "add")
        s.add_argument("--job", choices=list(JOBS), required=cmd == "add")
        s.add_argument("--also", action="append", choices=list(JOBS), help="another job it does")
        s.add_argument("--status", choices=STATUSES)
        s.add_argument("--tested", choices=TESTED)
        s.add_argument("--private", action="store_true", help="adult or uncensored model: keep it off the page")
        s.add_argument("--alias", action="append", help="another name it goes by")
        for f in TEXT_FIELDS:
            s.add_argument("--" + f.replace("_", "-"))
        g = s.add_argument_group("findings (each may be repeated; all need --source)")
        g.add_argument("--speed", action="append", help="measured speed, with the settings")
        g.add_argument("--good", action="append", help="what it is good at")
        g.add_argument("--bad", action="append", help="where it fails")
        g.add_argument("--lesson", action="append", help="settings or prompts that matter")
        g.add_argument("--compared", nargs=2, action="append", metavar=("AGAINST", "OUTCOME"))
        g.add_argument("--source", help="the note, PR, chat message, log or file that shows it")
        g.add_argument("--date", default=date.today().isoformat(), help="the source's date (default today)")
        g.add_argument("--maker", action="store_true", help="only the maker says so; we haven't tested it")
    s = sub.add_parser("pick", help="set our pick for a job")
    s.add_argument("job", choices=list(JOBS))
    s.add_argument("pick", help="the model's id, or none: no pick yet, and --reason says why")
    s.add_argument("--runner-up")
    s.add_argument("--reason", required=True)
    s.add_argument("--runner-up-reason", default="")
    s.add_argument("--source", required=True)
    s.add_argument("--date", default=date.today().isoformat())
    s = sub.add_parser("show", help="print one note")
    s.add_argument("id")
    s = sub.add_parser("list", help="every note, private ones marked")
    s.add_argument("--job", choices=list(JOBS))
    sub.add_parser("check", help="look for mistakes in all notes")
    return p


def _save_note(a: argparse.Namespace, root: Path) -> str:
    """Apply add / update; returns an error, or '' when written."""
    path = root / f"{a.id}.yaml"
    if not _ID.match(a.id):
        return "id: lower-case letters, digits, . _ - only"
    if a.cmd == "add":
        if path.exists():
            return f"{a.id} already has a note; use: model-note update {a.id} …"
        note: dict[str, Any] = {"id": a.id, "name": a.name, "job": a.job,
                                "status": "on the shelf", "tested": "none"}
    else:
        note = _read(path)
        if not isinstance(note, dict):
            return f"no readable note {path.name}; start one with: model-note add {a.id} …"
    for k in ("name", "job", "status", "tested", *TEXT_FIELDS):
        if getattr(a, k):
            note[k] = getattr(a, k)
    if a.private:
        note["private"] = True
    for k, new in (("also", a.also), ("aliases", a.alias)):
        if new:
            note[k] = list(dict.fromkeys([*(note.get(k) or []), *new]))
    basis = "maker" if a.maker else "ours"
    findings = [(f, {"text": t}) for f, texts in (("speed", a.speed), ("strengths", a.good),
                                                 ("weaknesses", a.bad), ("lessons", a.lesson))
                for t in texts or []]
    findings += [("compared", {"against": x, "text": t}) for x, t in a.compared or []]
    if findings and not a.source:
        return "a finding needs --source: the note, PR, chat message, log or file that shows it"
    for field, c in findings:
        note.setdefault(field, []).append({**c, "source": a.source, "date": a.date, "basis": basis})
    note["updated"] = date.today().isoformat()
    problems = check(note, a.id)
    if problems:
        return "; ".join(problems)
    root.mkdir(parents=True, exist_ok=True)
    _write(path, note)
    return ""


def main(argv: list[str] | None = None) -> int:
    a = _parser().parse_args(argv)
    root = _root()
    notes, bad = load(root)
    if a.cmd in ("add", "update"):
        err = _save_note(a, root)
        print(f"[model-note] {err}" if err else f"saved {root / a.id}.yaml", file=sys.stderr if err else sys.stdout)
        return 2 if err else 0
    if a.cmd == "pick":
        known = {n["id"]: n for n in notes}
        a.pick = None if a.pick == "none" else a.pick
        for m in filter(None, (a.pick, a.runner_up)):
            if m not in known or is_private(known[m]):
                print(f"[model-note] {m}: no note that the page can show", file=sys.stderr)
                return 2
        picks = _read(root / PICKS) if (root / PICKS).exists() else {}
        if not isinstance(picks, dict):
            print(f"[model-note] {PICKS} doesn't parse; fix it first", file=sys.stderr)
            return 2
        picks[a.job] = {"pick": a.pick, "runner_up": a.runner_up, "reason": a.reason,
                        "runner_up_reason": a.runner_up_reason, "source": a.source, "date": a.date}
        _write(root / PICKS, picks)
        print(f"{a.job}: {a.pick or 'no pick yet'}")
        return 0
    if a.cmd == "show":
        path = root / f"{a.id}.yaml"
        if not _ID.match(a.id) or not path.exists():
            print(f"[model-note] no note {a.id}", file=sys.stderr)
            return 2
        print(path.read_text(encoding="utf-8"), end="")
        return 0
    if a.cmd == "list":
        for n in notes:
            if a.job in (None, n["job"], *(n.get("also") or [])):
                print(f"{n['id']:44} {n['job']:16} {n['status']:13} {n['tested']:7}"
                      + (" private" if is_private(n) else ""))
    for name, problems in bad.items():
        print(f"[model-note] {name}: {'; '.join(problems)}", file=sys.stderr)
    if a.cmd == "check" and not bad:
        print(f"{len(notes)} notes, no mistakes")
    return 1 if bad else 0
