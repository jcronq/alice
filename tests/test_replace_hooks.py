"""The owner's config/before-replace.local and config/after-replace.local:
real scripts, a stand-in docker. The hooks write to the stand-in's list of
calls, so the order of everything can be read there."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_alice_update import World, ok, refused

REPO = Path(__file__).resolve().parents[1]
FAKE_DOCKER = REPO / "tests" / "fixtures" / "alice_update"


def add_hook(root: Path, when: str, then: str = "") -> Path:
    path = root / "config" / f"{when}-replace.local"
    path.write_text(f'#!/bin/sh\necho "hook {when} $ALICE_CONTAINER $PWD" >> "$FAKE_DOCKER/calls"\n{then}\n')
    path.chmod(0o755)
    return path


@pytest.fixture
def box(tmp_path: Path):
    root = tmp_path / "alice"
    for name in ("bin", "config", "sandbox"):
        shutil.copytree(REPO / name, root / name, ignore=shutil.ignore_patterns(
            "__pycache__", "*.local.yaml", "*.local", "docker-compose.override.yml"))
    docker = tmp_path / "docker"
    docker.mkdir()
    env = {"HOME": str(tmp_path), "PATH": f"{FAKE_DOCKER}:{os.environ['PATH']}",
           "FAKE_DOCKER": str(docker), "ALICE_UP_TIMEOUT": "5",
           "HEALTH_URL": f"file://{docker}/healthy", "HEALTH_TIMEOUT": "2",
           "SERVICE_PROBE_TIMEOUT": "2", "STABLE_SECONDS": "0"}

    def run(script: str) -> subprocess.CompletedProcess:
        (docker / "calls").write_text("")
        return subprocess.run(["bash", "-c", script], cwd=root, env=env,
                              capture_output=True, text=True, timeout=60)

    run.root, run.docker = root, docker
    run.state = lambda: json.loads((docker / "state.json").read_text())
    run.calls = lambda: (docker / "calls").read_text().splitlines()
    ok(run("bin/alice-up"))
    return run


def changes(calls: list[str]) -> list[str]:
    """Hooks, and calls that alter containers or tags."""
    keep = ("hook", "stop", "start", "rm", "tag", "compose up", "compose stop", "compose down")
    return [c for c in calls if c.startswith(keep)]


REPLACING = ["bin/alice-deploy", "bin/alice-deploy --image alice:other",
             "bin/alice-deploy --rollback", "bin/alice-down --rm"]


def with_images(box) -> None:
    ok(box("for t in other premigration; do docker tag alice:latest alice:$t; done"))


@pytest.mark.parametrize("command", REPLACING)
def test_failing_before_hook_leaves_the_container_and_tags_alone(box, command: str) -> None:
    with_images(box)
    add_hook(box.root, "before", "exit 7")
    before = box.state()
    done = box(command)
    err = refused(done)
    assert "REFUSED" in err and "exit 7" in err and "ALICE_SKIP_BEFORE_REPLACE=1" in err
    assert changes(box.calls()) == [f"hook before alice {box.root}"]
    after = box.state()
    assert after["container"] == before["container"]
    assert after["container"]["status"] == "running"
    after["tags"].pop("alice:staged", None)  # the new build, under a name of its own
    assert after["tags"] == before["tags"]

    # The way past it.
    ok(box(f"ALICE_SKIP_BEFORE_REPLACE=1 {command}"))
    assert box.state()["container"] != before["container"]


@pytest.mark.parametrize("command", REPLACING)
def test_hooks_run_around_the_replacement(box, command: str) -> None:
    with_images(box)
    add_hook(box.root, "before")
    add_hook(box.root, "after")
    ok(box(command))
    calls = changes(box.calls())
    assert calls[0].startswith("hook before")
    assert sum(c.startswith("hook before") for c in calls) == 1
    if command == "bin/alice-down --rm":
        assert calls[1:] == ["compose down"]
        ok(box("bin/alice-up"))  # makes a new one
        assert changes(box.calls())[-1].startswith("hook after")
        ok(box("bin/alice-up"))  # nothing to do
        assert changes(box.calls()) == []
    else:
        assert [c for c in box.calls() if not c.startswith(("logs", "rmi"))][-1].startswith("hook after")
        assert sum(c.startswith("hook after") for c in calls) == 1


def test_deploy_builds_before_the_hook_and_cleans_up(box) -> None:
    add_hook(box.root, "before")
    old = box.state()["tags"]["alice:latest"]
    ok(box("bin/alice-deploy"))
    calls = box.calls()
    assert calls.index("compose build alice") < next(
        i for i, c in enumerate(calls) if c.startswith("hook before"))
    state = box.state()
    assert sorted(state["tags"]) == ["alice:latest", "alice:premigration"]
    assert state["tags"]["alice:premigration"] == old
    assert state["tags"]["alice:latest"] == state["container"]["image"] != old


def test_failing_after_hook_is_loud_and_rolls_nothing_back(box) -> None:
    add_hook(box.root, "after", "exit 1")
    done = box("bin/alice-deploy")
    assert done.returncode == 3
    assert "ATTENTION" in done.stderr and "after-replace.local" in done.stderr
    state = box.state()
    assert state["container"]["status"] == "running"
    assert state["container"]["image"] == state["tags"]["alice:latest"] != state["tags"]["alice:premigration"]


@pytest.mark.parametrize("command", ["bin/alice-down", "bin/alice-down; bin/alice-up", "bin/alice-up",
                                     "bin/alice-deploy --build-only --image alice:next"])
def test_no_hook_where_the_container_stays(box, command: str) -> None:
    add_hook(box.root, "before", "exit 1")
    add_hook(box.root, "after", "exit 1")
    container = box.state()["container"]["id"]
    ok(box(command))
    assert not any(c.startswith("hook") for c in box.calls())
    assert box.state()["container"]["id"] == container


@pytest.mark.parametrize("command", ["bin/alice-deploy", "bin/alice-deploy --rollback"])
def test_dry_run_only_names_the_hooks(box, command: str) -> None:
    names = [str(add_hook(box.root, when, "exit 1")) for when in ("before", "after")]
    before = box.state()
    out = ok(box(f"{command} --dry-run"))
    assert all(f"[dry-run] {name}" in out for name in names)
    assert not any(c.startswith("hook") for c in box.calls())
    assert box.state() == before


def test_stopped_container_is_protected_and_no_container_is_not(box) -> None:
    add_hook(box.root, "before", "exit 1")
    ok(box("bin/alice-down"))
    refused(box("bin/alice-down --rm"))
    assert box.state()["container"]["status"] == "exited"
    ok(box("ALICE_SKIP_BEFORE_REPLACE=1 bin/alice-down --rm"))
    ok(box("bin/alice-deploy"))


@pytest.mark.parametrize("problem", ["not executable", "broken link", "docker does not answer"])
def test_hook_that_cannot_run_refuses(box, problem: str) -> None:
    hook = add_hook(box.root, "before")
    if problem == "not executable":
        hook.chmod(0o644)
    elif problem == "broken link":
        hook.unlink()
        hook.symlink_to("gone")
    else:
        (box.docker / "ps-fails").touch()
    before = box.state()["container"]
    assert "REFUSED" in refused(box("bin/alice-deploy"))
    assert box.state()["container"] == before


# -- alice-update ------------------------------------------------------------


@pytest.fixture
def world(tmp_path: Path) -> World:
    w = World(tmp_path)
    w.publish_old()
    w.install()
    w.publish("0.43.0")
    return w


def hook_calls(world: World) -> list[str]:
    return [c.split()[1] for c in world.calls() if c.startswith("hook")]


def update(world: World) -> subprocess.CompletedProcess:
    return world.update_from_outside("--yes", "--switch-to-releases")


def test_update_and_rollback_run_each_hook_once(world: World) -> None:
    add_hook(world.root, "before")
    add_hook(world.root, "after")
    ok(update(world))
    assert hook_calls(world) == ["before", "after"]
    calls = world.calls()
    at = next(i for i, c in enumerate(calls) if c.startswith("hook before"))
    first_change = next(i for i, c in enumerate(calls) if c.startswith(("stop", "tag")))
    assert max(i for i, c in enumerate(calls[:first_change]) if c.startswith("compose build")) < at < first_change

    # The version gone back to does not know about hooks at all.
    ok(world.update_from_outside("--rollback", "--yes"))
    assert hook_calls(world) == ["before", "after"] * 2


def test_failing_before_hook_calls_the_update_off(world: World) -> None:
    add_hook(world.root, "before", "exit 1")
    before, docker = world.snapshot(), world.docker()
    done = update(world)
    assert "ALICE_SKIP_BEFORE_REPLACE=1" in refused(done)
    assert "Alice was not touched" in done.stdout
    assert world.snapshot() == before
    assert world.docker()["container"] == docker["container"]
    assert world.docker()["tags"] == docker["tags"]
    assert not any(c.startswith(("stop", "tag")) for c in world.calls())


def test_failing_before_hook_calls_the_rollback_off(world: World) -> None:
    ok(update(world))
    add_hook(world.root, "before", "exit 1")
    before, docker = world.snapshot(), world.docker()
    assert "REFUSED" in refused(world.update("--rollback", "--yes"))
    assert world.snapshot() == before
    assert world.docker() == docker


def test_failing_after_hook_does_not_undo_the_update(world: World) -> None:
    add_hook(world.root, "after", "exit 1")
    done = update(world)
    assert done.returncode == 1
    assert "ATTENTION" in done.stdout and "Alice is on 0.43.0 and healthy" in done.stdout
    assert (world.root / "VERSION").read_text() == "0.43.0\n"
    assert world.running_image() == world.docker()["tags"]["alice:latest"]


def test_bad_release_goes_back_without_asking_the_before_hook_again(world: World) -> None:
    add_hook(world.root, "before", '[ ! -e "$FAKE_DOCKER/ran" ] && touch "$FAKE_DOCKER/ran"')
    add_hook(world.root, "after")
    image = world.running_image()
    (world.docker_dir / "bad-image").touch()
    assert "nothing of yours was lost" in refused(update(world))
    assert world.running_image() == image
    assert hook_calls(world) == ["before", "after"]
