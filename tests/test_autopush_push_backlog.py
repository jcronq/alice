"""Push-side tracking in bin/alice-mind-autopush (2026-12-22 blind-spot fix).

Covers, end-to-end through the real script against a bare remote whose
pre-receive hook can be toggled to reject pushes:
  - a failed push after a successful commit is logged with stage="push" +
    ahead-count (and the tick still exits 0)
  - a later tick with NOTHING new to commit retries and drains the backlog
  - ahead > 0 for N consecutive ticks drops exactly one surface; recovery resets
Plus the helper's stage discrimination in dedup.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_BIN = Path(__file__).resolve().parent.parent / "bin"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, _BIN / f"{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


logmod = _load("_log_auto_commit_failure")
backlog = _load("_autopush_push_backlog")


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture()
def env(tmp_path: Path):
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "master", str(remote))
    repo = tmp_path / "vault"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / ".gitignore").write_text("inner/state/\ninner/surface/\n.*.lock\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-q", "-u", "origin", "master")
    return repo, remote


def _set_remote_failing(remote: Path, failing: bool) -> None:
    hook = remote / "hooks" / "pre-receive"
    if failing:
        hook.write_text("#!/bin/sh\necho 'remote: simulated outage' >&2\nexit 1\n")
        hook.chmod(0o755)
    elif hook.exists():
        hook.unlink()


def _tick(repo: Path, **extra: str) -> subprocess.CompletedProcess:
    e = {**os.environ, "REPO": str(repo), **extra}
    return subprocess.run(
        [str(_BIN / "alice-mind-autopush")], env=e, capture_output=True, text=True
    )


def _ahead(repo: Path) -> int:
    return int(_git(repo, "rev-list", "--count", "@{u}..HEAD").strip())


def _log(repo: Path) -> list[dict]:
    p = repo / "inner/state/auto-commit-failures.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def _surfaces(repo: Path) -> list[Path]:
    return sorted((repo / "inner/surface").glob("*-autopush-push-backlog.md"))


def test_failed_push_logged_then_retried_on_quiet_tick(env) -> None:
    repo, remote = env
    _set_remote_failing(remote, True)
    (repo / "note.md").write_text("hello\n")

    proc = _tick(repo)
    assert proc.returncode == 0, proc.stderr
    assert "push failed" in proc.stderr
    assert _ahead(repo) == 1  # committed locally, not on the remote
    [rec] = _log(repo)
    assert rec["stage"] == "push" and rec["ahead"] == 1
    assert "simulated outage" in rec["output"]

    # Remote recovers; next tick has nothing new to commit but still drains.
    _set_remote_failing(remote, False)
    proc = _tick(repo)
    assert proc.returncode == 0, proc.stderr
    assert "auto-push: ahead=0" in proc.stdout
    assert _ahead(repo) == 0
    assert _git(repo, "rev-parse", "HEAD") == _git(remote, "rev-parse", "master")
    state = json.loads((repo / backlog.STATE_REL).read_text())
    assert state["consecutive_ticks"] == 0


def test_chronic_backlog_surfaces_once_then_resets(env) -> None:
    repo, remote = env
    _set_remote_failing(remote, True)
    (repo / "note.md").write_text("hello\n")
    for _ in range(4):
        assert _tick(repo, AUTOPUSH_PUSH_ALERT_AFTER="3").returncode == 0
    [surface] = _surfaces(repo)  # tick 3 alerts, tick 4 doesn't re-alert
    text = surface.read_text()
    assert text.startswith("---\npriority: action\n") and "ahead: 1" in text
    # Identical push failures dedupe into one stage=push record.
    [rec] = _log(repo)
    assert rec["stage"] == "push" and rec["count"] == 4

    _set_remote_failing(remote, False)
    _tick(repo, AUTOPUSH_PUSH_ALERT_AFTER="3")
    state = json.loads((repo / backlog.STATE_REL).read_text())
    assert state == {"consecutive_ticks": 0, "ahead": 0, "alerted": False}
    assert len(_surfaces(repo)) == 1


def test_clean_tick_records_zero_backlog(env) -> None:
    repo, _ = env
    proc = _tick(repo)
    assert proc.returncode == 0, proc.stderr
    assert "auto-push: ahead=0" in proc.stdout
    assert _log(repo) == []


def test_commit_and_push_failures_do_not_dedupe_together(tmp_path: Path) -> None:
    log = tmp_path / "f.jsonl"
    logmod.log_failure(log, "t1", 1, "", "boom")
    logmod.log_failure(log, "t2", 1, "", "boom", stage="push", ahead=2)
    logmod.log_failure(log, "t3", 1, "", "boom", stage="push", ahead=3)
    recs = [json.loads(x) for x in log.read_text().splitlines()]
    assert [r["stage"] for r in recs] == ["commit", "push"]
    assert recs[1]["count"] == 2 and recs[1]["ahead"] == 3


def test_mind_without_a_remote_keeps_a_history_of_the_soul_pages(tmp_path) -> None:
    """What alice-init makes: a local repository, never pushed. The pull used
    to fail there before anything was committed."""
    repo = tmp_path / "mind"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "note.md").write_text("one\n")
    (repo / "soul").mkdir()
    (repo / "soul/core.md").write_text("one\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")

    (repo / "note.md").write_text("two\n")
    _git(repo, "add", "note.md")  # staged by its owner: not ours to commit
    (repo / "soul/core.md").write_text("two\n")
    (repo / "soul/people").mkdir()
    (repo / "soul/people/sam.md").write_text("hello\n")
    for _ in range(2):
        proc = _tick(repo)
        assert proc.returncode == 0, proc.stderr
    assert _git(repo, "rev-list", "--count", "HEAD").strip() == "2"
    changed = _git(repo, "show", "--name-only", "--format=", "HEAD").split()
    assert changed == ["soul/core.md", "soul/people/sam.md"]
    assert _git(repo, "show", "HEAD~1:soul/core.md") == "one\n"
    assert _git(repo, "status", "--porcelain").strip() == "M  note.md"

    import shutil

    shutil.rmtree(repo / "soul")
    assert _tick(repo).returncode == 0
    assert _git(repo, "rev-list", "--count", "HEAD").strip() == "3"
