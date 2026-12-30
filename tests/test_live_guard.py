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
    lambda: open(f"{os.getcwd()}/../../../../state/worker/.guard-probe/x", "a"),
    lambda: subprocess.run(["bash", "-c", f"echo '{{}}' > {PROBE}"]),
    lambda: subprocess.run(["signal-cli", "--version"]),
    lambda: subprocess.run(["s6-svc", "-?"]),
    lambda: socket.create_connection(("127.0.0.1", 8080), timeout=1),
])
def test_what_is_hers_is_refused_and_written_down(act) -> None:
    with pytest.raises(PermissionError, match="a test on the live Alice"):
        act()
    assert tried()


def test_a_child_process_is_kept_out_too() -> None:
    code = f"import os; print('there', flush=True); open('/state/' + 'worker/.guard-probe/x', 'w')"
    run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert run.stdout == "there\n" and "a test on the live Alice" in run.stderr
    assert tried() == [PROBE]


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
