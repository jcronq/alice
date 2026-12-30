"""Started in place of a program: locks itself in, then becomes it. Standard library only.

``ALICE_SUBJECT_BOX`` names a JSON file: ``command``, ``write``, ``read``, ``ports``, ``env`` (what is set), ``keep`` (names
or beginnings of names that are passed on from outside). The kernel holds to it whatever the program starts:

* Landlock: files only in the places named, also for listing folders; TCP only to the ports named; no signals to
  others, and nothing of other processes that needs more than their name.
* seccomp: no unix sockets (one of them takes orders as the owner), and none of the ways to open a connection that
  Landlock doesn't see: MPTCP and other protocols, TCP fast open, io_uring.

If any of that can't be set up, nothing is started.
"""

from __future__ import annotations

import ctypes
import errno
import json
import os
import pathlib
import platform
import struct
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "eval" / "pi_shadow"))

from confine import confine  # noqa: E402

_LD, _JEQ, _JGE, _JSET, _RET = 0x20, 0x15, 0x35, 0x45, 0x06
_ALLOW, _KILL, _ERRNO = 0x7FFF0000, 0x80000000, 0x00050000
_ARCH_X86_64, _X32 = 0xC000003E, 0x40000000
_SOCKET, _SENDTO, _SENDMSG, _SENDMMSG, _IO_URING_SETUP = 41, 44, 46, 307, 425
_INET, _INET6, _NETLINK = 2, 10, 16
_FASTOPEN = 0x20000000


def _arg(n: int) -> int:
    return 16 + 8 * n       # the low half


def _no(number: int) -> tuple[int, int, int, int]:
    return (_RET, 0, 0, _ERRNO | number)


def program() -> list[tuple[int, int, int, int]]:
    ok = (_RET, 0, 0, _ALLOW)
    out = [(_LD, 0, 0, 4), (_JEQ, 1, 0, _ARCH_X86_64), (_RET, 0, 0, _KILL), (_LD, 0, 0, 0),
           (_JGE, 0, 1, _X32), _no(errno.ENOSYS)]

    def when(number: int, *then: tuple[int, int, int, int]) -> None:
        out.append((_JEQ, 0, len(then), number))
        out.extend(then)

    when(_IO_URING_SETUP, _no(errno.ENOSYS))
    when(_SOCKET,
         (_LD, 0, 0, _arg(0)),
         (_JEQ, 0, 1, _NETLINK), ok,                # which addresses do I have
         (_JEQ, 2, 0, _INET), (_JEQ, 1, 0, _INET6), _no(errno.EACCES),
         (_LD, 0, 0, _arg(2)),
         (_JEQ, 2, 0, 0), (_JEQ, 1, 0, 6), (_JEQ, 0, 1, 17), ok, _no(errno.EPROTONOSUPPORT))
    for number, flags in ((_SENDTO, 3), (_SENDMSG, 2), (_SENDMMSG, 3)):
        when(number, (_LD, 0, 0, _arg(flags)), (_JSET, 0, 1, _FASTOPEN), _no(errno.EOPNOTSUPP), ok)
    return [*out, ok]


def no_other_ways() -> None:
    if platform.machine() != "x86_64":
        raise OSError("the list of system calls is for x86-64 only")
    code = b"".join(struct.pack("HBBI", *line) for line in program())
    kept = ctypes.create_string_buffer(code, len(code))
    head = ctypes.create_string_buffer(struct.pack("HxxxxxxP", len(code) // 8, ctypes.addressof(kept)))
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.syscall(ctypes.c_long(317), ctypes.c_uint(1), ctypes.c_uint(0), head) != 0:
        raise OSError(ctypes.get_errno(), "seccomp")


def main() -> None:
    limits = json.loads(pathlib.Path(os.environ["ALICE_SUBJECT_BOX"]).read_text())
    read = [*limits["read"], "/proc/self"]
    # The kernel gives the system prompt to Claude Code in a file of its own for each turn.
    for flag, value in zip(sys.argv, sys.argv[1:]):
        if flag in ("--append-system-prompt-file", "--system-prompt-file"):
            read.append(os.path.realpath(value))
    env = {k: v for k, v in os.environ.items() if k.startswith(tuple(limits["keep"]))} | limits["env"]
    env.pop("ALICE_SUBJECT_BOX", None)
    # Nothing that is open here goes along, beside the three it talks through.
    for fd in map(int, os.listdir("/proc/self/fd")):
        if fd > 2:
            try:
                os.set_inheritable(fd, False)
            except OSError:         # the one that made this list
                pass
    confine(write=limits["write"], read=read, directories=[*read, *limits["write"]], ports=limits["ports"])
    no_other_ways()
    command = limits["command"]
    os.execve(command[0], [*command, *sys.argv[1:]], env)


if __name__ == "__main__":
    main()
