"""alice-update end to end: real scripts, real git, a stand-in docker.

The upstream repo has an old release that predates the command and new ones
made from this checkout, so these tests also cover updating "from before".
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import tarfile
import time
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
FAKE_DOCKER = Path(__file__).parent / "fixtures" / "alice_update"
SHIPPED = ("bin", "config", "migrations", "sandbox", "templates", "src/core/config")

CHANGELOG = """# What's new

## 0.44.0 - 2027-02-01

### What's new
- Later things.

### What you have to do
Nothing.

## 0.43.0 - 2027-01-01

### What's new
- Safe updates.

### What you have to do
- Water the plants.

## 0.42.0 - 2026-05-15
Old news.
"""


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@example.com",
         "-c", "commit.gpgsign=false", "-c", "init.defaultBranch=master", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


def commit(repo: Path, message: str, tag: str | None = None) -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--allow-empty", "-m", message)
    if tag:
        git(repo, "tag", "-a", tag, "-m", tag)
    return git(repo, "rev-parse", "HEAD")


class World:
    """One pretend home server plus the upstream repository."""

    def __init__(self, tmp: Path):
        self.home = tmp / "home"
        self.upstream = tmp / "upstream"
        self.root = self.home / "alice"
        self.docker_dir = tmp / "docker"
        self.mind = self.root / "data" / "alice-mind"
        self.env_file = self.home / ".config" / "alice" / "alice.env"
        for d in (self.home, self.upstream, self.docker_dir):
            d.mkdir()
        git(self.upstream, "init", "-q")
        self.env = {
            "HOME": str(self.home), "PATH": f"{FAKE_DOCKER}:{os.environ['PATH']}",
            "LANG": "C.UTF-8", "FAKE_DOCKER": str(self.docker_dir),
            "HEALTH_URL": f"file://{self.docker_dir}/healthy",
            "HEALTH_TIMEOUT": "2", "SERVICE_PROBE_TIMEOUT": "2", "STABLE_SECONDS": "0",
        }

    # -- upstream

    def publish(self, version: str, change=lambda root: None) -> str:
        for name in SHIPPED:
            shutil.rmtree(self.upstream / name, ignore_errors=True)
            shutil.copytree(REPO / name, self.upstream / name,
                            ignore=shutil.ignore_patterns("__pycache__", "*.bak*", "*.local.yaml", "*.local",
                                                          "docker-compose.override.yml"))
        shutil.copy(REPO / ".gitignore", self.upstream)
        (self.upstream / "VERSION").write_text(version + "\n")
        (self.upstream / "CHANGELOG.md").write_text(CHANGELOG)
        change(self.upstream)
        return commit(self.upstream, version, f"v{version}")

    def publish_old(self) -> None:
        """Roughly what 0.42.0 had: no VERSION, no updater, no migrations."""
        self.publish("0.42.0")
        git(self.upstream, "tag", "-d", "v0.42.0")
        for gone in ("VERSION", "CHANGELOG.md", "migrations", "bin/alice-update",
                     "bin/alice-migrate", "bin/alice-release"):
            path = self.upstream / gone
            shutil.rmtree(path) if path.is_dir() else path.unlink()
        # A CLAUDE.md we really shipped once is recognised by its hash.
        (self.upstream / "templates/mind-scaffold/CLAUDE.md").write_text("stock 0.42\n")
        commit(self.upstream, "old", "v0.42.0")

    # -- this machine

    def install(self) -> None:
        git(self.home, "clone", "-q", f"file://{self.upstream}", str(self.root))
        shutil.copytree(self.root / "templates/mind-scaffold", self.mind)
        git(self.mind, "init", "-q")
        (self.mind / "cortex-memory" / "my-note.md").write_text("the wifi password is a haiku\n")
        (self.mind / "IDENTITY.md").write_text("I am Robin, and I like puns.\n")
        commit(self.mind, "mind")
        self.env_file.parent.mkdir(parents=True)
        self.env_file.write_text(
            "# mine\nCLAUDE_CODE_OAUTH_TOKEN=fake-token\nALICE_A2A_ENABLED=\n"
            "ALICE_AGENT_DEFAULT_MODEL=my-model\n")
        self.env_file.chmod(0o600)
        self.sh("cd sandbox && docker compose build alice && docker compose up -d alice")

    def sh(self, script: str) -> None:
        subprocess.run(["bash", "-ec", script], cwd=self.root, env=self.env, check=True,
                       capture_output=True)

    def update(self, *args: str, script: Path | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([str(script or self.root / "bin/alice-update"), *args],
                              env=self.env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=120)

    def update_from_outside(self, *args: str) -> subprocess.CompletedProcess:
        """How an install that has no alice-update gets started."""
        return self.update("--root", str(self.root), *args, script=REPO / "bin/alice-update")

    def docker(self) -> dict:
        return json.loads((self.docker_dir / "state.json").read_text())

    def calls(self) -> list[str]:
        return (self.docker_dir / "calls").read_text().splitlines()

    def snapshot(self) -> dict[str, str]:
        """Everything of the owner's, plus the code that is checked out."""
        out = {}
        for base in (self.root, self.env_file.parent):
            for path in sorted(base.rglob("*")):
                if path.is_file() and ".git" not in path.relative_to(base).parts \
                        and "__pycache__" not in path.parts:
                    out[str(path)] = f"{path.stat().st_mode & 0o777:o} {path.read_text()}"
        return out

    def running_image(self) -> str:
        c = self.docker()["container"]
        assert c["status"] == "running"
        return c["image"]


@pytest.fixture
def world(tmp_path: Path) -> World:
    w = World(tmp_path)
    w.publish_old()
    return w


def ok(done: subprocess.CompletedProcess) -> str:
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


def refused(done: subprocess.CompletedProcess) -> str:
    assert done.returncode == 1, done.stdout + done.stderr
    return done.stderr


# ---------------------------------------------------------------------------


@pytest.mark.parametrize("has_pages", [False, True])
def test_update_leaves_soul_pages_to_their_owner(world: World, has_pages: bool) -> None:
    """Only a new mind gets the starter pages and has them switched on."""
    world.install()
    shutil.rmtree(world.mind / "soul", ignore_errors=True)
    (world.mind / "config/alice.config.json").unlink()
    if has_pages:
        (world.mind / "soul/people").mkdir(parents=True)
        (world.mind / "soul/core.md").write_text("my own\n")
        (world.mind / "soul/people/sam.md").write_text("Sam likes puns.\n")
    world.publish("0.43.0")
    ok(world.update_from_outside("--yes", "--switch-to-releases"))

    assert "speaking" not in json.loads((world.mind / "config/alice.config.json").read_text())
    pages = {p.name: p.read_text() for p in (world.mind / "soul").rglob("*.md*")}
    expected = {"core.md": "my own\n", "sam.md": "Sam likes puns.\n"}
    assert pages == (expected if has_pages else {})


def test_updates_an_install_older_than_the_command(world: World) -> None:
    world.install()
    world.publish("0.43.0")
    out = ok(world.update_from_outside("--yes", "--switch-to-releases"))

    assert "Alice is on 0.43.0 and healthy" in out
    assert "Water the plants" in out
    assert (world.root / "VERSION").read_text() == "0.43.0\n"
    assert world.docker()["tags"]["alice:latest"] == world.running_image()

    # Nothing of the owner's was replaced.
    assert (world.mind / "IDENTITY.md").read_text() == "I am Robin, and I like puns.\n"
    assert (world.mind / "cortex-memory/my-note.md").exists()
    env = world.env_file.read_text()
    assert "CLAUDE_CODE_OAUTH_TOKEN=fake-token\n" in env
    assert "ALICE_AGENT_DEFAULT_MODEL=my-model\n" in env
    assert env.count("ALICE_AGENT_DEFAULT_MODEL") == 1
    assert "ALICE_A2A_ENABLED=false" in env  # empty used to mean off
    assert world.env_file.stat().st_mode & 0o777 == 0o600

    # Migrations are recorded.
    done = json.loads((world.mind / ".alice/migrations.json").read_text())["applied"]
    assert "0002_write_down_the_models_in_use" in done
    assert "claude-opus-4-7" in (world.mind / "config/model.yml").read_text()

    # The backup has the mind and the settings, readable only by the owner.
    backup = next((world.home / ".local/share/alice/backups").iterdir())
    assert backup.stat().st_mode & 0o777 == 0o700
    with tarfile.open(backup / "mind.tar.gz") as tar:
        assert "alice-mind/cortex-memory/my-note.md" in tar.getnames()
    with tarfile.open(backup / "settings.tar.gz") as tar:
        assert "alice/alice.env" in tar.getnames()

    # Alice kept running until the new image was built.
    calls = world.calls()
    built = max(i for i, c in enumerate(calls) if c.startswith("compose build"))
    assert built < next(i for i, c in enumerate(calls) if c.startswith("stop"))


def test_check_and_dry_run_change_nothing(world: World) -> None:
    world.install()
    world.publish("0.43.0")
    before, docker = world.snapshot(), world.docker()
    out = ok(world.update_from_outside("--check"))
    assert "Latest:    0.43.0" in out and "Safe updates." in out and "Old news" not in out
    out = ok(world.update_from_outside("--dry-run"))
    assert "Nothing was changed" in out and "config/model.yml" in out
    assert world.snapshot() == before
    assert world.docker() == docker


def test_second_update_uses_the_installed_command_and_repeats_nothing(world: World) -> None:
    world.install()
    world.publish("0.43.0")
    ok(world.update_from_outside("--yes", "--switch-to-releases"))
    env = world.env_file.read_text()
    out = ok(world.update("--yes"))
    assert "up to date" in out

    world.publish("0.44.0")
    out = ok(world.update("--yes"))
    assert "Alice is on 0.44.0" in out
    assert "Later things" in out and "Water the plants" not in out
    assert world.env_file.read_text() == env


def test_unhealthy_release_is_rolled_back(world: World) -> None:
    world.install()
    world.publish("0.43.0")
    before, image = world.snapshot(), world.running_image()
    (world.docker_dir / "bad-image").touch()
    err = refused(world.update_from_outside("--yes", "--switch-to-releases"))
    assert "nothing of yours was lost" in err
    assert world.snapshot() == before
    assert world.running_image() == image
    assert world.docker()["tags"]["alice:latest"] == image
    # and it can simply be tried again
    (world.docker_dir / "bad-image").unlink()
    ok(world.update_from_outside("--yes", "--switch-to-releases"))


def test_failed_build_never_touches_alice(world: World) -> None:
    world.install()
    world.publish("0.43.0")
    before, container = world.snapshot(), world.docker()["container"]
    (world.docker_dir / "fail-build").touch()
    done = world.update_from_outside("--yes", "--switch-to-releases")
    assert "could not build wheels" in refused(done)
    assert "Alice was not touched" in done.stdout
    assert world.snapshot() == before
    assert world.docker()["container"] == container
    assert not any(c.startswith("stop") for c in world.calls())


def test_failing_migration_is_undone(world: World) -> None:
    world.install()

    def broken(root: Path) -> None:
        (root / "migrations/0009_broken.py").write_text(
            'SCOPE = "mind"\nDESCRIPTION = "Broken"\n'
            'def migrate(ctx):\n    ctx.add_file("half.md", "half")\n    raise RuntimeError("boom")\n')

    world.publish("0.43.0", broken)
    before, container = world.snapshot(), world.docker()["container"]["id"]
    done = world.update_from_outside("--yes", "--switch-to-releases")
    refused(done)
    assert "boom" in done.stdout
    assert world.snapshot() == before
    assert world.running_image()
    assert world.docker()["container"]["id"] == container  # restarted, not replaced


def test_rollback_keeps_what_was_written_since(world: World) -> None:
    world.install()
    world.publish("0.43.0")
    before = world.snapshot()
    image = world.running_image()
    ok(world.update_from_outside("--yes", "--switch-to-releases"))
    (world.mind / "cortex-memory/new-note.md").write_text("written after the update\n")
    with open(world.env_file, "a") as fh:
        fh.write("MY_NEW_SETTING=1\n")

    out = ok(world.update_from_outside("--rollback", "--yes"))
    assert "kept your newer" in out
    after = world.snapshot()
    assert after.pop(str(world.mind / "cortex-memory/new-note.md"))
    assert "MY_NEW_SETTING=1" in after.pop(str(world.env_file))
    aside = after.pop(str(world.env_file) + ".before-update")
    original = before.pop(str(world.env_file))
    assert aside == original  # same content, same private mode
    assert after == before
    assert world.running_image() == image
    assert "no update to undo" in refused(world.update_from_outside("--rollback", "--yes"))


def test_the_old_version_can_read_the_log_it_gets_back(world: World) -> None:
    """0.42.1 died at every start of a turn with a field it didn't know."""
    code = world.upstream / "src/alice_speaking/domain/turn_log.py"
    code.parent.mkdir(parents=True)
    code.write_text("class Turn:\n    ts: float\n    inbound: str\n    error: str = None\n\n"
                    "def tail(obj):\n    return Turn(**obj)\n")
    commit(world.upstream, "old log", "v0.42.1")
    world.install()
    world.publish("0.43.0")
    ok(world.update_from_outside("--yes", "--switch-to-releases"))
    log = world.mind / "inner/state/speaking-turns.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    old, new = '{"ts": 1, "inbound": "grüezi"}', '{"ts": 2, "inbound": "a\\u2028b", "tool_calls": []}'
    log.write_text(f"{old}\nnot json\n{new}\n")
    log.chmod(0o600)

    ok(world.update_from_outside("--rollback", "--yes"))
    first, broken, last = log.read_text().split("\n")[:3]
    assert (first, broken) == (old, "not json")
    assert json.loads(last) == {"ts": 2, "inbound": "a\u2028b"}
    assert log.stat().st_mode & 0o777 == 0o600
    [kept] = (world.home / ".local/share/alice/backups").glob("*/speaking-turns.jsonl")
    assert new in kept.read_text()


def test_rollback_still_works_after_a_later_update_failed(world: World) -> None:
    world.install()
    old = git(world.root, "rev-parse", "HEAD")
    world.publish("0.43.0")
    before, image = world.snapshot(), world.running_image()
    ok(world.update_from_outside("--yes", "--switch-to-releases"))
    world.publish("0.44.0")
    (world.docker_dir / "bad-image").touch()
    refused(world.update("--yes"))
    assert (world.root / "VERSION").read_text() == "0.43.0\n"
    ok(world.update("--rollback", "--yes"))
    assert git(world.root, "rev-parse", "HEAD") == old
    assert world.running_image() == image
    assert world.snapshot() == before


def test_refuses_local_code_changes(world: World) -> None:
    world.install()
    world.publish("0.43.0")
    (world.root / "bin/alice-up").write_text("# my own version\n")
    before = world.snapshot()
    err = refused(world.update_from_outside("--yes", "--switch-to-releases"))
    assert "bin/alice-up" in err and "Nothing was changed" in err
    assert world.snapshot() == before

    git(world.root, "checkout", "bin/alice-up")
    (world.root / "bin/mine").write_text("x\n")
    commit(world.root, "my own feature")
    err = refused(world.update_from_outside("--yes", "--switch-to-releases"))
    assert "my own feature" in err and "branch my-changes" in err


def test_refuses_to_overwrite_an_untracked_file(world: World) -> None:
    world.install()
    world.publish("0.43.0")
    (world.root / "VERSION").write_text("my notes about versions\n")
    # VERSION exists but says nothing we understand: still found and refused.
    err = refused(world.update_from_outside("--yes", "--switch-to-releases"))
    assert "in the way" in err
    assert (world.root / "VERSION").read_text() == "my notes about versions\n"


def test_settings_in_the_checkout_are_carried_across(world: World) -> None:
    world.install()

    def upstream_edit(root: Path) -> None:
        (root / "sandbox/litellm/config.yaml").write_text("new: upstream\n")

    world.publish("0.43.0", upstream_edit)
    litellm = world.root / "sandbox/litellm/config.yaml"
    plugins = world.root / "config/plugins.yaml"
    litellm.write_text("my: models\n")
    plugins.write_text("plugins: []  # none, thanks\n")
    before = world.snapshot()
    ok(world.update_from_outside("--yes", "--switch-to-releases"))
    assert litellm.read_text() == "my: models\n"
    assert litellm.with_name("config.yaml.new-0.43.0").read_text() == "new: upstream\n"
    assert plugins.read_text() == "plugins: []  # none, thanks\n"
    assert not plugins.with_name("plugins.yaml.new-0.43.0").exists()  # did not change upstream

    ok(world.update_from_outside("--rollback", "--yes"))
    assert world.snapshot() == before


def test_changed_mind_file_is_kept_and_new_one_saved_beside(world: World) -> None:
    world.install()
    (world.mind / "CLAUDE.md").write_text("my own manual\n")
    (world.mind / "HEMISPHERES.md").unlink()
    commit(world.mind, "I removed HEMISPHERES.md")
    world.publish("0.43.0")
    out = ok(world.update_from_outside("--yes", "--switch-to-releases"))
    assert "kept your CLAUDE.md" in out
    assert (world.mind / "CLAUDE.md").read_text() == "my own manual\n"
    beside = world.mind / "CLAUDE.md.new-0.43.0"
    assert beside.read_bytes() == (REPO / "templates/mind-scaffold/CLAUDE.md").read_bytes()
    assert not (world.mind / "HEMISPHERES.md").exists()  # stays deleted

    # Not offered again until it changes again.
    world.publish("0.44.0")
    ok(world.update("--yes"))
    assert not (world.mind / "CLAUDE.md.new-0.44.0").exists()


def test_untouched_mind_file_is_refreshed(world: World) -> None:
    def knows_old(root: Path) -> None:
        import hashlib
        path = root / "migrations/shipped-hashes.json"
        known = json.loads(path.read_text())
        known["CLAUDE.md"].append(hashlib.sha256(b"stock 0.42\n").hexdigest())
        path.write_text(json.dumps(known))

    world.install()
    world.publish("0.43.0", knows_old)
    ok(world.update_from_outside("--yes", "--switch-to-releases"))
    assert (world.mind / "CLAUDE.md").read_bytes() == \
        (REPO / "templates/mind-scaffold/CLAUDE.md").read_bytes()


def rewrite_upstream(world: World) -> None:
    git(world.upstream, "checkout", "-q", "--orphan", "rewritten")
    git(world.upstream, "branch", "-D", "master")
    git(world.upstream, "tag", "-d", "v0.42.0")
    git(world.upstream, "branch", "-m", "master")


@pytest.mark.parametrize("owner_fetched", [False, True])
def test_moves_to_a_rewritten_history_and_back(world: World, owner_fetched: bool) -> None:
    world.install()
    old = git(world.root, "rev-parse", "HEAD")
    git(world.root, "config", "core.hooksPath", ".githooks")
    (world.root / "sandbox/litellm/config.yaml").write_text("my: models\n")
    rewrite_upstream(world)
    new = world.publish("0.43.0", lambda root: (root / "bin/alice-tui").unlink())
    if owner_fetched:  # they tried `git pull`, or the autopull service did
        git(world.root, "fetch", "-q", "origin", "+master:refs/remotes/origin/master")
    before = world.snapshot()

    out = ok(world.update_from_outside("--yes", "--switch-to-releases"))
    assert "history" in out and "personal data" in out
    assert git(world.root, "rev-parse", "HEAD") == new
    # The old commits are really gone from the code's repository.
    assert subprocess.run(["git", "cat-file", "-e", old], cwd=world.root,
                          capture_output=True).returncode != 0
    assert git(world.root, "config", "core.hooksPath") == ".githooks"
    assert git(world.root, "status", "--porcelain", "--untracked-files=no") == \
        "M sandbox/litellm/config.yaml"
    assert not (world.root / "bin/alice-tui").exists()
    assert (world.mind / "cortex-memory/my-note.md").exists()
    assert "up to date" in ok(world.update("--yes"))

    ok(world.update_from_outside("--rollback", "--yes"))
    assert git(world.root, "rev-parse", "HEAD") == old
    assert world.snapshot() == before


@pytest.mark.parametrize("moment", ["old .git moved away", "new .git in place", "done"])
def test_killed_while_replacing_history(world: World, moment: str) -> None:
    world.install()
    old = git(world.root, "rev-parse", "HEAD")
    (world.root / "sandbox/litellm/config.yaml").write_text("my: models\n")
    rewrite_upstream(world)
    world.publish("0.43.0", lambda root: (root / "bin/alice-tui").unlink())
    before = world.snapshot()
    # Run the real program, but die at the chosen moment.
    script = (REPO / "bin/alice-update").read_text()
    lines = {"old .git moved away": '        (self.root / ".git").rename(keep)\n',
             "new .git in place": '        new_git.rename(self.root / ".git")\n',
             "done": '        self._match_files(commit, tracked)\n'}
    assert script.count(lines[moment]) == 1
    fatal = world.home / "alice-update-fatal"
    fatal.write_text(script.replace(
        lines[moment], lines[moment] + "        os.kill(os.getpid(), signal.SIGKILL)\n"))
    fatal.chmod(0o755)
    world.env["ALICE_UPDATE_HANDOFF"] = "stay in this copy"
    done = world.update("--root", str(world.root), "--yes", "--switch-to-releases", script=fatal)
    assert done.returncode == -signal.SIGKILL, done.stdout + done.stderr
    del world.env["ALICE_UPDATE_HANDOFF"]

    ok(world.update_from_outside("--rollback", "--yes"))
    assert git(world.root, "rev-parse", "HEAD") == old
    assert world.snapshot() == before
    assert world.running_image()


def test_following_master_is_respected(world: World) -> None:
    world.install()
    world.publish("0.43.0")
    assert "--switch-to-releases" in refused(world.update_from_outside("--yes"))
    with open(world.env_file, "a") as fh:
        fh.write("ALICE_UPDATE_CHANNEL=master\n")
    before = world.snapshot()
    assert "development version" in refused(
        world.update_from_outside("--yes", "--switch-to-releases"))
    assert world.snapshot() == before


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT])
def test_interrupted_while_building(world: World, sig: int) -> None:
    world.install()
    world.publish("0.43.0")
    before = world.snapshot()
    (world.docker_dir / "hang-build").touch()
    proc = subprocess.Popen(
        [str(REPO / "bin/alice-update"), "--root", str(world.root), "--yes", "--switch-to-releases"],
        env=world.env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    builds = world.calls().count("compose build alice")
    deadline = time.time() + 30
    while world.calls().count("compose build alice") == builds and time.time() < deadline:
        time.sleep(0.05)
    proc.send_signal(sig)
    _, err = proc.communicate(timeout=30)
    assert proc.returncode == 1, err
    assert world.snapshot() == before
    assert world.running_image()


def test_killed_half_way_is_recoverable(world: World) -> None:
    """Power loss: no cleanup ran. The next command must sort it out."""
    world.install()

    def dies(root: Path) -> None:
        # Kill alice-update itself, after the first migration has written.
        (root / "migrations/0009_powercut.py").write_text(
            'import os, signal\nSCOPE = "mind"\nDESCRIPTION = "Power cut"\n'
            'def migrate(ctx):\n    if ctx._journal: os.kill(os.getppid(), signal.SIGKILL)\n')

    world.publish("0.43.0", dies)
    (world.root / "sandbox/litellm/config.yaml").write_text("my: models\n")
    before, image = world.snapshot(), world.running_image()
    done = world.update_from_outside("--yes", "--switch-to-releases")
    assert done.returncode == -signal.SIGKILL
    time.sleep(0.5)
    assert world.docker()["container"]["status"] == "exited"
    assert "--rollback" in refused(world.update_from_outside("--yes", "--switch-to-releases"))
    ok(world.update_from_outside("--rollback", "--yes"))
    assert world.snapshot() == before
    assert world.running_image() == image


def test_no_releases_is_explained(world: World) -> None:
    world.install()
    assert "ALICE_UPDATE_SOURCE" in refused(world.update_from_outside("--check"))


def test_an_empty_container_is_not_waited_for() -> None:
    """Seen with 0.42.1: all services ended, and 30 more minutes of sleep."""
    loader = SourceFileLoader("alice_update", str(REPO / "bin/alice-update"))
    tool = module_from_spec(spec_from_loader("alice_update", loader))
    loader.exec_module(tool)
    init = ("PID   COMMAND\n"
            "10    /package/admin/s6/command/s6-svscan -d4 -- /run/service\n"
            "11    s6-supervise s6-linux-init-shutdownd\n"
            "12    /package/admin/s6-linux-init/command/s6-linux-init-shutdownd -d3 -g 1800000\n")
    assert tool.only_s6_left(init)
    assert not tool.only_s6_left(init + "13    s6-supervise alice-speaking\n")
    assert not tool.only_s6_left(init + "14    /opt/alice-venv/bin/python -m alice_speaking\n")
    assert not tool.only_s6_left("")  # docker did not answer
