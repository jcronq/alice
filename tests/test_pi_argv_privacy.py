"""Prompt privacy for PiKernel: no turn content in pi's argv or env.

A fake ``pi`` (Python, set via ``ALICE_PI_BIN``) records what the kernel
actually handed the child process: ``/proc/self/cmdline``,
``/proc/self/environ``, the raw stdin bytes, and the contents / modes of
the ``--append-system-prompt`` file (read at startup, like real pi
0.71.0). Fakes only — no live model, no live Alice.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import stat
import sys

import pytest

from core.events import CapturingEmitter
from core.kernel import KernelSpec
from kernels.pi import kernel as pi_kernel_mod
from kernels.pi.kernel import PiKernel
from kernels.pi.steer import PiSteerInbox


_FAKE_PI = r'''
import json, os, pathlib, sys, time

rec = pathlib.Path(os.environ["FAKE_PI_RECORD"])

def atomic_write(path, text):
    # The test polls for the file; never let it see a partial write.
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)
mode = os.environ.get("FAKE_PI_MODE", "ok")
args = sys.argv[1:]
out = {
    "cmdline": open("/proc/self/cmdline", "rb").read().decode("utf-8", "replace"),
    "environ": open("/proc/self/environ", "rb").read().decode("utf-8", "replace"),
    "argv": args,
    "pid": os.getpid(),
}
if "--append-system-prompt" in args:
    path = args[args.index("--append-system-prompt") + 1]
    out["append_path"] = path
    st = os.stat(path)
    out["append_mode"] = st.st_mode & 0o777
    out["append_dir_mode"] = os.stat(os.path.dirname(path)).st_mode & 0o777
    out["append_bytes"] = open(path, "rb").read().hex()
if mode == "hang_before_stdin":
    atomic_write(rec, json.dumps(out))
    time.sleep(60)
data = sys.stdin.buffer.read()
out["stdin"] = data.hex()
atomic_write(rec, json.dumps(out))
if mode == "hang_before_event":
    time.sleep(60)
print(json.dumps({"type": "session", "version": 3, "id": "sess-fake", "cwd": "/tmp"}), flush=True)
if mode == "hang_after_event":
    # Startup done: kernel should have deleted the prompt dir by now.
    rec2 = rec.with_suffix(".after")
    time.sleep(0.5)
    atomic_write(rec2, json.dumps({"append_exists": os.path.exists(out.get("append_path", ""))}))
    time.sleep(60)
if mode == "error":
    sys.stderr.write("boom\n")
    sys.exit(1)
print(json.dumps({"type": "agent_end", "messages": []}), flush=True)
'''


# Unicode (multi-byte, astral, RTL, combining, NUL-free) and > ARG_MAX:
# Linux caps a single argv string at 128 KiB and the whole argv+env at
# ~2 MiB, so this prompt could never have been passed through argv.
_UNICODE = "Jason says: héllo — ünïcödé ✓ 🦙🧠 שלום 你好 é \t\"quotes\" $HOME `x` @file -p --flag\n"
_SECRET_MARK = "PRIVATE-TURN-CONTENT-7f3a"
_BIG_PROMPT = _SECRET_MARK + "\n" + (_UNICODE * 40_000) + "END-" + _SECRET_MARK
_SYSTEM = "SYSTEM-CONTEXT-91be: vault excerpt ✓ 🦙 — Katie's note\nline2"


@pytest.fixture
def fake_pi(tmp_path, monkeypatch):
    script = tmp_path / "fake-pi"
    script.write_text(f"#!{sys.executable}\n" + _FAKE_PI)
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    record = tmp_path / "record.json"
    monkeypatch.setenv("ALICE_PI_BIN", str(script))
    monkeypatch.setenv("FAKE_PI_RECORD", str(record))
    monkeypatch.setenv("ALICE_PI_SESSION_DIR", str(tmp_path / "sessions"))
    monkeypatch.setattr(pi_kernel_mod, "ensure_pi_models_json", lambda emit=None: None)
    monkeypatch.setattr(PiKernel, "_discover_mcp_tools", lambda self: [])
    return record


def _load(record: pathlib.Path) -> dict:
    return json.loads(record.read_text())


def _assert_no_content(rec: dict, *needles: str) -> None:
    for needle in needles:
        assert needle not in rec["cmdline"], "content leaked into argv"
        assert needle not in rec["environ"], "content leaked into env"
        assert all(needle not in a for a in rec["argv"])


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # Reaped zombie check: /proc entry state.
    try:
        st = pathlib.Path(f"/proc/{pid}/stat").read_text().split()[2]
    except OSError:
        return False
    return st != "Z"


@pytest.mark.asyncio
async def test_prompt_on_stdin_byte_exact_and_not_in_argv_or_env(fake_pi) -> None:
    assert len(_BIG_PROMPT.encode()) > 2 * 1024 * 1024  # > typical ARG_MAX
    result = await PiKernel(CapturingEmitter()).run(
        _BIG_PROMPT,
        KernelSpec(model="m", append_system_prompt=_SYSTEM),
    )
    assert not result.is_error
    rec = _load(fake_pi)
    assert bytes.fromhex(rec["stdin"]) == _BIG_PROMPT.encode("utf-8")
    assert bytes.fromhex(rec["append_bytes"]) == _SYSTEM.encode("utf-8")
    _assert_no_content(rec, _SECRET_MARK, "SYSTEM-CONTEXT-91be", "héllo", "🦙")
    # Private file: 0600 in a 0700 dir, removed after the turn.
    assert rec["append_mode"] == 0o600
    assert rec["append_dir_mode"] == 0o700
    assert not os.path.exists(rec["append_path"])
    assert not os.path.exists(os.path.dirname(rec["append_path"]))


@pytest.mark.asyncio
async def test_small_unicode_prompt_round_trips(fake_pi) -> None:
    await PiKernel(CapturingEmitter()).run(_UNICODE, KernelSpec(model="m"))
    rec = _load(fake_pi)
    assert bytes.fromhex(rec["stdin"]) == _UNICODE.encode("utf-8")
    assert "append_path" not in rec  # no system prompt → no file, no flag
    _assert_no_content(rec, "Jason says", "héllo")


@pytest.mark.asyncio
async def test_prompt_file_removed_on_pi_error(fake_pi, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_PI_MODE", "error")
    with pytest.raises(RuntimeError, match="pi exited 1"):
        await PiKernel(CapturingEmitter()).run(
            "secret prompt", KernelSpec(model="m", append_system_prompt=_SYSTEM)
        )
    rec = _load(fake_pi)
    assert not os.path.exists(os.path.dirname(rec["append_path"]))


@pytest.mark.asyncio
async def test_prompt_file_removed_as_soon_as_pi_emits(fake_pi, monkeypatch) -> None:
    """Pi has read its startup files before the first event; the kernel
    deletes them then, not at turn end."""
    monkeypatch.setenv("FAKE_PI_MODE", "hang_after_event")
    task = asyncio.create_task(
        PiKernel(CapturingEmitter()).run(
            "p", KernelSpec(model="m", append_system_prompt=_SYSTEM)
        )
    )
    after = fake_pi.with_suffix(".after")
    for _ in range(100):
        if after.exists():
            break
        await asyncio.sleep(0.05)
    assert json.loads(after.read_text()) == {"append_exists": False}
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["hang_before_stdin", "hang_before_event"])
async def test_cancel_removes_prompt_file_and_kills_pi(fake_pi, monkeypatch, mode) -> None:
    monkeypatch.setenv("FAKE_PI_MODE", mode)
    task = asyncio.create_task(
        PiKernel(CapturingEmitter()).run(
            _BIG_PROMPT, KernelSpec(model="m", append_system_prompt=_SYSTEM)
        )
    )
    for _ in range(100):
        if fake_pi.exists():
            break
        await asyncio.sleep(0.05)
    rec = _load(fake_pi)
    assert os.path.exists(rec["append_path"])  # still mid-startup
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=10)
    assert not os.path.exists(os.path.dirname(rec["append_path"]))
    assert not _pid_alive(rec["pid"])


@pytest.mark.asyncio
async def test_timeout_removes_prompt_file_and_closeout_uses_stdin(
    fake_pi, monkeypatch
) -> None:
    monkeypatch.setenv("FAKE_PI_MODE", "hang_before_event")
    monkeypatch.setattr(pi_kernel_mod, "_CLOSEOUT_MAX_SECONDS", 1)
    result = await asyncio.wait_for(
        PiKernel(CapturingEmitter()).run(
            "main secret", KernelSpec(model="m", max_seconds=1, append_system_prompt=_SYSTEM)
        ),
        timeout=20,
    )
    assert result.error == "timeout"
    rec = _load(fake_pi)  # the close-out run's record
    stdin = bytes.fromhex(rec["stdin"]).decode()
    assert "close-out" in stdin
    _assert_no_content(rec, "close-out", "active-thread.md", "SYSTEM-CONTEXT-91be")
    assert not os.path.exists(os.path.dirname(rec["append_path"]))
    assert not _pid_alive(rec["pid"])


def test_build_argv_never_contains_content(tmp_path) -> None:
    spec = KernelSpec(model="m", append_system_prompt=_SYSTEM)
    argv = PiKernel(CapturingEmitter())._build_argv(spec)
    assert not any("SYSTEM-CONTEXT" in a for a in argv)
    assert "--append-system-prompt" not in argv  # path only, via _launch


def test_steer_inbox_files_are_private(tmp_path) -> None:
    inbox = PiSteerInbox(tmp_path / "steer" / "turn").open()
    assert inbox.push("e1", "follow-up from Jason")
    assert stat.S_IMODE(inbox.directory.stat().st_mode) == 0o700
    files = list(inbox.directory.glob("*.json"))
    assert files and all(stat.S_IMODE(f.stat().st_mode) == 0o600 for f in files)
    inbox.close()


@pytest.mark.parametrize(
    "module",
    ["alice_bug_fix_dispatcher.main", "watchers.ci_remediation"],
)
def test_detached_claude_workers_take_prompt_on_stdin(tmp_path, monkeypatch, module):
    """Bug-fix / CI-remediation workers: ``claude -p`` gets the prompt
    (user-filed bug text) on stdin, not as an argv string."""
    import importlib

    mod = importlib.import_module(module)
    seen: dict = {}

    class _FakeProc:
        pid = 4242

    def fake_popen(argv, **kw):
        seen["argv"] = list(argv)
        seen["stdin"] = kw["stdin"].read()
        return _FakeProc()

    monkeypatch.setattr(mod.subprocess, "Popen", fake_popen)
    for name in ("_emit_bug_fix_dispatch_row", "_emit_ci_remediation_dispatch_row"):
        if hasattr(mod, name):
            monkeypatch.setattr(mod, name, lambda *a, **k: None)
    prompt = _SECRET_MARK + " bug report: " + _UNICODE * 50
    if module.startswith("alice_bug_fix"):
        mod._spawn_claude_detached(1, tmp_path, prompt)
    else:
        mod._spawn_claude_detached(tmp_path, prompt)
    assert seen["stdin"] == prompt.encode("utf-8")
    assert not any(_SECRET_MARK in a for a in seen["argv"])
    assert seen["argv"][:2] == ["claude", "-p"]
