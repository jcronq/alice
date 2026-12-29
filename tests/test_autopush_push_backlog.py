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
import re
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


# -- soul pages stay on this machine ----------------------------------------


def _write_page(repo: Path, name: str, text: str) -> None:
    path = repo / "soul" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _soul_log(repo: Path) -> int:
    return int(_git(repo / "soul", "rev-list", "--count", "HEAD").strip())


def test_soul_pages_are_never_pushed_but_can_be_undone(env) -> None:
    """The mind is an older one: nothing about soul/ in its .gitignore."""
    repo, remote = env
    _write_page(repo, "core.md", "one\n")
    _write_page(repo, "people/sam.md", "hello\n")
    (repo / "note.md").write_text("one\n")
    assert _tick(repo).returncode == 0
    _write_page(repo, "core.md", "two\n")
    (repo / "note.md").write_text("two\n")
    for _ in range(2):
        assert _tick(repo).returncode == 0

    pushed = _git(remote, "log", "--name-only", "--format=", "master").split()
    assert "note.md" in pushed and not [p for p in pushed if p.startswith("soul")]
    assert _git(repo, "show", "origin/master:note.md") == "two\n"
    assert _git(repo, "status", "--porcelain") == ""
    assert (repo / ".git/info/exclude").read_text().count("/soul/") == 1
    assert not list(repo.glob("inner/surface/*soul*"))

    assert _soul_log(repo) == 2
    assert _git(repo / "soul", "remote") == ""
    _git(repo / "soul", "checkout", "HEAD~1", "--", "core.md")
    assert (repo / "soul/core.md").read_text() == "one\n"


@pytest.mark.parametrize("git", [True, False])
def test_soul_history_needs_no_remote_and_no_repository(tmp_path, git) -> None:
    repo = tmp_path / "mind"
    _write_page(repo, "core.md", "one\n")
    if git:
        _git(repo, "init", "-q")
    _tick(repo)
    assert _soul_log(repo) == 1


def test_a_broken_soul_history_does_not_touch_the_mind(env) -> None:
    repo, remote = env
    _write_page(repo, "core.md", "one\n")
    (repo / "soul/.git").mkdir()
    (repo / "note.md").write_text("one\n")
    proc = _tick(repo)
    assert proc.returncode == 0 and "could not save the history" in proc.stderr
    pushed = _git(remote, "log", "--name-only", "--format=", "master").split()
    assert "note.md" in pushed and not [p for p in pushed if p.startswith("soul")]


def test_pages_already_tracked_are_reported_and_left_out(env) -> None:
    repo, remote = env
    _write_page(repo, "core.md", "one\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "pages")
    _git(repo, "push", "-q")

    _write_page(repo, "core.md", "two\n")
    _write_page(repo, "people/sam.md", "hello\n")
    (repo / "note.md").write_text("one\n")
    for _ in range(3):
        proc = _tick(repo)
        assert proc.returncode == 0, proc.stderr
    # Nothing new left, nothing was removed or rewritten, and it is said once.
    assert _git(remote, "show", "master:soul/core.md") == "one\n"
    assert _git(remote, "ls-tree", "-r", "--name-only", "master", "soul").split() == ["soul/core.md"]
    assert _git(remote, "show", "master:note.md") == "one\n"
    assert (repo / "soul/core.md").read_text() == "two\n"
    assert _soul_log(repo) == 1
    [surface] = repo.glob("inner/surface/*soul-pages-tracked.md")

    # What it tells the owner to run works, and the files stay.
    [command] = [x.strip() for x in surface.read_text().splitlines() if "git rm" in x]
    subprocess.run(command, shell=True, cwd=repo, check=True, capture_output=True)
    _write_page(repo, "core.md", "three\n")
    assert _tick(repo).returncode == 0
    assert _git(remote, "ls-tree", "-r", "--name-only", "master", "soul") == ""
    assert (repo / "soul/core.md").read_text() == "three\n"
    assert _soul_log(repo) == 2


# -- no remote, or one that can't be reached ---------------------------------


def _commits(repo: Path) -> int:
    return int(_git(repo, "rev-list", "--count", "HEAD").strip())


@pytest.fixture()
def local(tmp_path: Path) -> Path:
    """What alice-init makes: one commit, no remote."""
    repo = tmp_path / "mind"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / ".gitignore").write_text("inner/state/\ninner/surface/\n.*.lock\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Initial scaffold")
    return repo


def test_without_a_remote_it_commits_and_stays_quiet(local) -> None:
    for n in (1, 2):
        (local / "note.md").write_text(f"{n}\n")
        proc = _tick(local, AUTOPUSH_PUSH_ALERT_AFTER="1")
        assert proc.returncode == 0, proc.stderr
        assert not re.search("fail|pull|upstream", proc.stdout + proc.stderr)
        assert _git(local, "show", "HEAD:note.md") == f"{n}\n"
    proc = _tick(local, AUTOPUSH_PUSH_ALERT_AFTER="1")  # nothing new
    assert (proc.returncode, proc.stderr) == (0, "")
    assert _commits(local) == 3
    assert _log(local) == [] and _surfaces(local) == []


def test_without_a_remote_the_first_commit_works_too(tmp_path) -> None:
    repo = tmp_path / "mind"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "note.md").write_text("one\n")
    proc = _tick(repo)
    assert proc.returncode == 0, proc.stderr
    assert _git(repo, "show", "HEAD:note.md") == "one\n"


def test_a_remote_without_an_upstream_does_not_stop_the_commit(local, tmp_path) -> None:
    _git(local, "remote", "add", "origin", str(tmp_path / "gone.git"))
    (local / "note.md").write_text("one\n")
    proc = _tick(local)
    assert proc.returncode == 0 and "no upstream configured" in proc.stderr
    assert _git(local, "show", "HEAD:note.md") == "one\n"


def test_an_unreachable_remote_gets_the_commits_later(env) -> None:
    repo, remote = env
    away = remote.with_name("away.git")
    remote.rename(away)
    for n in (1, 2):
        (repo / "note.md").write_text(f"{n}\n")
        proc = _tick(repo)
        assert proc.returncode == 0, proc.stderr
        assert "pull failed" in proc.stderr
        assert _ahead(repo) == n
    [rec] = [r for r in _log(repo) if r["ahead"] == 2]
    assert rec["stage"] == "push"

    away.rename(remote)
    assert _tick(repo).returncode == 0  # nothing new, only the backlog
    assert _ahead(repo) == 0
    assert _git(remote, "show", "master:note.md") == "2\n"


def test_a_conflict_with_the_remote_is_undone_and_the_commit_made(env, tmp_path) -> None:
    repo, remote = env
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", str(remote), str(other))
    (other / "note.md").write_text("theirs\n")
    _git(other, "add", "-A")
    _git(other, "-c", "user.name=o", "-c", "user.email=o@example.com", "commit", "-qm", "theirs")
    _git(other, "push", "-q")
    (repo / "note.md").write_text("ours\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ours")

    (repo / "more.md").write_text("new\n")
    proc = _tick(repo)
    assert proc.returncode == 0, proc.stderr
    assert not (repo / ".git/rebase-merge").exists()
    assert _git(repo, "symbolic-ref", "--short", "HEAD") == "master\n"
    assert (repo / "note.md").read_text() == "ours\n"
    assert _git(repo, "show", "HEAD:more.md") == "new\n"
    assert _git(repo, "stash", "list") == ""
    assert _git(remote, "show", "master:note.md") == "theirs\n"
    assert _log(repo)[-1]["stage"] == "push"  # said, and surfaced if it stays


@pytest.mark.parametrize("remote", [True, False])
def test_a_merge_somebody_is_in_the_middle_of_is_left_alone(env, remote) -> None:
    repo, _ = env
    if not remote:
        _git(repo, "remote", "remove", "origin")
    _git(repo, "checkout", "-qb", "side")
    (repo / "note.md").write_text("side\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "side")
    _git(repo, "checkout", "-q", "master")
    (repo / "note.md").write_text("main\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "main")
    subprocess.run(["git", "merge", "side"], cwd=repo, capture_output=True)
    before = _git(repo, "rev-parse", "HEAD")

    proc = _tick(repo)
    assert proc.returncode == 1 and "unfinished" in proc.stderr
    assert _git(repo, "rev-parse", "HEAD") == before
    assert (repo / ".git/MERGE_HEAD").exists()
    assert "<<<<<<<" in (repo / "note.md").read_text()


def test_state_of_this_machine_is_never_committed(local) -> None:
    """An older mind, whose .gitignore knows nothing about it."""
    (local / ".gitignore").write_text("logs/\n")
    for name in ("inner/state/speaking-turns.jsonl", "inner/state/alice-state.db",
                 "inner/status-server/key", "inner/status-uploads/a.png", "inner/notes/n.md"):
        (local / name).parent.mkdir(parents=True, exist_ok=True)
        (local / name).write_text("x\n")
    for _ in range(3):
        assert _tick(local).returncode == 0
    assert _git(local, "ls-files", "inner").split() == ["inner/notes/n.md"]
    assert _commits(local) == 2  # and an idle tick makes no commit of its own
    # New minds have the same rules in their own .gitignore.
    ignored = (_BIN.parent / "templates/mind-scaffold/.gitignore").read_text().split()
    assert {"/soul/", "inner/state/", "inner/status-server/key", "inner/status-uploads/"} <= set(ignored)
