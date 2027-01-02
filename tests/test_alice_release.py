"""alice-release must not publish anything unless every check passes."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
CHANGELOG = """# What's new

## 1.2.3 - 2027-01-01

### What's new
- A thing.

### What changes for you
Nothing.

### What you have to do
Nothing.

## 1.2.2 - 2026-12-01
Older thing.
"""


def stub(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/bash\n" + body + "\n")
    path.chmod(0o755)


class Repo:
    def __init__(self, tmp: Path):
        self.root, self.origin, self.tmp = tmp / "alice", tmp / "origin.git", tmp
        self.root.mkdir()
        for name in ("bin", "migrations", "templates", ".githooks"):
            shutil.copytree(REPO / name, self.root / name,
                            ignore=shutil.ignore_patterns("__pycache__"))
        (self.root / "docs").mkdir()
        shutil.copy(REPO / "docs/RELEASING.md", self.root / "docs")
        (self.root / ".gitignore").write_text(".venv/\n__pycache__/\n")
        (self.root / "VERSION").write_text("1.2.3\n")
        (self.root / "CHANGELOG.md").write_text(CHANGELOG)
        stub(self.root / ".venv/bin/python", f"echo suite >> {tmp}/ran; exit $(cat {tmp}/tests-exit)")
        (tmp / "tests-exit").write_text("0")
        stub(tmp / "stubs/uv", "exit 0")
        stub(tmp / "stubs/gh", f'echo "$@" >> {tmp}/gh; [ "$2" != view ] || exit 1; cp "${{@: -1}}" {tmp}/page')
        self.env = {**os.environ, "PATH": f"{tmp}/stubs:{os.environ['PATH']}", "HOME": str(tmp),
                    "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@example.com",
                    "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@example.com"}
        self.git("init", "-q", "-b", "master")
        self.git("init", "-q", "--bare", str(self.origin))
        self.git("remote", "add", "origin", str(self.origin))
        self.push("start")

    def git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.root, env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def push(self, message: str) -> None:
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        self.git("push", "-q", "origin", "master")

    def release(self, *args: str, typed: str = "1.2.3\n") -> subprocess.CompletedProcess:
        return subprocess.run([str(self.root / "bin/alice-release"), *args], env=self.env,
                              input=typed, capture_output=True, text=True, timeout=60)

    def published(self) -> str:
        return self.git("ls-remote", "--tags", "origin")


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)


def refused(repo: Repo, done: subprocess.CompletedProcess, why: str) -> None:
    assert done.returncode != 0, done.stdout
    assert why in done.stderr
    assert repo.published() == ""
    assert not (repo.tmp / "gh").exists()


def test_publishes_when_everything_passes(repo: Repo) -> None:
    done = repo.release()
    assert done.returncode == 0, done.stderr
    assert "refs/tags/v1.2.3" in repo.published()
    assert "release create v1.2.3" in (repo.tmp / "gh").read_text()
    assert (repo.tmp / "ran").exists()
    # Running it again finishes quietly instead of failing or re-tagging.
    before = repo.published()
    assert repo.release().returncode == 0
    assert repo.published() == before


def test_the_release_page_says_she_is_experimental_and_how_to_go_back(repo: Repo) -> None:
    assert repo.release().returncode == 0
    first, rest = (repo.tmp / "page").read_text().split("\n", 1)
    assert "experimental" in first and "always taking the newest" in first and "`alice-update --rollback`" in first
    assert "- A thing." in rest and "Older thing" not in rest


def test_days_of_running_are_no_condition(repo: Repo) -> None:
    """They will define "stable" one day. The trial of an update and of the way back stays."""
    asked = [line for line in repo.release(typed="no\n").stdout.splitlines() if line.startswith("- ")]
    assert not [line for line in asked if "3 days" in line or "Someone else's" in line]
    assert [line for line in asked if "updated with `alice-update`" in line]
    assert [line for line in asked if "`alice-update --rollback`" in line]


def test_failing_tests_block_the_release(repo: Repo) -> None:
    (repo.tmp / "tests-exit").write_text("1")
    refused(repo, repo.release(), "tests failed")


def test_needs_the_version_typed(repo: Repo) -> None:
    refused(repo, repo.release(typed="y\n"), "not published")


def test_check_never_publishes(repo: Repo) -> None:
    assert repo.release("--check").returncode == 0
    assert repo.published() == ""


def test_refuses_uncommitted_changes(repo: Repo) -> None:
    (repo.root / "bin/alice-up").write_text("edited\n")
    refused(repo, repo.release(), "uncommitted")


def test_refuses_code_that_is_not_on_master(repo: Repo) -> None:
    repo.git("commit", "-q", "--allow-empty", "-m", "only here")
    refused(repo, repo.release(), "not the current master")


def test_refuses_a_changelog_without_instructions(repo: Repo) -> None:
    (repo.root / "CHANGELOG.md").write_text(CHANGELOG.replace("### What you have to do\n", ""))
    repo.push("forgot")
    refused(repo, repo.release(), "What you have to do")


def test_refuses_while_something_blocks_the_release(repo: Repo) -> None:
    (repo.root / "CHANGELOG.md").write_text(CHANGELOG.replace(
        "### What's new\n", "<!-- release-blocker: waiting for a fix -->\n### What's new\n", 1))
    repo.push("blocked")
    refused(repo, repo.release(), "waiting for a fix")


def test_refuses_to_reuse_a_version(repo: Repo) -> None:
    repo.git("tag", "-a", "v1.2.3", "-m", "x")
    repo.git("push", "-q", "origin", "v1.2.3")
    repo.push("more work")
    before = repo.published()
    done = repo.release()
    assert done.returncode != 0 and "already released" in done.stderr
    assert repo.published() == before


def test_prepare_sets_the_version_and_date(repo: Repo) -> None:
    text = CHANGELOG.replace("## 1.2.3 - 2027-01-01", "## 1.3.0 - not released yet")
    (repo.root / "CHANGELOG.md").write_text(text)
    assert "not released yet" in repo.release("--prepare", "1.4.0").stderr
    assert repo.release("--prepare", "1.3.0").returncode == 0
    assert (repo.root / "VERSION").read_text() == "1.3.0\n"
    assert "not released yet" not in (repo.root / "CHANGELOG.md").read_text()


def test_a_fix_can_come_from_the_branch_of_its_release(repo: Repo) -> None:
    repo.git("checkout", "-q", "-b", "release/1.2")
    repo.git("commit", "-q", "--allow-empty", "-m", "the fix")
    refused(repo, repo.release(), "couldn't find remote ref release/1.2")
    repo.git("push", "-q", "origin", "release/1.2")
    done = repo.release()
    assert done.returncode == 0, done.stderr
    assert "refs/tags/v1.2.3" in repo.published()


def test_a_branch_of_another_release_does_not_count(repo: Repo) -> None:
    repo.git("checkout", "-q", "-b", "release/1.1")
    repo.git("commit", "-q", "--allow-empty", "-m", "the fix")
    repo.git("push", "-q", "origin", "release/1.1")
    refused(repo, repo.release(), "not the current master")
