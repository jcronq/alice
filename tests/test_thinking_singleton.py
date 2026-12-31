"""Thinking-wake singleton lock + wake-file provenance.

Design: ``cortex-memory/research/2026-12-22-thinking-wake-singleton-gap-design.md``.
All tests use stubbed backends (``run_wake`` replaced) — no LLM is ever
contacted.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys
import textwrap
import time

import pytest
import yaml

from alice_thinking import singleton
from alice_thinking import wake as wake_module
from tests.test_thinking_wake import _stub_main_dependencies

SRC = pathlib.Path(__file__).resolve().parents[1] / "src"


def _argv(tmp_path: pathlib.Path) -> list[str]:
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config/model.yml").write_text("thinking:\n  enabled: true\n")
    return [
        "alice-think",
        "--mind",
        str(tmp_path),
        "--state-dir",
        str(tmp_path / "state"),
        "--log",
        str(tmp_path / "thinking.log"),
    ]


def _hold_in_subprocess(script: str) -> subprocess.Popen:
    """Run ``script`` in a child python; it must print READY once it
    holds whatever lock it takes, then block on stdin."""
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env={**os.environ, "PYTHONPATH": str(SRC)},
        text=True,
    )
    line = proc.stdout.readline().strip()
    assert line == "READY", f"holder failed to start: {line!r}"
    return proc


def _release(proc: subprocess.Popen) -> None:
    proc.stdin.close()
    proc.wait(timeout=10)


# ---------- lock primitive ----------


def test_acquire_is_exclusive_and_released(tmp_path):
    fd = singleton.acquire_wake_lock(tmp_path)
    assert fd is not None
    # A second open file description conflicts even in the same process.
    assert singleton.acquire_wake_lock(tmp_path) is None
    assert singleton.read_lock_holder(tmp_path) == os.getpid()
    singleton.release_wake_lock(fd)
    fd2 = singleton.acquire_wake_lock(tmp_path)
    assert fd2 is not None
    singleton.release_wake_lock(fd2)


def test_lock_fd_not_inherited_by_children(tmp_path):
    fd = singleton.acquire_wake_lock(tmp_path)
    try:
        assert os.get_inheritable(fd) is False
    finally:
        singleton.release_wake_lock(fd)


# ---------- two concurrent invocations ----------


def test_second_concurrent_wake_exits_zero_with_skipped_concurrent(
    monkeypatch, tmp_path
):
    """A wake already holds the lock (separate process) → main() returns
    0, never reaches run_wake, emits skipped_concurrent."""
    state = tmp_path / "state"
    holder = _hold_in_subprocess(
        textwrap.dedent(
            f"""
            import pathlib, sys
            from alice_thinking import singleton
            fd = singleton.acquire_wake_lock(pathlib.Path({str(state)!r}))
            assert fd is not None
            print("READY", flush=True)
            sys.stdin.read()
            """
        )
    )
    try:
        captured = _stub_main_dependencies(monkeypatch, tmp_path, phase_value=None)
        monkeypatch.setattr("sys.argv", _argv(tmp_path))
        rc = wake_module.main()
    finally:
        _release(holder)

    assert rc == 0
    assert captured["runs"] == [], "second wake must not run the kernel"
    skipped = [f for ev, f in captured["events_in"] if ev == "skipped_concurrent"]
    assert len(skipped) == 1
    assert skipped[0]["holder_pid"] == holder.pid
    assert skipped[0]["lock_path"].endswith(singleton.WAKE_LOCK_NAME)


def test_wake_runs_again_after_holder_exits(monkeypatch, tmp_path):
    state = tmp_path / "state"
    holder = _hold_in_subprocess(
        f"import pathlib,sys\nfrom alice_thinking import singleton\n"
        f"fd = singleton.acquire_wake_lock(pathlib.Path({str(state)!r}))\n"
        f"print('READY', flush=True)\nsys.stdin.read()\n"
    )
    _release(holder)
    captured = _stub_main_dependencies(monkeypatch, tmp_path, phase_value=None)
    monkeypatch.setattr("sys.argv", _argv(tmp_path))
    assert wake_module.main() == 0
    assert len(captured["runs"]) == 1


def test_quick_wake_is_exempt_from_lock(monkeypatch, tmp_path):
    fd = singleton.acquire_wake_lock(tmp_path / "state")
    try:
        captured = _stub_main_dependencies(monkeypatch, tmp_path, phase_value=None)
        monkeypatch.setattr("sys.argv", _argv(tmp_path) + ["--quick"])
        assert wake_module.main() == 0
        assert len(captured["runs"]) == 1
    finally:
        singleton.release_wake_lock(fd)


# ---------- s6-wrapped path ----------


@pytest.mark.skipif(shutil.which("flock") is None, reason="flock(1) not installed")
def test_s6_wrapper_flock_does_not_block_internal_lock(tmp_path):
    """Mirror the supervisor: ``flock -n thinking.lock <child>``. The
    child must be able to take the internal sidecar lock while its parent
    holds thinking.lock (no self-deadlock / self-skip)."""
    state = tmp_path / "state"
    state.mkdir()
    outer = state / "thinking.lock"
    outer.touch()
    child = (
        "import pathlib, sys\n"
        "from alice_thinking import singleton\n"
        f"fd = singleton.acquire_wake_lock(pathlib.Path({str(state)!r}))\n"
        "sys.exit(0 if fd is not None else 3)\n"
    )
    res = subprocess.run(
        ["flock", "-n", str(outer), sys.executable, "-c", child],
        env={**os.environ, "PYTHONPATH": str(SRC)},
        timeout=30,
    )
    assert res.returncode == 0


@pytest.mark.skipif(shutil.which("flock") is None, reason="flock(1) not installed")
def test_wake_runs_normally_while_supervisor_lock_held(monkeypatch, tmp_path):
    """Another process (the s6 wrapper) holds thinking.lock; main() still
    runs the wake because its own lock is the sidecar."""
    state = tmp_path / "state"
    state.mkdir()
    outer = state / "thinking.lock"
    outer.touch()
    wrapper = subprocess.Popen(
        ["flock", "-n", str(outer), "sleep", "30"],
    )
    try:
        time.sleep(0.3)
        assert wrapper.poll() is None, "flock wrapper failed to take thinking.lock"
        captured = _stub_main_dependencies(monkeypatch, tmp_path, phase_value=None)
        monkeypatch.setattr("sys.argv", _argv(tmp_path))
        assert wake_module.main() == 0
        assert len(captured["runs"]) == 1
    finally:
        wrapper.kill()
        wrapper.wait()


# ---------- provenance ----------


def _frontmatter(path: pathlib.Path) -> dict:
    text = path.read_text()
    assert text.startswith("---\n")
    return yaml.safe_load(text.split("---\n", 2)[1])


def test_main_stamps_provenance_on_wake_file(monkeypatch, tmp_path):
    captured = _stub_main_dependencies(monkeypatch, tmp_path, phase_value=None)
    written: list[pathlib.Path] = []

    def _fake_run_wake(**kw):
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc)
        day = tmp_path / "inner" / "thoughts" / now.strftime("%Y-%m-%d")
        day.mkdir(parents=True, exist_ok=True)
        f = day / f"{now.strftime('%H%M%S')}-wake.md"
        f.write_text("---\nmode: active\n---\n\nbody line\n")
        written.append(f)
        captured["runs"].append(kw)

        async def _zero():
            return 0

        return _zero()

    monkeypatch.setattr(wake_module, "run_wake", _fake_run_wake)
    monkeypatch.setattr("sys.argv", _argv(tmp_path))
    before = time.time()
    assert wake_module.main() == 0

    assert written
    fm = _frontmatter(written[0])
    assert fm["mode"] == "active"
    assert fm["pid"] == os.getpid()
    assert isinstance(fm["host"], str) and fm["host"]
    for key in ("started_utc", "ended_utc"):
        assert fm[key].endswith("Z")
    assert fm["started_utc"] <= fm["ended_utc"]
    assert written[0].read_text().rstrip().endswith("body line")
    assert before - 2 < time.time()


def test_stamp_skips_old_and_already_stamped_files(tmp_path):
    from datetime import datetime, timezone

    started = time.time()
    day = (
        tmp_path
        / "inner"
        / "thoughts"
        / datetime.now(timezone.utc).strftime("%Y-%m-%d")
    )
    day.mkdir(parents=True)
    old = day / "000001-wake.md"
    old.write_text("---\nmode: active\n---\nold\n")
    os.utime(old, (started - 600, started - 600))
    prior = day / "000002-wake.md"
    prior.write_text('---\nmode: active\nstarted_utc: "x"\n---\nprior\n')
    bare = day / "000003-wake.md"
    bare.write_text("no frontmatter here\n")

    stamped = singleton.stamp_wake_provenance(
        tmp_path, started_ts=started, ended_ts=started + 5, pid=42, host="h"
    )

    assert stamped == [bare]
    assert "pid" not in old.read_text()
    assert prior.read_text().count("started_utc") == 1
    fm = _frontmatter(bare)
    assert fm["pid"] == 42 and fm["host"] == "h"
    assert bare.read_text().endswith("no frontmatter here\n")
