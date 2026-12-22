#!/usr/bin/env python3
"""Autopush frontmatter repair + quarantine step for alice-mind.

Runs from ``bin/alice-mind-autopush`` AFTER ``git add -A`` and BEFORE
``git commit``. The alice-mind pre-commit hook stays a pure validator; this
step is the explicit, logged repair pass the hook never does.

For each staged markdown file whose YAML frontmatter fails to parse:

1. **Repair** — apply a small set of mechanical, deterministic,
   line-local fixes (see ``repair_text``). Only the frontmatter block is
   rewritten; the body is verified byte-identical before anything is
   written. The repaired block must re-parse AND pass the repo's own
   ``scripts/lint_markdown.py::lint_frontmatter``. Every change is logged
   as ``file / field / before / after``.
2. **Quarantine** — anything still invalid (or locked by a worker, or
   ambiguous) is unstaged and listed so the rest of the commit proceeds.
   A file that stays quarantined for ``ALERT_AFTER_CYCLES`` consecutive
   autopush cycles (~2h at the 15-min timer) produces one surface in
   ``inner/surface/`` plus a ``chronic`` record in the repair log.

Never waits on a lock: if a worker holds ``.<name>.lock`` (the
``alice_thinking.vault_lock`` sidecar convention), the file is quarantined
for this cycle only.

Design: cortex-memory/research/2026-12-22-autopush-frontmatter-resilience-design.md
(deviation: repair lives here, not in the hook).
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as _dt
import fcntl
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

import yaml

ALERT_AFTER_CYCLES = 8  # ~2h at the 15-min autopush cadence
REPAIR_LOG_REL = "inner/state/frontmatter-repairs.jsonl"
QUARANTINE_STATE_REL = "inner/state/frontmatter-quarantine.json"
SURFACE_DIR_REL = "inner/surface"
DELIM = "---"
MD_SUFFIXES = (".md", ".markdown")

_TOP_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_\-]*)[ \t]*:(?:[ \t]+(.*?))?[ \t]*$")
_ITEM_RE = re.compile(r"^([ \t]*)-[ \t]+(.*?)[ \t]*$")
_WIKILINK_RE = re.compile(r"^\[\[[^\[\]\n]+\]\]$")
_QUOTED_LINK_ANNOTATED_RE = re.compile(r"""^(["'])(\[\[[^\[\]"'\n]+\]\])\1(\s+\S.*)$""")
_WIKILINK_CSV_RE = re.compile(
    r"^\[\[[^\[\]]+\]\](?:[ \t]*,[ \t]*\[\[[^\[\]]+\]\])+[ \t]*,?$"
)


# ---------------------------------------------------------------------------
# Data shapes
# ---------------------------------------------------------------------------
@dataclass
class Repair:
    field: str
    rule: str
    before: str
    after: str


@dataclass
class RepairResult:
    ok: bool  # True == text is (now) valid
    new_text: Optional[str]  # None when unchanged or unrepairable
    repairs: list[Repair] = field(default_factory=list)
    error: Optional[str] = None  # remaining parse error when not ok


# ---------------------------------------------------------------------------
# Frontmatter split (mirrors scripts/lint_markdown.py::extract_frontmatter)
# ---------------------------------------------------------------------------
def split_frontmatter(text: str) -> Optional[tuple[list[str], list[str], list[str]]]:
    """Return (head, fm_lines, tail) with keepends, or None if no frontmatter.

    ``head`` is the opening delimiter line, ``tail`` starts at the closing
    delimiter (so ``"".join(tail)`` is the closing ``---`` plus the body).
    Missing closing delimiter → ``([open], rest, [])``; such files are never
    repaired (fixing them would mean deciding where the body starts).
    """
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != DELIM:
        return None
    for i in range(1, len(lines)):
        if lines[i].strip() == DELIM:
            return lines[:1], lines[1:i], lines[i:]
    return lines[:1], lines[1:], []


def parse_error(fm_text: str) -> Optional[str]:
    try:
        yaml.safe_load(fm_text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        problem = getattr(exc, "problem", None) or str(exc).splitlines()[0]
        where = f" at line {mark.line + 2}" if mark is not None else ""
        return f"YAML frontmatter invalid{where}: {problem}"
    return None


def _isolated_ok(snippet: str) -> bool:
    try:
        yaml.safe_load(snippet)
        return True
    except yaml.YAMLError:
        return False


def _eol(line: str) -> str:
    return line[len(line.rstrip("\r\n")) :] or "\n"


def _quote(value: str) -> Optional[str]:
    """Double-quote ``value`` as a YAML scalar; None if it would not round-trip."""
    quoted = json.dumps(value, ensure_ascii=False)
    try:
        if yaml.safe_load(f"k: {quoted}\n") != {"k": value}:
            return None
    except yaml.YAMLError:
        return None
    return quoted


def _scalar_text(raw: str) -> Optional[str]:
    """Decide the literal string a broken scalar meant. None == ambiguous.

    * ``"[[x]]" — note`` — quoted wikilink + annotation → ``[[x]] — note``.
    * ``'Jason's note'`` — single-quoted whose only inner quotes are
      apostrophes (word'word) → the inner text.
    * ``"..."`` wrapped in double quotes but still invalid (inner quotes /
      bad escapes) → ambiguous, quarantine.
    * Everything else → the raw text verbatim (stray quotes included).
    """
    m = _QUOTED_LINK_ANNOTATED_RE.match(raw)
    if m:
        # `"[[x]]" — note`: a quoted wikilink with a trailing annotation.
        # Same reading as the unquoted `[[x]] — note` form.
        return m.group(2) + m.group(3)
    if len(raw) >= 2 and raw[0] == raw[-1] == "'":
        inner = raw[1:-1]
        if all(
            0 < i < len(inner) - 1 and inner[i - 1].isalnum() and inner[i + 1].isalnum()
            for i, ch in enumerate(inner)
            if ch == "'"
        ):
            return inner
        return None
    if len(raw) >= 2 and raw[0] == raw[-1] == '"':
        return None
    return raw


def _split_flow(inner: str) -> Optional[list[str]]:
    """Split flow-sequence contents on depth-0 commas; None if unbalanced/quoted."""
    if '"' in inner or "'" in inner:
        # Quote-aware splitting is where guesses start; leave to a human.
        return None
    parts: list[str] = []
    depth = 0
    cur: list[str] = []
    for ch in inner:
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth < 0:
                return None
        if ch == "," and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if depth != 0:
        return None
    parts.append("".join(cur).strip())
    if parts and parts[-1] == "":
        parts.pop()  # tolerate a trailing comma
    if not parts or any(p == "" for p in parts):
        return None
    return parts


def _flow_element(elem: str) -> Optional[str]:
    """Render one flow-seq element: keep valid plain scalars, quote the rest."""
    if not _WIKILINK_RE.match(elem) and _isolated_ok(f"k: [{elem}]\n"):
        try:
            val = yaml.safe_load(f"k: [{elem}]\n")["k"]
        except (yaml.YAMLError, TypeError, KeyError):
            return None
        if (
            isinstance(val, list)
            and len(val) == 1
            and not isinstance(val[0], (list, dict))
        ):
            return elem
    return _quote(elem)


def _is_continuation(lines: list[str], idx: int, item_indent: int = -1) -> bool:
    """True if the line after ``idx`` continues the scalar on ``idx``."""
    for nxt in lines[idx + 1 :]:
        if not nxt.strip():
            continue
        indent = len(nxt) - len(nxt.lstrip(" \t"))
        if indent <= item_indent:
            return False
        if indent == 0:
            return False
        if item_indent < 0 and _ITEM_RE.match(nxt):
            return False  # `key:` value followed by an item is an orphan, not a continuation
        return True
    return False


def _block_scalar_lines(lines: list[str]) -> set[int]:
    """Indices of lines that belong to a ``key: |`` / ``key: >`` block scalar."""
    inside: set[int] = set()
    active = False
    for idx, line in enumerate(lines):
        bare = line.rstrip("\r\n")
        if active and (not bare.strip() or bare[0] in " \t"):
            inside.add(idx)
            continue
        active = False
        m = _TOP_KEY_RE.match(bare)
        if m and m.group(2) and m.group(2)[0] in "|>":
            active = True
    return inside


# ---------------------------------------------------------------------------
# Structural rules (runs of block-sequence items)
# ---------------------------------------------------------------------------
def _item_text(line: str) -> Optional[str]:
    m = _ITEM_RE.match(line.rstrip("\r\n"))
    return m.group(2) if m else None


def _scalar_item(text: str) -> bool:
    """A single-line list item that is plainly a scalar (no nested mapping/list)."""
    if _unquote_wikilink(text) is not None:
        return True
    if text.endswith(":"):
        return False
    if not _isolated_ok(f"- {text}\n"):
        # Broken but quotable as one scalar (quote-list-item will fix it).
        return _scalar_text(text) is not None
    val = yaml.safe_load(f"- {text}\n")[0]
    return not isinstance(val, (list, dict))


def _unquote_wikilink(text: str) -> Optional[str]:
    t = text
    if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'":
        t = t[1:-1]
    return t if _WIKILINK_RE.match(t) else None


def _fix_item_runs(lines: list[str], repairs: list[Repair]) -> Optional[list[str]]:
    """Re-indent ragged lists; move orphan wikilink items into ``references:``.

    Returns new lines, or None if an orphan run is not purely wikilinks
    (ambiguous → quarantine).
    """
    out: list[str] = []
    orphans: list[str] = []
    orphan_before: list[str] = []
    i = 0
    current_key: Optional[str] = None
    current_key_line = ""
    current_key_has_value = False
    in_block = _block_scalar_lines(lines)
    while i < len(lines):
        line = lines[i]
        bare = line.rstrip("\r\n")
        if i in in_block:
            out.append(line)
            i += 1
            continue
        km = _TOP_KEY_RE.match(bare)
        if km:
            current_key = km.group(1)
            current_key_has_value = bool(km.group(2))
            current_key_line = bare
            out.append(line)
            i += 1
            continue
        if _ITEM_RE.match(bare) and current_key is not None:
            # Collect the maximal run of item lines (blank lines allowed inside).
            j = i
            run: list[int] = []
            while j < len(lines):
                b = lines[j].rstrip("\r\n")
                if not b.strip():
                    j += 1
                    continue
                if _ITEM_RE.match(b):
                    run.append(j)
                    j += 1
                    continue
                break
            # A deeper-indented non-item line means nested content; don't touch.
            nested = (
                j < len(lines)
                and bool(lines[j].strip())
                and not _TOP_KEY_RE.match(lines[j].rstrip("\r\n"))
                and lines[j].strip() != DELIM
            )
            run_text = "".join(lines[k].rstrip("\r\n") + "\n" for k in run)
            if nested or _isolated_ok(current_key_line + "\n" + run_text):
                # Nested content, or the run is already valid YAML where it
                # sits (e.g. a plain-scalar continuation) — not ours to move.
                out.extend(lines[i:j])
                i = j
                continue
            if current_key_has_value:
                # Orphan items after `key: value`. Only pure wikilinks move.
                links = [_unquote_wikilink(_item_text(lines[k]) or "") for k in run]
                if any(link is None for link in links):
                    return None
                orphans.extend(link for link in links if link is not None)
                orphan_before.extend(lines[k].rstrip("\r\n") for k in run)
                # Drop the run (and interleaved blanks) from this position.
                i = j
                continue
            # Items under `key:` — normalise ragged indentation to the first item's.
            indents = {len(lines[k]) - len(lines[k].lstrip(" \t")) for k in run}
            simple = all(_scalar_item(_item_text(lines[k]) or "") for k in run)
            if len(indents) > 1 and simple:
                first = lines[run[0]]
                target = first[: len(first) - len(first.lstrip(" \t"))]
                before = "".join(lines[k].rstrip("\r\n") + "\n" for k in run).rstrip(
                    "\n"
                )
                new_lines = list(lines[i:j])
                for k in run:
                    new_lines[k - i] = target + lines[k].lstrip(" \t")
                out.extend(new_lines)
                after = "\n".join(nl.rstrip("\r\n") for nl in new_lines if nl.strip())
                repairs.append(
                    Repair(current_key, "reindent-list-items", before, after)
                )
            else:
                out.extend(lines[i:j])
            i = j
            continue
        out.append(line)
        i += 1

    if not orphans:
        return out

    eol = _eol(lines[0]) if lines else "\n"
    # Append to an existing block-style `references:` list, else create one.
    ref_idx = next(
        (k for k, ln in enumerate(out) if ln.rstrip("\r\n").rstrip() == "references:"),
        None,
    )
    if ref_idx is None and any(ln.startswith("references:") for ln in out):
        return None  # flow-style / scalar references — merging would be a guess
    new_items = [f'  - "{link}"{eol}' for link in orphans]
    if ref_idx is None:
        if out and not out[-1].endswith(("\n", "\r")):
            out[-1] = out[-1] + eol
        out.extend([f"references:{eol}", *new_items])
    else:
        k = ref_idx + 1
        while k < len(out) and (
            _ITEM_RE.match(out[k].rstrip("\r\n")) or not out[k].strip()
        ):
            k += 1
        out[k:k] = new_items
    repairs.append(
        Repair(
            "references",
            "move-orphan-wikilinks",
            "\n".join(orphan_before),
            "references:\n" + "".join(new_items).rstrip("\n").replace(eol, "\n"),
        )
    )
    return out


# ---------------------------------------------------------------------------
# Line rules
# ---------------------------------------------------------------------------
def _fix_lines(lines: list[str], repairs: list[Repair]) -> list[str]:
    out = list(lines)
    current_key = ""
    in_block = _block_scalar_lines(lines)
    for idx, line in enumerate(lines):
        if idx in in_block:
            continue
        bare = line.rstrip("\r\n")
        eol = _eol(line)
        km = _TOP_KEY_RE.match(bare)
        if km:
            key, raw = km.group(1), km.group(2)
            current_key = key
            if not raw or raw[0] in "|>" or _isolated_ok(f"{key}: {raw}\n"):
                continue
            if _is_continuation(lines, idx):
                continue
            if raw[0] == "[" or _WIKILINK_CSV_RE.match(raw):
                new = _fix_flow(key, raw)
                rule = "quote-flow-elements"
            elif raw[0] == "{":
                continue
            else:
                text = _scalar_text(raw)
                q = _quote(text) if text is not None else None
                new = f"{key}: {q}" if q is not None else None
                rule = "quote-scalar"
            if new is not None and _isolated_ok(new + "\n"):
                out[idx] = new + eol
                repairs.append(Repair(key, rule, bare, new))
            continue
        im = _ITEM_RE.match(bare)
        if im and current_key:
            indent, raw = im.group(1), im.group(2)
            if not raw or _isolated_ok(f"- {raw}\n"):
                continue
            if _is_continuation(lines, idx, item_indent=len(indent)):
                continue
            text = _scalar_text(raw)
            q = _quote(text) if text is not None else None
            if q is None:
                continue
            new = f"{indent}- {q}"
            out[idx] = new + eol
            repairs.append(Repair(current_key, "quote-list-item", bare, new))
    return out


def _flow_parts(raw: str) -> Optional[list[str]]:
    if _WIKILINK_CSV_RE.match(raw):
        # bare `[[a]], [[b]]` — a list of wikilinks missing its brackets
        return re.findall(r"\[\[[^\[\]]+\]\]", raw)
    if raw[0] == "[":
        if not raw.endswith("]"):
            return None
        return _split_flow(raw[1:-1])
    return None


def _fix_flow(key: str, raw: str) -> Optional[str]:
    parts = _flow_parts(raw)
    if not parts:
        return None
    rendered = [_flow_element(p) for p in parts]
    if any(r is None for r in rendered):
        return None
    return f"{key}: [{', '.join(r for r in rendered if r is not None)}]"


# ---------------------------------------------------------------------------
# Meaning checks
# ---------------------------------------------------------------------------
def _top_keys(lines: list[str]) -> list[str]:
    keys = []
    for ln in lines:
        m = _TOP_KEY_RE.match(ln.rstrip("\r\n"))
        if m:
            keys.append(m.group(1))
    return keys


def _meaning_violations(
    old_fm: list[str], new_doc: Any, repairs: list[Repair]
) -> list[str]:
    """Post-conditions every repair must satisfy (empty list == meaning kept)."""
    problems: list[str] = []
    if not isinstance(new_doc, dict):
        return ["repaired frontmatter is not a mapping"]
    expected = set(_top_keys(old_fm))
    if any(r.rule == "move-orphan-wikilinks" for r in repairs):
        expected.add("references")
    if set(map(str, new_doc.keys())) != expected:
        problems.append(
            f"top-level keys changed: {sorted(expected ^ set(map(str, new_doc)))}"
        )
    for r in repairs:
        val = new_doc.get(r.field)
        if r.rule == "quote-scalar":
            raw = _TOP_KEY_RE.match(r.before)
            want = _scalar_text(raw.group(2)) if raw else None
            if val != want:
                problems.append(f"{r.field}: parsed {val!r} != literal {want!r}")
        elif r.rule == "quote-flow-elements":
            raw = _TOP_KEY_RE.match(r.before)
            parts = _flow_parts(raw.group(2)) if raw and raw.group(2) else None
            if not isinstance(val, list) or parts is None or len(val) != len(parts):
                problems.append(f"{r.field}: flow list element count changed")
            else:
                for part, got in zip(parts, val):
                    if got != part and not (
                        _isolated_ok(f"k: [{part}]\n")
                        and [got] == yaml.safe_load(f"k: [{part}]\n")["k"]
                    ):
                        problems.append(f"{r.field}: element {part!r} became {got!r}")
        elif r.rule == "quote-list-item":
            want = _scalar_text(_item_text(r.before) or "")
            if not isinstance(val, list) or want not in val:
                problems.append(f"{r.field}: item {want!r} missing after repair")
        elif r.rule == "move-orphan-wikilinks":
            links = [
                _unquote_wikilink(_item_text(b) or "") for b in r.before.splitlines()
            ]
            if not isinstance(val, list) or any(link not in val for link in links):
                problems.append("references: orphan wikilinks not all present")
        elif r.rule == "reindent-list-items":
            if not isinstance(val, list):
                problems.append(f"{r.field}: not a list after re-indent")
    return problems


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------
def repair_text(text: str) -> RepairResult:
    """Repair the frontmatter of ``text``. Never alters the body."""
    split = split_frontmatter(text)
    if split is None:
        return RepairResult(ok=True, new_text=None)
    head, fm, tail = split
    err = parse_error("".join(fm))
    if not tail:
        return RepairResult(ok=err is None, new_text=None, error=err or None)
    if err is None:
        return RepairResult(ok=True, new_text=None)

    repairs: list[Repair] = []
    staged = _fix_item_runs(fm, repairs)
    if staged is None:
        return RepairResult(
            ok=False, new_text=None, error=err + " (ambiguous orphan list)"
        )
    staged = _fix_lines(staged, repairs)
    new_err = parse_error("".join(staged))
    if new_err is not None:
        return RepairResult(ok=False, new_text=None, repairs=[], error=new_err)
    problems = _meaning_violations(fm, yaml.safe_load("".join(staged)), repairs)
    if problems:
        return RepairResult(ok=False, new_text=None, error="; ".join(problems))
    new_text = "".join(head) + "".join(staged) + "".join(tail)
    # Body invariant: everything from the closing delimiter on is byte-identical.
    assert new_text.endswith("".join(tail))
    return RepairResult(ok=True, new_text=new_text, repairs=repairs)


# ---------------------------------------------------------------------------
# Filesystem / git plumbing
# ---------------------------------------------------------------------------
def _load_repo_linter(repo: Path) -> Callable[[Path], list[str]]:
    """Use the repo's own linter so 'passes the existing lint' is literal."""
    script = repo / "scripts" / "lint_markdown.py"
    if script.is_file():
        spec = importlib.util.spec_from_file_location(
            "_alice_mind_lint_markdown", script
        )
        if spec and spec.loader:
            mod = importlib.util.module_from_spec(spec)
            # Don't drop a .pyc into the vault: alice-mind tracks
            # scripts/__pycache__/, so a rewrite would dirty the tree.
            prev, sys.dont_write_bytecode = sys.dont_write_bytecode, True
            try:
                spec.loader.exec_module(mod)
            finally:
                sys.dont_write_bytecode = prev
            return mod.lint_frontmatter  # type: ignore[no-any-return]

    def _fallback(path: Path) -> list[str]:
        split = split_frontmatter(path.read_text(encoding="utf-8"))
        if split is None:
            return []
        err = parse_error("".join(split[1]))
        return [f"{path}: {err}"] if err else []

    return _fallback


@contextlib.contextmanager
def _try_vault_lock(path: Path) -> Iterator[bool]:
    """Non-blocking exclusive flock on ``.<name>.lock``. Yields False if held."""
    sidecar = path.parent / f".{path.name}.lock"
    if not sidecar.exists():
        yield True  # nobody has ever locked it; nothing to respect
        return
    try:
        fd = os.open(sidecar, os.O_RDWR)
    except OSError:
        yield False
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _atomic_write(path: Path, text: str) -> None:
    mode = path.stat().st_mode & 0o7777
    fd, tmp = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".repair.tmp", dir=path.parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _git(repo: Path, *args: str, input_: Optional[bytes] = None) -> bytes:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, input=input_
    ).stdout


def staged_markdown(repo: Path) -> list[str]:
    out = _git(repo, "diff", "--cached", "--name-only", "-z", "--diff-filter=ACMR")
    return [
        p
        for p in out.decode("utf-8").split("\0")
        if p and p.lower().endswith(MD_SUFFIXES)
    ]


def _git_paths(repo: Path, args: list[str], paths: list[str]) -> None:
    for i in range(0, len(paths), 500):
        _git(repo, *args, "--", *paths[i : i + 500])


@dataclass
class FileOutcome:
    path: str
    action: str  # "repaired" | "quarantined"
    error: Optional[str] = None
    repairs: list[Repair] = field(default_factory=list)


def process_file(
    repo: Path, rel: str, lint: Callable[[Path], list[str]], dry_run: bool
) -> Optional[FileOutcome]:
    """Return None for clean files, else the repair/quarantine outcome."""
    path = repo / rel
    if not lint(path):
        return None
    with _try_vault_lock(path) as got:
        if not got:
            return FileOutcome(
                rel, "quarantined", "vault lock held by a worker; retry next cycle"
            )
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            return FileOutcome(rel, "quarantined", f"unreadable: {exc}")
        result = repair_text(text)
        if result.new_text is None:
            errs = lint(path)
            return FileOutcome(
                rel, "quarantined", result.error or "; ".join(errs) or "invalid"
            )
        if dry_run:
            return FileOutcome(rel, "repaired", None, result.repairs)
        _atomic_write(path, result.new_text)
        remaining = lint(path)
        if remaining:
            _atomic_write(path, text)  # restore exactly what the writer produced
            return FileOutcome(
                rel, "quarantined", "repair failed lint: " + "; ".join(remaining)
            )
        return FileOutcome(rel, "repaired", None, result.repairs)


# ---------------------------------------------------------------------------
# Logs, quarantine state, chronic alert
# ---------------------------------------------------------------------------
def _now() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _append_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    if not records:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def update_quarantine_state(
    state_path: Path, quarantined: dict[str, str], now: str, alert_after: int
) -> tuple[dict[str, Any], list[str]]:
    """Advance per-file consecutive-cycle counters. Returns (state, newly_chronic)."""
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            state = {}
    except (OSError, ValueError):
        state = {}
    new_state: dict[str, Any] = {}
    newly_chronic: list[str] = []
    for rel, err in sorted(quarantined.items()):
        prev = state.get(rel) or {}
        entry = {
            "first_quarantined_at": prev.get("first_quarantined_at", now),
            "last_quarantined_at": now,
            "cycles": int(prev.get("cycles", 0)) + 1,
            "last_error": err,
            "alerted": bool(prev.get("alerted", False)),
        }
        if entry["cycles"] >= alert_after and not entry["alerted"]:
            entry["alerted"] = True
            newly_chronic.append(rel)
        new_state[rel] = entry
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps(new_state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    os.replace(tmp, state_path)
    return new_state, newly_chronic


def write_chronic_surface(
    repo: Path, files: list[str], state: dict[str, Any], alert_after: int
) -> Path:
    stamp = _dt.datetime.now().strftime("%Y-%m-%d-%H%M%S")
    path = repo / SURFACE_DIR_REL / f"{stamp}-autopush-chronic-quarantine.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    context = (
        f"{len(files)} vault file(s) have been held out of alice-mind autopush for "
        f">= {alert_after} consecutive cycles: frontmatter is invalid and not "
        "mechanically repairable. Fix by hand; the next cycle commits them."
    )
    lines = [
        DELIM,
        "priority: action",
        f"context: {json.dumps(context, ensure_ascii=False)}",
        "reply_expected: false",
        DELIM,
        "",
        "Autopush quarantine — chronic files (repair pass could not fix these):",
        "",
    ]
    for rel in files:
        e = state.get(rel, {})
        lines.append(
            f"- `{rel}` — since {e.get('first_quarantined_at')}, "
            f"{e.get('cycles')} cycles: {e.get('last_error')}"
        )
    lines += [
        "",
        f"State: `{QUARANTINE_STATE_REL}`. Repair log: `{REPAIR_LOG_REL}`.",
        "",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def run(
    repo: Path, *, dry_run: bool = False, alert_after: int = ALERT_AFTER_CYCLES
) -> int:
    lint = _load_repo_linter(repo)
    now = _now()
    outcomes = [
        o
        for rel in staged_markdown(repo)
        if (o := process_file(repo, rel, lint, dry_run))
    ]
    repaired = [o for o in outcomes if o.action == "repaired"]
    quarantined = {
        o.path: o.error or "invalid" for o in outcomes if o.action == "quarantined"
    }

    for o in repaired:
        for r in o.repairs:
            print(
                f"auto-push: repaired {o.path} [{r.field}] {r.rule}: "
                f"{r.before!r} -> {r.after!r}",
                file=sys.stderr,
            )
    for rel, err in quarantined.items():
        print(f"auto-push: quarantined {rel}: {err}", file=sys.stderr)
    if dry_run:
        return 0

    if repaired:
        _git_paths(repo, ["add"], [o.path for o in repaired])
    if quarantined:
        _git_paths(repo, ["reset", "-q", "HEAD"], list(quarantined))

    records: list[dict[str, Any]] = []
    for o in repaired:
        for r in o.repairs:
            records.append(
                {"ts": now, "action": "repaired", "file": o.path, **asdict(r)}
            )
    for rel, err in quarantined.items():
        records.append({"ts": now, "action": "quarantined", "file": rel, "error": err})
    state, chronic = update_quarantine_state(
        repo / QUARANTINE_STATE_REL, quarantined, now, alert_after
    )
    if chronic:
        surface = write_chronic_surface(repo, chronic, state, alert_after)
        records.append(
            {
                "ts": now,
                "action": "chronic",
                "files": chronic,
                "cycles": alert_after,
                "surface": str(surface.relative_to(repo)),
            }
        )
        print(f"auto-push: chronic quarantine surfaced at {surface}", file=sys.stderr)
    _append_jsonl(repo / REPAIR_LOG_REL, records)
    print(
        f"auto-push: frontmatter pass — {len(repaired)} repaired, "
        f"{len(quarantined)} quarantined",
        file=sys.stderr,
    )
    return 0


def _cli(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", type=Path, required=True)
    ap.add_argument(
        "--dry-run", action="store_true", help="report only; no writes, no git"
    )
    ap.add_argument("--alert-after", type=int, default=ALERT_AFTER_CYCLES)
    args = ap.parse_args(argv)
    return run(args.repo.resolve(), dry_run=args.dry_run, alert_after=args.alert_after)


if __name__ == "__main__":
    raise SystemExit(_cli(sys.argv[1:]))
