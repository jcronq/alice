"""Landlock: what a process and all its children may do, enforced by the kernel.

The tool bridge is the first lock on the shadow (:mod:`.policy`), this is the
second: even if pi ran a tool of its own, it could not write a file outside its
private directory, start a program that is not listed, or open a connection to
anything but the model and the bridge. Needs no privileges and cannot be undone
by the process. Standard library only: :mod:`.launch_pi` loads it by path.
"""

from __future__ import annotations

import ctypes
import os
import struct
from typing import Iterable, Optional

EXECUTE, WRITE_FILE, READ_FILE, READ_DIR = (1 << n for n in range(4))
TRUNCATE, IOCTL_DEV = 1 << 14, 1 << 15
_ALL = (1 << 16) - 1
_WRITE = _ALL & ~(EXECUTE | READ_FILE | READ_DIR)
_ON_FILES = EXECUTE | WRITE_FILE | READ_FILE | TRUNCATE | IOCTL_DEV
_CONNECT_TCP = 1 << 1
_SCOPED = 0b11  # no abstract unix sockets, no signals to processes outside
_MIN_ABI = 6  # the first with scopes; network rules came with 4

_CREATE, _ADD, _RESTRICT = 444, 445, 446
_PR_SET_NO_NEW_PRIVS = 38


class ConfineError(RuntimeError):
    """The process could not be confined. The caller must not go on."""


def _syscall(number: int, *args: object) -> int:
    libc = ctypes.CDLL(None, use_errno=True)
    result = libc.syscall(ctypes.c_long(number), *args)
    if result < 0:
        raise ConfineError(f"landlock: {os.strerror(ctypes.get_errno())}")
    return result


def available() -> bool:
    try:
        return _syscall(_CREATE, None, ctypes.c_size_t(0), ctypes.c_uint(1)) >= _MIN_ABI
    except ConfineError:
        return False


def confine(
    *,
    write: Iterable[str],
    read: Optional[Iterable[str]] = None,
    execute: Optional[Iterable[str]] = None,
    ports: Optional[Iterable[int]] = None,
    directories: Optional[Iterable[str]] = None,
) -> None:
    """Limit this process for good. ``write`` lists where it may change
    anything, ``directories`` where it may list them. ``None`` leaves the other
    kinds as they are. Raises :class:`ConfineError` when it can't."""
    if not available():
        raise ConfineError("this kernel has no landlock (6.12 or newer is needed)")
    handled = _WRITE
    rules: dict[str, int] = {}

    def grant(paths: Iterable[str], rights: int) -> None:
        for path in paths:
            if os.path.exists(path):
                rules[path] = rules.get(path, 0) | rights

    if read is not None:
        handled |= READ_FILE
        grant(read, READ_FILE)
        grant(write, READ_FILE)
    if directories is not None:
        handled |= READ_DIR
        grant(directories, READ_DIR)
    if execute is not None:
        handled |= EXECUTE
        grant(execute, EXECUTE | (READ_FILE if read is not None else 0))
    grant(write, _WRITE)
    grant(["/dev/null"], WRITE_FILE | TRUNCATE | (READ_FILE if read is not None else 0))

    # Network and scopes only for pi: the runner starts and stops it.
    net = _CONNECT_TCP if ports is not None else 0
    attr = struct.pack("QQQ", handled, net, _SCOPED if ports is not None else 0)
    ruleset = _syscall(_CREATE, attr, ctypes.c_size_t(len(attr)), ctypes.c_uint(0))
    try:
        for path, rights in rules.items():
            fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            try:
                if not os.path.isdir(path):
                    rights &= _ON_FILES
                rule = struct.pack("=Qi", rights, fd)
                _syscall(_ADD, ruleset, ctypes.c_int(1), rule, ctypes.c_uint(0))
            finally:
                os.close(fd)
        for port in ports or ():
            rule = struct.pack("QQ", _CONNECT_TCP, port)
            _syscall(_ADD, ruleset, ctypes.c_int(2), rule, ctypes.c_uint(0))
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
            raise ConfineError("prctl(no_new_privs) failed")
        _syscall(_RESTRICT, ruleset, ctypes.c_uint(0))
    finally:
        os.close(ruleset)
