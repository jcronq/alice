"""No test touches the running Alice, in whatever way the code goes about it."""

from __future__ import annotations

import os
import pathlib
import socket
import subprocess
import sys

import pytest

# A name nobody watches for: should the guard ever fail, this test must not restart her.
PROBE = "/state/worker/.guard-probe/x"


def tried() -> list[str]:
    """What the guard wrote down; taken away, so that this test passes."""
    f = sys.modules["sitecustomize"].record()
    lines = f.read_text().splitlines() if f.exists() else []
    f.unlink(missing_ok=True)
    return lines


@pytest.mark.parametrize("act", [
    lambda: pathlib.Path(PROBE).write_text("{}"),
    lambda: os.replace(__file__ + ".none", PROBE),
    lambda: os.mkdir("/state/worker/.guard-probe"),
    lambda: open(f"{os.getcwd()}/{os.path.relpath(PROBE)}", "a"),         # over "..", from however deep
    lambda: subprocess.run(["bash", "-c", f"echo '{{}}' > {PROBE}"]),
    lambda: subprocess.run(["bash", "-c", "s6-svc -? x"]),
    lambda: subprocess.run(["bash", "-c", "true && signal-cli --version"]),
    lambda: open("/home/alice/alice-mind/.guard-probe", "a"),
    lambda: socket.create_connection(("127.0.0.1", 8080), timeout=1),
])
def test_what_is_hers_is_refused_and_written_down(act) -> None:
    with pytest.raises(PermissionError, match="a test on the live Alice"):
        act()
    assert tried()


def test_a_real_program_is_refused_and_a_made_up_one_is_not(tmp_path, monkeypatch) -> None:
    guard = sys.modules["sitecustomize"]
    monkeypatch.setattr(guard, "there", lambda *_a: True)      # CI has no signal-cli
    for command in (["signal-cli", "--version"], ["docker", "exec", "alice", "s6-svc", "-t", "/run/service/alice-speaking"]):
        with pytest.raises(PermissionError, match="a test on the live Alice"):
            subprocess.run(command)
    monkeypatch.undo()
    assert len(tried()) == 2
    fake = tmp_path / "signal-cli"
    fake.write_text("#!/bin/sh\necho made up\n")
    fake.chmod(0o755)
    assert subprocess.run([str(fake), "send"], capture_output=True, text=True).stdout == "made up\n"
    with pytest.raises(FileNotFoundError):
        subprocess.run(["no-such-runtime", "exec", "alice", "s6-svc", "-t", "/run/service/alice-speaking"])
    assert not tried()


def test_a_child_process_is_kept_out_too() -> None:
    code = "import os; print('there', flush=True); open('/state/' + 'worker/.guard-probe/x', 'w')"
    run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert run.stdout == "there\n" and "a test on the live Alice" in run.stderr
    assert tried() == [PROBE]


def test_the_paths_built_into_our_code_are_the_tests_own() -> None:
    from alice_forge.dispatcher import spawn
    from alice_speaking import turn_runner
    from alice_speaking.internal import surfaces
    from alice_speaking.tools import deploy
    from status_site.sources import pipeline_liveness

    home = str(sys.modules["sitecustomize"].own())
    turn_runner._write_watchdog_sentinel("a test")
    assert pathlib.Path(home, "state/worker/reload-requested").is_file()
    for path in (deploy._SENTINEL_PATH, deploy._COZYLOBE_SENTINEL_PATH, surfaces.SPEAKING_LIVENESS_PATH,
                 *pipeline_liveness.DEFAULT_SPAWN_ROOTS, spawn.spawn_agent.__kwdefaults__["spawn_dir"]):
        assert str(path).startswith(home + "/state/worker/")
    assert not tried()


def test_this_working_copy_is_not_hers(tmp_path) -> None:
    guard = sys.modules["sitecustomize"]
    assert not guard.is_state(__file__) and not guard.is_state(str(tmp_path)) and not guard.is_state(sys.executable)
    assert guard.is_state("/state/worker/reload-requested") and guard.is_state("/state/worker")


def test_a_test_that_swallows_the_error_fails(tmp_path) -> None:
    """The one of 30 December: the turn runner catches everything around its write."""
    here = pathlib.Path(__file__).parents[1]
    (tmp_path / "conftest.py").write_text((here / "conftest.py").read_text().replace("Path(__file__).resolve().parent", f"Path({str(here)!r})"))
    (tmp_path / "test_it.py").write_text(
        "def test_it():\n    try:\n        open('/state/worker/.guard-probe/x', 'w')\n    except OSError:\n        pass\n")
    run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(tmp_path)],
                         capture_output=True, text=True, cwd=tmp_path)
    tried()
    assert run.returncode == 1 and "the test touched the live Alice: ['/state/worker/.guard-probe/x']" in run.stdout
