"""Tests for bin/_autopush_frontmatter_repair.py + its wiring in bin/alice-mind-autopush.

Covers:
  - each mechanical repair rule (quote scalar / flow / list item, orphan
    wikilinks → references, ragged list re-indent)
  - ambiguous input is NOT repaired (quarantine path)
  - the body is never touched
  - lock respect: a held .<name>.lock → quarantine, file untouched, no wait
  - quarantine state + chronic surface after N cycles (once)
  - end-to-end: the real autopush script commits good + repaired files and
    leaves the unfixable one out, with the hook still a pure validator
"""

from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

_BIN = Path(__file__).resolve().parent.parent / "bin"
_spec = importlib.util.spec_from_file_location(
    "_autopush_frontmatter_repair", _BIN / "_autopush_frontmatter_repair.py"
)
assert _spec is not None and _spec.loader is not None
rep = importlib.util.module_from_spec(_spec)
sys.modules["_autopush_frontmatter_repair"] = rep
_spec.loader.exec_module(rep)


def _doc(fm: str, body: str = "# Body\n\nkey: value: not frontmatter\n") -> str:
    return "---\n" + textwrap.dedent(fm).lstrip("\n") + "---\n" + body


def _fm(text: str) -> dict:
    split = rep.split_frontmatter(text)
    assert split is not None
    return yaml.safe_load("".join(split[1]))


# ---------------------------------------------------------------------------
# repair_text — rules
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("title: Re: foo bar", "Re: foo bar"),
        ("title: 2026-08-09: something happened", "2026-08-09: something happened"),
        ("title: `vault_lock` is advisory", "`vault_lock` is advisory"),
        ("title: 'Jason's plan'", "Jason's plan"),
        ("title: *arr-stack notes", "*arr-stack notes"),
        ("title: @alice mention", "@alice mention"),
        ('title: "Re: X" — follow-up: y', '"Re: X" — follow-up: y'),
    ],
)
def test_quote_scalar(line: str, expected: str) -> None:
    text = _doc(f"{line}\ncreated: 2026-12-22\n")
    result = rep.repair_text(text)
    assert result.ok and result.new_text is not None
    fm = _fm(result.new_text)
    assert fm["title"] == expected
    assert str(fm["created"]) == "2026-12-22"
    [r] = result.repairs
    assert (r.field, r.rule, r.before) == ("title", "quote-scalar", line)


def test_flow_list_elements_quoted() -> None:
    text = _doc("related: [[[a]] — note, [[b]], plain]\n")
    result = rep.repair_text(text)
    assert result.ok and result.new_text
    assert _fm(result.new_text)["related"] == ["[[a]] — note", "[[b]]", "plain"]


def test_bare_wikilink_csv_becomes_list() -> None:
    result = rep.repair_text(_doc("related: [[a]], [[b|alias, x]]\n"))
    assert result.ok and result.new_text
    assert _fm(result.new_text)["related"] == ["[[a]]", "[[b|alias, x]]"]


def test_block_list_item_quoted() -> None:
    result = rep.repair_text(_doc('related:\n  - "[[a]]"\n  - [[b]] — why: because\n'))
    assert result.ok and result.new_text
    assert _fm(result.new_text)["related"] == ["[[a]]", "[[b]] — why: because"]
    assert result.repairs[0].rule == "quote-list-item"


def test_orphan_wikilinks_move_to_new_references_key() -> None:
    result = rep.repair_text(_doc('title: x\nrelated: [[a]]\n- [[b]]\n- "[[c]]"\n'))
    assert result.ok and result.new_text
    fm = _fm(result.new_text)
    assert fm["references"] == ["[[b]]", "[[c]]"]
    assert fm["title"] == "x"
    assert result.repairs[0].rule == "move-orphan-wikilinks"


def test_orphan_wikilinks_append_to_existing_references() -> None:
    result = rep.repair_text(_doc('references:\n  - "[[z]]"\ntitle: x\n- [[b]]\n'))
    assert result.ok and result.new_text
    assert _fm(result.new_text)["references"] == ["[[z]]", "[[b]]"]


def test_ragged_list_reindented() -> None:
    result = rep.repair_text(_doc('related:\n  - "[[a]]"\n- "[[b]]"\n'))
    assert result.ok and result.new_text
    assert _fm(result.new_text)["related"] == ["[[a]]", "[[b]]"]
    assert result.repairs[0].rule == "reindent-list-items"


def test_multiple_fields_repaired_in_one_pass() -> None:
    result = rep.repair_text(_doc("title: a: b\nsummary: c: d\ntags: [x]\n"))
    assert result.ok and result.new_text
    fm = _fm(result.new_text)
    assert (fm["title"], fm["summary"], fm["tags"]) == ("a: b", "c: d", ["x"])
    assert [r.field for r in result.repairs] == ["title", "summary"]


# ---------------------------------------------------------------------------
# repair_text — refusals (→ quarantine) and invariants
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "fm",
    [
        'title: "Re: "foo" bar"\n',  # double-quoted with inner quotes: ambiguous
        "title: x\n- some free text\n",  # orphan item that is not a wikilink
        "references: [a]\ntitle: x\n- [[b]]\n",  # flow references: merge would guess
        "tags: [a, 'b, c]\n",  # quoted flow element — no quote-aware guessing
        "meta: {a: b: c}\n",  # flow mapping
    ],
)
def test_ambiguous_is_not_repaired(fm: str) -> None:
    result = rep.repair_text(_doc(fm))
    assert not result.ok
    assert result.new_text is None
    assert result.error


def test_missing_closing_delimiter_not_repaired() -> None:
    result = rep.repair_text("---\ntitle: a: b\n# body\n")
    assert not result.ok and result.new_text is None


def test_valid_and_no_frontmatter_untouched() -> None:
    assert rep.repair_text(_doc("title: fine\n")).new_text is None
    assert rep.repair_text("# no frontmatter: here\n").new_text is None


def test_block_scalar_content_never_touched() -> None:
    fm = "summary: |\n  - foo: bar: baz\n  title: q: r\ntitle: a: b\n"
    result = rep.repair_text(_doc(fm))
    assert result.ok and result.new_text
    assert _fm(result.new_text)["summary"] == "- foo: bar: baz\ntitle: q: r\n"
    assert [r.field for r in result.repairs] == ["title"]


def test_body_is_byte_identical() -> None:
    body = (
        "\n# Heading: with colon\n- [[orphan-looking]] body item\n---\nmore: stuff\r\n"
    )
    text = _doc("title: a: b\n", body=body)
    result = rep.repair_text(text)
    assert result.new_text is not None
    assert result.new_text.endswith("---\n" + body)
    assert result.new_text.split("---\n", 2)[2] == text.split("---\n", 2)[2]


def test_crlf_line_endings_preserved() -> None:
    text = "---\r\ntitle: a: b\r\ntags: [x]\r\n---\r\nbody\r\n"
    result = rep.repair_text(text)
    assert result.new_text == '---\r\ntitle: "a: b"\r\ntags: [x]\r\n---\r\nbody\r\n'


def test_repair_is_idempotent() -> None:
    first = rep.repair_text(_doc("title: a: b\nrelated: [[a]]\n- [[b]]\n"))
    assert first.new_text
    assert rep.repair_text(first.new_text).new_text is None


# ---------------------------------------------------------------------------
# run() against a real git repo
# ---------------------------------------------------------------------------
def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture()
def vault(tmp_path: Path) -> Path:
    repo = tmp_path / "vault"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / ".gitignore").write_text("inner/state/\n.*.lock\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    return repo


def _write(repo: Path, rel: str, text: str) -> Path:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    return p


def _staged(repo: Path) -> set[str]:
    return set(_git(repo, "diff", "--cached", "--name-only").split())


def test_run_repairs_restages_and_quarantines(vault: Path) -> None:
    _write(vault, "good.md", _doc("title: fine\n"))
    _write(vault, "fixable.md", _doc("title: Re: thing\n"))
    _write(vault, "broken.md", _doc("title: x\n- free text orphan\n"))
    _git(vault, "add", "-A")

    assert rep.run(vault) == 0

    assert _staged(vault) == {"good.md", "fixable.md"}
    assert (vault / "fixable.md").read_text().startswith('---\ntitle: "Re: thing"\n')
    # Staged blob == repaired working tree.
    assert _git(vault, "show", ":fixable.md") == (vault / "fixable.md").read_text()
    # Quarantined file is untouched on disk and listed.
    assert "free text orphan" in (vault / "broken.md").read_text()
    log = [json.loads(x) for x in (vault / rep.REPAIR_LOG_REL).read_text().splitlines()]
    actions = {(r["action"], r["file"]) for r in log}
    assert actions == {("repaired", "fixable.md"), ("quarantined", "broken.md")}
    repaired = next(r for r in log if r["action"] == "repaired")
    assert repaired["field"] == "title"
    assert repaired["before"] == "title: Re: thing"
    assert repaired["after"] == 'title: "Re: thing"'


def test_run_uses_repo_linter_when_present(vault: Path) -> None:
    # A stricter repo linter that rejects anything mentioning FORBIDDEN —
    # proves "passes the existing lint" is checked with the repo's own script.
    _write(
        vault,
        "scripts/lint_markdown.py",
        "from pathlib import Path\n"
        "def lint_frontmatter(path):\n"
        "    t = Path(path).read_text()\n"
        "    return [f'{path}: bad'] if 'FORBIDDEN' in t or ': b:' in t else []\n",
    )
    _write(vault, "a.md", _doc("title: FORBIDDEN\n"))
    _git(vault, "add", "-A")
    rep.run(vault)
    assert "a.md" not in _staged(vault)


def test_locked_file_is_quarantined_without_waiting(vault: Path) -> None:
    target = _write(vault, "notes/locked.md", _doc("title: a: b\n"))
    sidecar = target.parent / ".locked.md.lock"
    sidecar.touch()
    _git(vault, "add", "-A")
    fd = os.open(sidecar, os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        rep.run(vault)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    assert "notes/locked.md" not in _staged(vault)
    assert target.read_text() == _doc("title: a: b\n")  # not mutated under a worker
    state = json.loads((vault / rep.QUARANTINE_STATE_REL).read_text())
    assert "lock" in state["notes/locked.md"]["last_error"]


def test_dry_run_changes_nothing(vault: Path) -> None:
    _write(vault, "fixable.md", _doc("title: Re: thing\n"))
    _git(vault, "add", "-A")
    rep.run(vault, dry_run=True)
    assert (vault / "fixable.md").read_text() == _doc("title: Re: thing\n")
    assert not (vault / rep.REPAIR_LOG_REL).exists()


def test_chronic_quarantine_surfaces_once_then_resets(vault: Path) -> None:
    broken = _write(vault, "broken.md", _doc("title: x\n- free text orphan\n"))
    for _ in range(3):
        _git(vault, "add", "-A")
        rep.run(vault, alert_after=2)
    surfaces = list(
        (vault / rep.SURFACE_DIR_REL).glob("*-autopush-chronic-quarantine.md")
    )
    assert len(surfaces) == 1  # cycle 2 alerts; cycle 3 doesn't re-alert
    surface_text = surfaces[0].read_text()
    assert "broken.md" in surface_text
    assert rep.repair_text(surface_text).ok  # the alert's own frontmatter is valid
    state = json.loads((vault / rep.QUARANTINE_STATE_REL).read_text())
    assert state["broken.md"]["cycles"] == 3 and state["broken.md"]["alerted"]
    log = [json.loads(x) for x in (vault / rep.REPAIR_LOG_REL).read_text().splitlines()]
    assert sum(r["action"] == "chronic" for r in log) == 1

    broken.write_text(_doc("title: fixed by hand\n"))
    _git(vault, "add", "-A")
    rep.run(vault, alert_after=2)
    assert json.loads((vault / rep.QUARANTINE_STATE_REL).read_text()) == {}


# ---------------------------------------------------------------------------
# End-to-end through bin/alice-mind-autopush
# ---------------------------------------------------------------------------
_HOOK = """#!/usr/bin/env bash
set -euo pipefail
staged=$(git diff --cached --name-only --diff-filter=ACMR | grep -E '\\.md$' || true)
[[ -z "$staged" ]] && exit 0
printf '%s\\n' "$staged" | python3 -c '
import sys, yaml
bad = 0
for p in sys.stdin.read().split():
    t = open(p).read()
    if t.startswith("---\\n"):
        try:
            yaml.safe_load(t.split("---\\n", 2)[1])
        except yaml.YAMLError as e:
            print(p, e, file=sys.stderr); bad = 1
sys.exit(bad)
'
"""


@pytest.mark.skipif(shutil.which("flock") is None, reason="needs util-linux flock")
def test_autopush_script_end_to_end(tmp_path: Path, vault: Path) -> None:
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", str(remote))
    _git(vault, "remote", "add", "origin", str(remote))
    _git(vault, "push", "-q", "-u", "origin", "master")
    hook = _write(vault, ".githooks/pre-commit", _HOOK)
    hook.chmod(0o755)
    _git(vault, "config", "core.hooksPath", ".githooks")
    _git(vault, "add", "-A")
    _git(vault, "commit", "-qm", "hook")
    _git(vault, "push", "-q")

    _write(vault, "good.md", _doc("title: fine\n"))
    _write(vault, "fixable.md", _doc("title: Re: thing\n"))
    _write(vault, "broken.md", _doc("title: x\n- free text orphan\n"))

    env = {**os.environ, "REPO": str(vault)}
    proc = subprocess.run(
        [str(_BIN / "alice-mind-autopush")], env=env, capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stderr
    assert "1 repaired, 1 quarantined" in proc.stderr

    committed = set(_git(vault, "show", "--name-only", "--format=", "HEAD").split())
    assert committed == {"good.md", "fixable.md"}
    assert _git(vault, "rev-parse", "HEAD") == _git(vault, "rev-parse", "origin/master")
    assert _git(vault, "status", "--porcelain").strip() == "?? broken.md"
    assert not (vault / "inner/state/auto-commit-failures.jsonl").exists()


def test_quoted_wikilink_with_annotation_unwraps_inner_quotes() -> None:
    # Seen in calibration: the writer quoted the link, then appended a note.
    result = rep.repair_text(
        _doc('related:\n  - "[[a-design]]" — umbrella + changelog\n')
    )
    assert result.ok and result.new_text
    assert _fm(result.new_text)["related"] == ["[[a-design]] — umbrella + changelog"]


def test_ragged_list_with_items_needing_quotes() -> None:
    # Calibration case: one dedented item among annotated, quoted links.
    fm = (
        "related:\n"
        '  - "[[a]]" — first\n'
        '- "[[b]]" — dedented\n'
        '  - "[[c]]"\n'
        "created: 2026-05-09\n"
    )
    result = rep.repair_text(_doc(fm))
    assert result.ok and result.new_text
    assert _fm(result.new_text)["related"] == [
        "[[a]] — first",
        "[[b]] — dedented",
        "[[c]]",
    ]


def test_repo_linter_import_writes_no_bytecode(vault: Path) -> None:
    _write(
        vault,
        "scripts/lint_markdown.py",
        "def lint_frontmatter(path):\n    return []\n",
    )
    rep._load_repo_linter(vault)
    assert not (vault / "scripts" / "__pycache__").exists()
