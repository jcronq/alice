"""The system calls a program in :mod:`.shell_box` has. A list of what is allowed;
everything else fails with EPERM. Standard library only.

Not on it, among others: sockets of any kind, changing any file or its
owner, mode or times, locks (they would hold up the live system), new sessions or
process groups (so one kill gets everything a command has started), limits and
priorities of other processes, shared memory, io_uring, ptrace.

Opening a file, starting a program and sending a signal are decided by the supervisor; ``listen``
returns the descriptor on which the kernel asks it.
"""

from __future__ import annotations

import ctypes
import errno
import os
import platform
import struct

OPEN, OPENAT, EXECVE, KILL = 2, 257, 59, 62
_ASK = (OPENAT, OPEN, EXECVE, KILL)
_CLONE, _FCNTL, _IOCTL, _MMAP, _PRLIMIT, _SENDMSG = 56, 72, 16, 9, 302, 46
#: The one descriptor a message may go to: how :mod:`.shell_box` gets the
#: listener out. It is closed before the command begins, and no socket can be made.
HANDOVER = 4
# By number, as in asm/unistd_64.h.
_ALLOWED = (
    0, 1, 3, 4, 5, 6, 7, 8,  # read write close stat fstat lstat poll lseek
    10, 11, 12, 13, 14, 15,  # mprotect munmap brk rt_sigaction rt_sigprocmask rt_sigreturn
    17, 18, 19, 20, 21, 22, 23, 24, 25, 28,  # pread pwrite readv writev access pipe select sched_yield mremap madvise
    32, 33, 34, 35, 36, 37, 38, 39, 40,  # dup dup2 pause nanosleep getitimer alarm setitimer getpid sendfile
    57, 58, 60, 61, 63,  # fork vfork exit wait4 uname
    78, 79, 80, 81, 89, 95, 96, 97, 98, 99, 100,  # getdents getcwd chdir fchdir readlink umask gettimeofday getrlimit getrusage sysinfo times
    102, 104, 107, 108, 110, 111, 115, 118, 120, 121, 124, 125,  # who and what am I
    127, 128, 130, 131, 137, 138, 140,  # rt_sigpending rt_sigtimedwait rt_sigsuspend sigaltstack statfs fstatfs getpriority
    158, 186, 187, 191, 192, 193, 194, 195, 196,  # arch_prctl gettid readahead, reading extended attributes
    201, 202, 204, 217, 218, 219, 221,  # time futex sched_getaffinity getdents64 set_tid_address restart_syscall fadvise64
    222, 223, 224, 225, 226, 228, 229, 230, 231, 232, 233,  # own timers, clocks, exit_group, epoll
    247, 262, 267, 269, 270, 271, 273, 275, 276, 281,  # waitid newfstatat readlinkat faccessat pselect6 ppoll set_robust_list splice tee epoll_pwait
    284, 290, 291, 292, 293, 295, 309, 318, 324, 326, 327,  # eventfd epoll_create1 dup3 pipe2 preadv getcpu getrandom membarrier copy_file_range preadv2
    332, 334, 436, 439, 441,  # statx rseq close_range faccessat2 epoll_pwait2
)
_NEW_NAMESPACES = 0x7E020080
_CLONE_PARENT = 0x8000
#: dup, get and set the descriptor's flags, dup with close-on-exec, pipe size. No locks, leases or signals.
_FCNTL_OK = (0, 1, 2, 3, 4, 1030, 1032)
#: Terminal? How wide? How much is there? Close on exec. Not: a file's attributes.
_IOCTL_OK = (0x5401, 0x5413, 0x541B, 0x5450, 0x5451, 0x540F)

_ARCH = 0xC000003E  # x86-64
_LD, _JEQ, _JSET, _AND, _RET = 0x20, 0x15, 0x45, 0x54, 0x06
_ALLOW, _KILL, _NOTIFY = 0x7FFF0000, 0x80000000, 0x7FC00000
_NO, _NOT_THERE = 0x00050000 | errno.EPERM, 0x00050000 | errno.ENOSYS
_NR, _ARCH_AT = 0, 4


def _arg(n: int) -> int:
    return 16 + 8 * n  # the low half, which is all the kernel looks at in these


def _program() -> list[tuple[int, int, int, int]]:
    out = [(_LD, 0, 0, _ARCH_AT), (_JEQ, 1, 0, _ARCH), (_RET, 0, 0, _KILL), (_LD, 0, 0, _NR)]

    def when(number: int, *then: tuple[int, int, int, int]) -> None:
        out.append((_JEQ, 0, len(then), number))
        out.extend(then)

    def one_of(arg: int, values: tuple[int, ...]) -> list[tuple[int, int, int, int]]:
        checks = [(_JEQ, len(values) - n, 0, v) for n, v in enumerate(values)]
        return [(_LD, 0, 0, _arg(arg)), *checks, (_RET, 0, 0, _NO), (_RET, 0, 0, _ALLOW)]

    for number in _ASK:
        when(number, (_RET, 0, 0, _NOTIFY))
    when(_FCNTL, *one_of(1, _FCNTL_OK))
    when(_IOCTL, *one_of(1, _IOCTL_OK))
    when(_SENDMSG, *one_of(0, (HANDOVER,)))
    when(_PRLIMIT, *one_of(0, (0,)))  # only its own
    when(_CLONE, (_LD, 0, 0, _arg(0)), (_JSET, 0, 1, _NEW_NAMESPACES | _CLONE_PARENT), (_RET, 0, 0, _NO), (_RET, 0, 0, _ALLOW))
    # Memory that is shared and belongs to no file is in none of the limits.
    when(_MMAP, (_LD, 0, 0, _arg(3)), (_AND, 0, 0, 0x21), (_JEQ, 0, 1, 0x21), (_RET, 0, 0, _NO), (_RET, 0, 0, _ALLOW))
    for number in _ALLOWED:
        when(number, (_RET, 0, 0, _ALLOW))
    for number in (435, 437):  # clone3, openat2: their arguments can't be seen; the C library has another way
        when(number, (_RET, 0, 0, _NOT_THERE))
    return [*out, (_RET, 0, 0, _NO)]


def available() -> bool:
    return platform.machine() == "x86_64"


def listen() -> int:
    """Restrict this process and all its children for good. Needs
    ``no_new_privs``, which :func:`.confine.confine` has set."""
    if not available():
        raise OSError("the list of system calls is for x86-64 only")
    code = b"".join(struct.pack("HBBI", *line) for line in _program())
    kept = ctypes.create_string_buffer(code, len(code))
    head = struct.pack("HxxxxxxP", len(code) // 8, ctypes.addressof(kept))
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.syscall(ctypes.c_long(317), ctypes.c_uint(1), ctypes.c_uint(1 << 3), head)
    if fd < 0:
        raise OSError(ctypes.get_errno(), "seccomp")
    return fd
