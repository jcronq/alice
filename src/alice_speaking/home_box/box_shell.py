"""The shell of a boxed turn. Started by the harness in place of ``bash``, or by the daemon: locks itself in, runs the command,
and ends everything the command has left behind. Standard library only.

A small script, made for each turn, names a JSON file with the limits in ``LIMITS`` and runs this file. Called like bash
(``-c "command"``), or as ``-- program arguments``.

Three processes: this one waits. A guard, in a session of its own, holds the command and ends it when either is over; it is in
a lock of its own (signals only), so nothing in the command can end the guard, and "everybody I may send a signal to" is
exactly what the command has started, wherever that has hidden. The command is in the second lock, the box itself.
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import pathlib
import re
import resource
import select
import signal
import struct
import sys
import time

_SRC = pathlib.Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_SRC / "alice_subject"), str(_SRC / "eval" / "pi_shadow")]

import box_launch  # noqa: E402
import confine  # noqa: E402

BASH = "/bin/bash"
#: Claude Code wants to know where a command has ended, in a file of its own. It begins in the work folder each time instead.
_WHERE_IT_ENDED = re.compile(r"(&& pwd -P >\| )(\S+)\s*$")
#: It cannot be held in: nothing was started.
NOT_HELD = 126
_SIGNALS_ONLY = 1 << 1


def _prctl(option: int, value: int) -> None:
    if ctypes.CDLL(None, use_errno=True).prctl(option, value, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl")


def command_of(argv: list[str]) -> list[str]:
    if argv[:1] == ["--"] and len(argv) > 1:
        return argv[1:]
    if "-c" not in argv or argv.index("-c") + 1 >= len(argv):
        raise SystemExit("only -c or -- here")
    # A login shell would look for its own settings. ``-l`` may stand before or behind ``-c``.
    words = [a for a in argv if a not in ("-c", "-l")]
    return [BASH, "-c", _WHERE_IT_ENDED.sub(r"\1/dev/null", words[0]), *words[1:]]


def _own_signals_only(outside: int) -> None:
    """From here on this process can send signals to what it starts and to nobody else. Tried, not believed."""
    if not confine.available():
        raise OSError("this kernel can't hold signals in")
    attr = struct.pack("QQQ", 0, 0, _SIGNALS_ONLY)
    rules = confine._syscall(confine._CREATE, attr, ctypes.c_size_t(len(attr)), ctypes.c_uint(0))
    _prctl(confine._PR_SET_NO_NEW_PRIVS, 1)
    confine._syscall(confine._RESTRICT, rules, ctypes.c_uint(0))
    os.close(rules)
    try:
        os.kill(outside, 0)
    except PermissionError:
        return
    raise OSError("signals aren't held in")


def _be_the_command(limits: dict, command: list[str]) -> None:
    with contextlib.suppress(OSError), open("/proc/self/oom_score_adj", "w") as fh:
        fh.write("1000")                       # if memory gets short, this goes first
    with contextlib.suppress(OSError):
        os.nice(5)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_FSIZE, (limits["file_bytes"], limits["file_bytes"]))
    _prctl(1, signal.SIGKILL)                  # when the guard dies
    os.chdir(limits["cwd"])
    os.closerange(3, 1 << 20)
    os.umask(0o077)
    read = [*limits["read"], "/proc/self"]
    confine.confine(write=limits["write"], read=read, directories=[*read, *limits["write"]], ports=limits["ports"])
    box_launch.no_other_ways(strict=True)
    os.execve(command[0], command, limits["env"])


def _end_all() -> None:
    """In the guard: until nothing is left of it."""
    until = time.monotonic() + 10
    while time.monotonic() < until:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(-1, signal.SIGKILL)        # everybody it may reach: see _own_signals_only
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            return
        time.sleep(0.002)


def _guard(limits: dict, command: list[str], waiting: int, alive: int) -> int:
    os.setsid()
    _prctl(36, 1)                              # what the command leaves behind becomes its own
    _own_signals_only(waiting)
    child = os.fork()
    if child == 0:
        try:
            _be_the_command(limits, command)
        except BaseException as exc:  # noqa: BLE001 — there is nobody else to tell
            os.write(2, f"The command wasn't started: it can't be held in here ({type(exc).__name__}: {exc}).\n".encode())
        os._exit(NOT_HELD)
    status = None
    try:
        poll = select.poll()
        for fd in (os.pidfd_open(child), alive):
            poll.register(fd, select.POLLIN)
        poll.poll()
        done = os.waitpid(child, os.WNOHANG)
        status = done[1] if done[0] else None
    finally:
        _end_all()
    return NOT_HELD if status is None else os.waitstatus_to_exitcode(status)


def main(limits_file: str) -> None:
    limits = json.loads(pathlib.Path(limits_file).read_text(encoding="utf-8"))
    command, here = command_of(sys.argv[1:]), os.getpid()
    alive, held = os.pipe()
    guard = os.fork()
    if guard == 0:
        code = NOT_HELD
        try:
            os.close(held)
            code = _guard(limits, command, here, alive)
        except BaseException as exc:  # noqa: BLE001
            os.write(2, f"The command wasn't started: it can't be held in here ({type(exc).__name__}: {exc}).\n".encode())
        finally:
            os._exit(code if code >= 0 else 128 - code)
    os.close(alive)
    _, status = os.waitpid(guard, 0)
    os._exit(os.waitstatus_to_exitcode(status) if os.WIFEXITED(status) else NOT_HELD)


if __name__ == "__main__":
    main(sys.argv.pop(1))
