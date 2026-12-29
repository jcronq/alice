"""Runs one shell command that can look but not touch. A program of its own:
a JSON request on stdin, a JSON answer on stdout. It ends, and everything the
command has started with it, when the command is over, at a limit, or when its
stdin is closed.

What holds the command, whatever it is made of:

* Landlock: no writing, no file it could open by itself outside the system's own
  directories, only the listed programs, no TCP, no signals, no look into others.
* seccomp (:mod:`.seccomp`): no sockets at all, and nothing else that changes
  something.
* Files are opened by this process, which stays outside, and handed over: it looks
  at the file it has opened, not at the name, so links and races lead nowhere.
  The same rules as for the shadow's other tools (:mod:`.withheld`, ``places``).
* A signal is sent by this process, and only to what the command itself has started.
* Limits on processes, memory, output and time. No variables but those given.

It is two processes. The supervisor does all this; a guard, which has nothing to do
with the command, waits for it. Whichever of the two dies or hangs, the other ends
everything. Both have to be killed at the same moment for something to stay, and
that could still open nothing: without a supervisor the kernel says no.

If any of it can't be set up, nothing runs. Standard library only.
"""

from __future__ import annotations

import contextlib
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

#: Room also for what the user's other programs start meanwhile: they are counted, too,
#: and a command that can't fork would tell the model something that isn't so.
MORE_PROCESSES = 200
DATA_BYTES, ADDRESS_BYTES, ALL_BYTES = 512 << 20, 2 << 30, 1 << 30
MAX_READ = 50 << 20
KEEP_HEAD, KEEP_TAIL = 64 << 10, 256 << 10
_MAX_NOTES, _MAX_NAME = 20, 300
#: How long the supervisor may take to begin, and to end after the time is up.
_GRACE = 10

_RECV, _SEND, _VALID, _ADDFD = 0xC0502100, 0xC0182101, 0x40082102, 0x40182103
_CONTINUE, _ADDFD_SEND = 1, 2
_DONE = -1  # by the supervisor
_WRITES = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_AT_FDCWD = -100
_NOT_BEGUN = b"\0not begun"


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
    # Nobody can go above the hard limit, and it may be low.
    top = sys.maxsize if hard == resource.RLIM_INFINITY else hard
    low, high = 0, min(top, 1 << 20)
    while high - low > 1:
        middle = (low + high) // 2
        low, high = (low, middle) if fits(middle) else (middle, high)
    resource.setrlimit(resource.RLIMIT_NPROC, (soft, hard))
    return min(high + MORE_PROCESSES, top)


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
        # If memory gets short, this goes first and nothing of the live system. In a
        # turn it can't be written any more, but is so already (:mod:`.turn`).
        with contextlib.suppress(OSError), open("/proc/self/oom_score_adj", "w") as fh:
            fh.write("1000")
        _prctl(1, signal.SIGKILL)  # when the supervisor dies
        os.chdir(self.request["cwd"])
        null = os.open("/dev/null", os.O_RDONLY)
        for fd, target in ((null, 0), (out, 1), (out, 2), (notes, 3), (tell.fileno(), seccomp.HANDOVER)):
            os.dup2(fd, target)
        for fd in map(int, os.listdir("/proc/self/fd")):
            if fd > seccomp.HANDOVER:
                with contextlib.suppress(OSError):  # the one that made this list
                    os.close(fd)
        os.nice(5)
        seconds = int(self.request["seconds"]) + 1
        for what, limit in (
            (resource.RLIMIT_NPROC, processes), (resource.RLIMIT_DATA, DATA_BYTES),
            (resource.RLIMIT_AS, ADDRESS_BYTES), (resource.RLIMIT_CPU, seconds), (resource.RLIMIT_FSIZE, 0),
            # Not 0: then the kernel would start the host's crash reporter all the same.
            (resource.RLIMIT_CORE, 1), (resource.RLIMIT_NOFILE, 256), (resource.RLIMIT_SIGPENDING, 512),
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
        try:
            os.execve(BASH, ["bash", "--norc", "--noprofile", "-c", self.request["prelude"], "bash", self.request["command"]],
                      self.request["env"])
        except OSError:  # it is too long
            os.write(3, _NOT_BEGUN)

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
                self._program(pid, _string(listener, call, pid, args[0]))
                answer = 0
            elif number == seccomp.KILL:
                self._signal(*struct.unpack("ii", struct.pack("II", *(a & 0xFFFFFFFF for a in args[:2]))))
                answer = _DONE
            else:
                where, name, flags = (args[0], args[1], args[2]) if number == seccomp.OPENAT else (_AT_FDCWD, args[0], args[1])
                where = struct.unpack("i", struct.pack("I", where & 0xFFFFFFFF))[0]
                given = self._file(pid, where, _string(listener, call, pid, name), flags)
                answer = 0
        except OSError as exc:
            answer = exc.errno or errno.EACCES
        except (ValueError, OverflowError):  # no address, no name
            answer = errno.EACCES
        try:
            if given is not None:
                close = os.O_CLOEXEC if flags & os.O_CLOEXEC else 0
                fcntl.ioctl(listener, _ADDFD, struct.pack("QIIII", call, _ADDFD_SEND, given, 0, close))
            else:
                # "Go on" is no permission: the command's own limits decide then.
                error, go_on = (0, 0) if answer == _DONE else (-answer, 0 if answer else _CONTINUE)
                fcntl.ioctl(listener, _SEND, struct.pack("QqiI", call, 0, error, go_on))
        except OSError:
            pass
        finally:
            if given is not None:
                os.close(given)

    def _program(self, pid: int, path: str) -> None:
        full = os.path.realpath(path if path.startswith("/") else f"/proc/{pid}/cwd/{path}")
        if full not in self.programs and full != BASH and os.path.isfile(full) and os.access(full, os.X_OK):
            if len(self.refused) < _MAX_NOTES:
                self.refused[_shown(os.path.basename(path))] = None
            raise OSError(errno.EACCES, "")

    def _signal(self, pid: int, number: int) -> None:
        """Holds on to the process first and then looks whose it is."""
        if pid <= 0:  # whole groups
            raise OSError(errno.EPERM, "")
        held = os.pidfd_open(pid)
        try:
            if os.getpgid(pid) != self.child:  # which nothing in there can change
                raise OSError(errno.EPERM, "")
            signal.pidfd_send_signal(held, number)
        finally:
            os.close(held)

    def _file(self, pid: int, where: int, name: str, flags: int) -> Optional[int]:
        """The file, opened, or None when the command may try by itself."""
        if name.startswith((*(f"{p}/" for p in _SYSTEM), "/proc/", "/dev/")) or name in _SYSTEM_FILES:
            return None
        if flags & _WRITES:
            if len(self.unwritten) < _MAX_NOTES:
                self.unwritten[_shown(name)] = None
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
            # A directory on the way to a place may be listed, too.
            directory = stat.S_ISDIR(kind.st_mode) and any(within(p, [full]) for p in self.places)
            if (
                not full.startswith("/") or withheld(full) or not kind.st_nlink
                or not (directory or stat.S_IFMT(kind.st_mode) in (stat.S_IFREG, stat.S_IFDIR) and within(full, self.places))
            ):
                raise OSError(errno.EACCES, "")
            return os.open(f"/proc/self/fd/{found}", os.O_RDONLY | os.O_CLOEXEC)
        finally:
            os.close(found)

    # -- outside ----------------------------------------------------------

    def run(self, guard: int) -> dict[str, Any]:
        """``guard``: a pipe that ends when the guard does."""
        _prctl(36, 1)  # what the command leaves behind becomes ours
        processes = process_limit()
        out, out_in = os.pipe()
        notes, notes_in = os.pipe()
        hear, tell = socket.socketpair()
        self.child = child = os.fork()
        if child == 0:
            try:
                self._become(processes, out_in, notes_in, tell)
            except BaseException:  # noqa: BLE001 — there is nobody to tell
                pass
            os._exit(125)
        with contextlib.suppress(OSError):  # it does it, too: whoever is first
            os.setpgid(child, child)
        tell.close()
        hear.settimeout(_GRACE)
        os.close(out_in)
        os.close(notes_in)
        why, code = "", None
        try:
            _, listeners, _, _ = socket.recv_fds(hear, 1, 1)
            if len(listeners) != 1:
                raise RuntimeError("the shell could not be locked in")
            ended, listener = os.pidfd_open(child), listeners[0]
            why = self._watch(child, ended, listener, out, notes, guard)
        finally:
            code = self._end(child)
        self._read(out, notes)
        if self.notes == _NOT_BEGUN:
            raise RuntimeError("the shell could not be started")
        head, tail = self.out.head, self.out.tail
        cut = self.out.size > len(head) + len(tail)
        if not cut:
            head, tail = head + tail, b""
        return {
            "code": code, "why": why, "head": head.decode("utf-8", "replace"),
            "tail": tail.decode("utf-8", "replace"), "cut": cut,
            "refused": list(self.refused), "unwritten": list(self.unwritten),
            "notes": self.notes.decode("utf-8", "replace"),
        }

    def _watch(self, child: int, ended: int, listener: int, out: int, notes: int, guard: int) -> str:
        """Until the command is over; why it was ended, if it was."""
        for fd in (out, notes):
            os.set_blocking(fd, False)
        poll = select.poll()
        for fd in (0, guard, ended, listener, out, notes):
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
                if fd in (0, guard):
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


def _shown(name: str) -> str:
    """A name for the answer, whatever its bytes are."""
    return name[:_MAX_NAME].encode("utf-8", "replace").decode()


def _string(listener: int, call: int, pid: int, address: int) -> str:
    """A name in the command's memory."""
    out = b""
    with open(f"/proc/{pid}/mem", "rb", buffering=0) as fh:
        # Still waiting for its answer, so the number is still its own.
        fcntl.ioctl(listener, _VALID, struct.pack("Q", call))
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


def _end_all() -> None:
    """In the guard: kills its children until there are none. Those of a child that
    is gone become its own."""
    until = time.monotonic() + _GRACE
    own = os.getpgid(0)
    while time.monotonic() < until:
        with contextlib.suppress(ChildProcessError, OSError):
            for child in map(int, pathlib.Path(f"/proc/self/task/{os.getpid()}/children").read_text().split()):
                with contextlib.suppress(ProcessLookupError):
                    group = os.getpgid(child)
                    os.kill(child, signal.SIGKILL) if group == own else os.killpg(group, signal.SIGKILL)
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            return
        time.sleep(0.005)


def main() -> None:
    request = json.loads(sys.stdin.buffer.readline())
    os.setsid()
    os.nice(5)  # after the live system
    _prctl(36, 1)  # what the supervisor leaves behind becomes the guard's
    guard, held = os.pipe()
    supervisor = os.fork()
    if supervisor == 0:
        code = 1
        try:
            os.close(held)
            sys.stdout.write(json.dumps(Box(request).run(guard)))
            sys.stdout.flush()
            code = 0
        finally:
            os._exit(code)
    os.close(guard)
    try:
        select.select([os.pidfd_open(supervisor)], [], [], request["seconds"] + 2 * _GRACE)
    finally:
        _end_all()


if __name__ == "__main__":
    main()
