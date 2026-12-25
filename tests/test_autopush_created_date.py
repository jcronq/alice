"""Tests for bin/_autopush_created_date.py + its wiring in bin/alice-mind-autopush."""

from __future__ import annotations

import datetime as dt
import fcntl
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType

import pytest

_BIN = Path(__file__).resolve().parent.parent / "bin"


def _load(name: str) -> ModuleType:
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, _BIN / f"{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


rep = _load("_autopush_frontmatter_repair")  # the module under test imports it
guard = _load("_autopush_created_date")

TODAY = dt.date(2026, 12, 24)
NOTE = "cortex-memory/feedback/a.md"


def _utc(stamp: str) -> dt.datetime:
    return dt.datetime.fromisoformat(stamp).replace(tzinfo=dt.timezone.utc)


EVENING = _utc("2026-12-25T00:10")  # 19:10 EST on the 24th
AFTER_MIDNIGHT = _utc("2026-12-25T05:10")  # 00:10 EST on the 25th


def _doc(created: str) -> str:
    return (
        f"---\ntitle: x\ncreated: {created}\nupdated: 2026-12-25\n---\n"
        "# Body\n\ncreated: 2026-12-25\n"
    )


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture(autouse=True)
def new_york(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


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


def _stage(repo: Path, rel: str, text: str) -> Path:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())
    _git(repo, "add", "-A")
    return path


def _log(repo: Path) -> list[dict]:
    path = repo / rep.REPAIR_LOG_REL
    return (
        [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []
    )


# ---------------------------------------------------------------------------
# correct_text
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-12-25", "2026-12-24"),
        ('"2026-12-25"', '"2026-12-24"'),
        ("'2026-12-25'", "'2026-12-24'"),
        ("2026-12-25 01:30 EST", "2026-12-24 01:30 EST"),
        ("2026-12-25T01:30:00", "2026-12-24T01:30:00"),
        ("2026-12-25   # from the source", "2026-12-24   # from the source"),
        ("2027-03-01", "2026-12-24"),
        # 06:00Z on the 25th is 01:00 on the 25th here: still ahead.
        ("2026-12-25T06:00:00Z", "2026-12-24T06:00:00Z"),
    ],
)
def test_only_the_date_part_changes(value: str, expected: str) -> None:
    result = guard.correct_text(_doc(value), TODAY)
    assert result is not None
    assert result[0] == _doc(expected)
    assert result[1:] == (f"created: {value}", f"created: {expected}")


@pytest.mark.parametrize(
    "text",
    [
        _doc("2026-12-24"),
        _doc("2026-12-01"),
        _doc("2026-12-25T00:30:00Z"),  # exact moment: 19:30 on the 24th here
        _doc("2026-12-25 00:30 UTC"),
        _doc("2026-12-24T23:30:00-05:00"),
        _doc("tomorrow"),
        _doc("2026-13-45"),
        _doc("2026-12-251"),
        _doc(""),
        _doc("[2026-12-25]"),
        _doc("2026-12-25\ncreated: 2026-12-25"),  # two of them
        _doc("2026-12-25\nrelated: [[a]], [[b]]"),  # invalid YAML
        "---\ntitle: x\ncreated: 2026-12-25\n",  # frontmatter never closed
        "---\ntitle: x\nsource:\n  created: 2026-12-25\n---\n",  # nested key
        "---\ntitle: x\n---\ncreated: 2026-12-25\n",
        "created: 2026-12-25\n",
        "",
    ],
)
def test_left_alone(text: str) -> None:
    assert guard.correct_text(text, TODAY) is None


# ---------------------------------------------------------------------------
# run() against a real git repo
# ---------------------------------------------------------------------------
def test_evening_note_dated_tomorrow_is_corrected(vault: Path) -> None:
    # CRLF: everything but the date stays byte for byte.
    crlf = _doc("2026-12-25").replace("\n", "\r\n")
    path = _stage(vault, NOTE, crlf)
    guard.run(vault, EVENING)
    expected = crlf.replace("created: 2026-12-25", "created: 2026-12-24", 1).encode()
    assert path.read_bytes() == expected
    staged = subprocess.check_output(["git", "show", f":{NOTE}"], cwd=vault)
    assert staged == expected
    [record] = _log(vault)
    assert record == {
        "ts": "2026-12-24T19:10:00-05:00",
        "file": NOTE,
        "field": "created",
        "rule": "created-date-ahead",
        "before": "created: 2026-12-25",
        "after": "created: 2026-12-24",
        "action": "repaired",
    }


@pytest.mark.parametrize(
    ("now", "created", "expected"),
    [
        (AFTER_MIDNIGHT, "2026-12-25", "2026-12-25"),
        (EVENING, "2026-12-20", "2026-12-20"),
        # Summer: local midnight is 04:00Z, not 05:00Z.
        (_utc("2026-07-02T00:10"), "2026-07-02", "2026-07-01"),
        (_utc("2026-07-02T03:30"), "2026-07-02", "2026-07-01"),
        (_utc("2026-07-02T04:10"), "2026-07-02", "2026-07-02"),
        # The clocks go back on 2026-11-01: midnight is 04:00Z before, 05:00Z after.
        (_utc("2026-11-01T04:10"), "2026-11-01", "2026-11-01"),
        (_utc("2026-11-02T04:10"), "2026-11-02", "2026-11-01"),
        # And forward on 2027-03-14: midnight is 05:00Z before, 04:00Z after.
        (_utc("2027-03-14T04:10"), "2027-03-14", "2027-03-13"),
        (_utc("2027-03-15T04:10"), "2027-03-15", "2027-03-15"),
    ],
)
def test_local_day(vault: Path, now: dt.datetime, created: str, expected: str) -> None:
    path = _stage(vault, NOTE, _doc(created))
    guard.run(vault, now)
    assert path.read_text() == _doc(expected)
    assert len(_log(vault)) == (created != expected)


def test_committed_note_is_never_changed(vault: Path) -> None:
    text = _doc("2026-12-25") + "a line, so that the rename is recognised\n" * 5
    _stage(vault, NOTE, text)
    _git(vault, "commit", "-qm", "wrong date, but in")
    path = _stage(vault, NOTE, text + "edited\n")
    guard.run(vault, EVENING)
    assert path.read_text() == text + "edited\n"

    _git(vault, "mv", NOTE, "cortex-memory/moved.md")
    guard.run(vault, EVENING)
    assert (vault / "cortex-memory/moved.md").read_text() == text + "edited\n"
    assert _log(vault) == []


def test_files_outside_the_vault_are_ignored(vault: Path) -> None:
    path = _stage(vault, "inner/surface/a.md", _doc("2026-12-25"))
    guard.run(vault, EVENING)
    assert path.read_text() == _doc("2026-12-25")


def test_locked_note_waits_for_the_next_cycle(vault: Path) -> None:
    path = _stage(vault, NOTE, _doc("2026-12-25"))
    other = _stage(vault, "cortex-memory/b.md", _doc("2026-12-25"))
    sidecar = path.parent / ".a.md.lock"
    with sidecar.open("w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        guard.run(vault, EVENING)
    assert path.read_text() == _doc("2026-12-25")
    assert other.read_text() == _doc("2026-12-24")
    assert _git(vault, "diff", "--cached", "--name-only").split() == [
        "cortex-memory/b.md"
    ]
    assert {r["file"]: r["action"] for r in _log(vault)} == {
        NOTE: "deferred",
        "cortex-memory/b.md": "repaired",
    }


def test_one_unreadable_note_does_not_stop_the_others(vault: Path) -> None:
    bad = vault / "cortex-memory/a-bad.md"
    bad.parent.mkdir(parents=True)
    bad.write_bytes(b"---\ncreated: 2026-12-25\ntitle: \xff\n---\n")
    good = _stage(vault, "cortex-memory/b.md", _doc("2026-12-25"))
    assert guard.run(vault, EVENING) == 0
    assert good.read_text() == _doc("2026-12-24")
    assert b"2026-12-25" in bad.read_bytes()


def test_failed_restage_restores_the_file(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _stage(vault, NOTE, _doc("2026-12-25"))
    monkeypatch.setattr(guard, "_git_paths", lambda *a: 1 / 0)
    assert guard.run(vault, EVENING) == 0
    assert path.read_text() == _doc("2026-12-25")
    assert _log(vault) == []


# ---------------------------------------------------------------------------
# End-to-end through bin/alice-mind-autopush (real clock, so a far-off date)
# ---------------------------------------------------------------------------
@pytest.mark.skipif(shutil.which("flock") is None, reason="needs util-linux flock")
@pytest.mark.parametrize("broken_check", [False, True])
def test_autopush_script(tmp_path: Path, vault: Path, broken_check: bool) -> None:
    bin_dir = tmp_path / "bin"
    shutil.copytree(_BIN, bin_dir, symlinks=True)
    if broken_check:
        (bin_dir / "_autopush_created_date.py").write_text("raise RuntimeError\n")
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", str(remote))
    _git(vault, "remote", "add", "origin", str(remote))
    _git(vault, "push", "-q", "-u", "origin", "master")
    path = vault / NOTE
    path.parent.mkdir(parents=True)
    path.write_text(_doc("2999-01-01"))

    days = {dt.date.today().isoformat()}
    proc = subprocess.run(
        [str(bin_dir / "alice-mind-autopush")],
        env={**os.environ, "REPO": str(vault)},
        capture_output=True,
        text=True,
    )
    days.add(dt.date.today().isoformat())  # the run may cross midnight

    assert proc.returncode == 0, proc.stderr
    pushed = _git(vault, "show", f"origin/master:{NOTE}")
    if broken_check:
        assert "created-date check failed" in proc.stderr
        assert pushed == _doc("2999-01-01")
    else:
        assert pushed in {_doc(day) for day in days}
        assert _git(vault, "status", "--porcelain") == ""
