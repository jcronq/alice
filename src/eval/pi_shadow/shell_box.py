"""Runs one shell command that can look but not touch. A program of its own:
a JSON request on stdin, a JSON answer on stdout. It ends, and everything the
command has started with it, when the command is over, at a limit, or when its
stdin is closed.

What holds the command, whatever it is made of:

* Landlock: no writing, no file it could open by itself outside the system's own
  directories, only the listed programs, no TCP, no signals.
* seccomp (:mod:`.seccomp`): no sockets at all, and nothing else that changes
  something.
* Files are opened by this process, which stays outside, and handed over: it looks
  at the file it has opened, not at the name, so links and races lead nowhere.
  The same rules as for the shadow's other tools (:mod:`.withheld`, ``places``).
* Limits on processes, memory, output and time. No variables but those given.

If any of it can't be set up, nothing runs. Standard library only.
"""

from __future__ import annotations

import ctypes
import errno
import fcntl
import json
import os
import pathlib
import resource
import select
import signal
import socket
import stat
import struct
import sys
import time
from typing import Any, Optional

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import seccomp  # noqa: E402
from confine import confine  # noqa: E402
from withheld import withheld, within  # noqa: E402

BASH = "/usr/bin/bash"
#: Opened by the command itself; the system's own files.
_SYSTEM = ("/usr/bin", "/usr/lib", "/usr/lib64", "/usr/share")
_SYSTEM_FILES = (
    "/etc/ld.so.cache", "/etc/passwd", "/etc/group", "/etc/nsswitch.conf", "/etc/localtime",
    "/proc/meminfo", "/proc/uptime", "/proc/loadavg", "/proc/cpuinfo",
)
_LOADERS = ("/lib64/ld-linux-x86-64.so.2",)

MORE_PROCESSES = 48
DATA_BYTES, ADDRESS_BYTES, ALL_BYTES = 512 << 20, 2 << 30, 1 << 30
MAX_READ = 50 << 20
KEEP_HEAD, KEEP_TAIL = 64 << 10, 256 << 10
_MAX_NOTES = 20

_RECV, _SEND, _ADDFD = 0xC0502100, 0xC0182101, 0x40182103
_CONTINUE, _ADDFD_SEND = 1, 2
_WRITES = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_AT_FDCWD = -100


def _prctl(option: int, value: int) -> None:
    if ctypes.CDLL(None, use_errno=True).prctl(option, value, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl")


def process_limit() -> int:
    """The user's processes are counted all together, also those outside this
    container, which nobody here can see. So: try where the count is now."""

    def fits(limit: int) -> bool:
        resource.setrlimit(resource.RLIMIT_NPROC, (limit, hard))
        try:
            pid = os.fork()
        except BlockingIOError:
            return False
        if pid == 0:
            os._exit(0)
        os.waitpid(pid, 0)
        return True

    soft, hard = resource.getrlimit(resource.RLIMIT_NPROC)
    low, high = 0, 1 << 20
    while high - low > 1:
        middle = (low + high) // 2
        low, high = (low, middle) if fits(middle) else (middle, high)
    resource.setrlimit(resource.RLIMIT_NPROC, (soft, hard))
    return high + MORE_PROCESSES


class Kept:
    """The beginning and the end of what the command wrote."""

    def __init__(self) -> None:
        self.head, self.tail, self.size = b"", b"", 0

    def add(self, data: bytes) -> None:
        self.size += len(data)
        room = KEEP_HEAD - len(self.head)
        self.head += data[:room]
        self.tail = (self.tail + data[room:] if room < len(data) else self.tail)[-KEEP_TAIL:]


class Box:
    def __init__(self, request: dict[str, Any]) -> None:
        self.request = request
        self.places = [os.path.realpath(p) for p in request["places"]]
        self.programs = frozenset(request["programs"])
        #: Programs that were not started and files that were not written.
        self.refused: dict[str, None] = {}
        self.unwritten: dict[str, None] = {}
        self.out = Kept()
        self.notes = b""

    # -- inside -----------------------------------------------------------

    def _become(self, processes: int, out: int, notes: int, tell: socket.socket) -> None:
        """In the child: gives up everything, then is the command."""
        os.setpgid(0, 0)
        _prctl(1, signal.SIGKILL)  # when the supervisor dies
        os.chdir(self.request["cwd"])
        null = os.open("/dev/null", os.O_RDONLY)
        for fd, target in ((null, 0), (out, 1), (out, 2), (notes, 3), (tell.fileno(), seccomp.HANDOVER)):
            os.dup2(fd, target)
        os.closerange(5, 4096)
        os.nice(5)
        seconds = int(self.request["seconds"]) + 1
        for what, limit in (
            (resource.RLIMIT_NPROC, processes), (resource.RLIMIT_DATA, DATA_BYTES),
            (resource.RLIMIT_AS, ADDRESS_BYTES), (resource.RLIMIT_CPU, seconds), (resource.RLIMIT_FSIZE, 0),
            (resource.RLIMIT_CORE, 0), (resource.RLIMIT_NOFILE, 256),
        ):
            resource.setrlimit(what, (limit, limit))
        system = [*_SYSTEM, *_SYSTEM_FILES]
        confine(write=[], read=system, directories=_SYSTEM, execute=[BASH, *_LOADERS, *self.programs], ports=[])
        handover = socket.socket(fileno=seccomp.HANDOVER)
        listener = seccomp.listen()
        # From here on the kernel asks the supervisor about every file.
        socket.send_fds(handover, [b"x"], [listener])
        os.close(listener)
        os.close(seccomp.HANDOVER)
        os.execve(BASH, ["bash", "--norc", "--noprofile", "-c", self.request["prelude"], "bash", self.request["command"]],
                  self.request["env"])

    # -- the kernel asks --------------------------------------------------

    def _asked(self, listener: int) -> None:
        note = bytearray(80)
        try:
            fcntl.ioctl(listener, _RECV, note)
        except OSError:
            return  # it was killed meanwhile
        call, pid = struct.unpack_from("QI", note)
        number = struct.unpack_from("i", note, 16)[0]
        args = struct.unpack_from("6Q", note, 32)
        given: Optional[int] = None
        try:
            if number == seccomp.EXECVE:
                self._program(pid, args[0])
                answer = 0
            else:
                where, name, flags = (args[0], args[1], args[2]) if number == seccomp.OPENAT else (_AT_FDCWD, args[0], args[1])
                where = struct.unpack("i", struct.pack("I", where & 0xFFFFFFFF))[0]
                given = self._file(pid, where, _string(pid, name), int(flags))
                answer = 0
        except OSError as exc:
            answer = exc.errno or errno.EACCES
        except ValueError:
            answer = errno.EACCES
        try:
            if given is not None:
                close = os.O_CLOEXEC if flags & os.O_CLOEXEC else 0
                fcntl.ioctl(listener, _ADDFD, struct.pack("QIIII", call, _ADDFD_SEND, given, 0, close))
            else:
                # "Go on" is no permission: the command's own limits decide then.
                fcntl.ioctl(listener, _SEND, struct.pack("QqiI", call, 0, -answer, 0 if answer else _CONTINUE))
        except OSError:
            pass
        finally:
            if given is not None:
                os.close(given)

    def _program(self, pid: int, name: int) -> None:
        path = _string(pid, name)
        full = os.path.realpath(path if path.startswith("/") else f"/proc/{pid}/cwd/{path}")
        if full not in self.programs and full != BASH and os.path.isfile(full) and os.access(full, os.X_OK):
            if len(self.refused) < _MAX_NOTES:
                self.refused[os.path.basename(path)] = None

    def _file(self, pid: int, where: int, name: str, flags: int) -> Optional[int]:
        """The file, opened, or None when the command may try by itself."""
        if name.startswith((*(f"{p}/" for p in _SYSTEM), "/proc/", "/dev/")) or name in _SYSTEM_FILES:
            return None
        if flags & _WRITES:
            if len(self.unwritten) < _MAX_NOTES:
                self.unwritten[name] = None
            return None
        if flags & os.O_PATH:
            return None  # nothing can be read by it
        at = None
        if not name.startswith("/"):
            at = os.open(f"/proc/{pid}/cwd" if where == _AT_FDCWD else f"/proc/{pid}/fd/{where}", os.O_PATH)
        try:
            # This opens nothing yet, it only finds it: no waiting at a pipe.
            found = os.open(name, os.O_PATH | os.O_CLOEXEC | flags & (os.O_DIRECTORY | os.O_NOFOLLOW), dir_fd=at)
        finally:
            if at is not None:
                os.close(at)
        try:
            kind = os.fstat(found)
            full = os.readlink(f"/proc/self/fd/{found}")
            if stat.S_ISLNK(kind.st_mode):
                raise OSError(errno.ELOOP, "")
            directory = stat.S_ISDIR(kind.st_mode)
            if (
                not full.startswith("/") or withheld(full) or not kind.st_nlink
                or not (directory or stat.S_ISREG(kind.st_mode) and within(full, self.places))
            ):
                raise OSError(errno.EACCES, "")
            return os.open(f"/proc/self/fd/{found}", os.O_RDONLY | os.O_CLOEXEC)
        finally:
            os.close(found)

    # -- outside ----------------------------------------------------------

    def run(self) -> dict[str, Any]:
        _prctl(36, 1)  # what the command leaves behind becomes ours
        processes = process_limit()
        out, out_in = os.pipe()
        notes, notes_in = os.pipe()
        hear, tell = socket.socketpair()
        child = os.fork()
        if child == 0:
            try:
                self._become(processes, out_in, notes_in, tell)
            except BaseException:  # noqa: BLE001 — there is nobody to tell
                pass
            os._exit(125)
        tell.close()
        os.close(out_in)
        os.close(notes_in)
        why, code = "", None
        try:
            _, listeners, _, _ = socket.recv_fds(hear, 1, 1)
            if len(listeners) != 1:
                raise RuntimeError("the shell could not be locked in")
            ended, listener = os.pidfd_open(child), listeners[0]
            why = self._watch(child, ended, listener, out, notes)
        finally:
            code = self._end(child)
        self._read(out, notes)
        return {
            "code": code, "why": why, "head": self.out.head.decode("utf-8", "replace"),
            "tail": self.out.tail.decode("utf-8", "replace"), "size": self.out.size,
            "refused": list(self.refused), "unwritten": list(self.unwritten),
            "notes": self.notes.decode("utf-8", "replace"),
        }

    def _watch(self, child: int, ended: int, listener: int, out: int, notes: int) -> str:
        """Until the command is over; why it was ended, if it was."""
        for fd in (out, notes):
            os.set_blocking(fd, False)
        poll = select.poll()
        for fd in (0, ended, listener, out, notes):
            poll.register(fd, select.POLLIN)
        until, look = time.monotonic() + self.request["seconds"], 0.0
        while True:
            now = time.monotonic()
            if now >= until:
                return "time"
            if now >= look:
                look = now + 0.1
                if memory(child) > ALL_BYTES:
                    return "memory"
            for fd, event in poll.poll(100):
                if fd == 0:
                    return "stopped"
                if fd == listener:
                    if event & select.POLLIN:
                        self._asked(listener)
                    else:
                        poll.unregister(listener)
                elif fd == ended:
                    return ""
                elif not event & select.POLLIN:
                    poll.unregister(fd)
                elif not self._read(out, notes):
                    return "output"

    def _read(self, out: int, notes: int) -> bool:
        for fd in (notes, out):
            for _ in range(16):
                try:
                    data = os.read(fd, 65536)
                except BlockingIOError:
                    break
                if not data:
                    break
                if fd == out:
                    self.out.add(data)
                else:
                    self.notes = (self.notes + data)[-8192:]
        return self.out.size <= MAX_READ

    def _end(self, child: int) -> int:
        """Nothing can have left the process group, and its number can't have
        been given away, as the child has not been waited for yet."""
        done = os.waitid(os.P_PID, child, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        os.killpg(child, signal.SIGKILL)
        _, status = os.waitpid(child, 0)
        until = time.monotonic() + 5
        while time.monotonic() < until:
            try:
                if os.waitpid(-1, os.WNOHANG)[0] == 0:
                    time.sleep(0.005)
            except ChildProcessError:
                break
        return os.waitstatus_to_exitcode(status) if done else -signal.SIGKILL


def memory(pid: int) -> int:
    """What the command and all it started have in memory."""
    total, left = 0, [os.getpid()]
    while left:
        this = left.pop()
        try:
            if this != os.getpid():
                total += int(pathlib.Path(f"/proc/{this}/statm").read_text().split()[1]) * 4096
            for task in os.listdir(f"/proc/{this}/task"):
                left += map(int, pathlib.Path(f"/proc/{this}/task/{task}/children").read_text().split())
        except (OSError, IndexError):
            continue
    return total


def _string(pid: int, address: int) -> str:
    """A name in the command's memory."""
    out = b""
    with open(f"/proc/{pid}/mem", "rb", buffering=0) as fh:
        while len(out) < 4096:
            at = address + len(out)
            fh.seek(at)
            part = fh.read(4096 - at % 4096)
            out += part
            if not part or b"\0" in part:
                break
    name, end, _ = out.partition(b"\0")
    if not end:
        raise OSError(errno.ENAMETOOLONG, "")
    return os.fsdecode(name)


def main() -> None:
    request = json.loads(sys.stdin.buffer.readline())
    os.setsid()
    os.nice(5)  # after the live system
    answer = Box(request).run()
    sys.stdout.write(json.dumps(answer))


if __name__ == "__main__":
    main()
