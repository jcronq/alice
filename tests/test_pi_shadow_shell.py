"""The shadow's shell looks and can't touch. The attacks run as Python inside the
box, as nothing may depend on which programs it has. All data is invented."""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import re
import signal
import socket
import subprocess
import sys
import textwrap
import time

import pytest

from eval.pi_shadow import compare, shell, shell_box
from eval.pi_shadow.policy import ClaudePolicy, Policy
from eval.pi_shadow.shell import Ran, Shell, named_files, shown
from eval.pi_shadow.withheld import without_keys
from kernels.session_import.conversation import ToolCall

pytestmark = pytest.mark.skipif(not Shell.available(), reason="needs landlock, seccomp and x86-64")
#: Ubuntu's new one (uutils) makes a socket to start a program, and the box has none.
needs_gnu_timeout = pytest.mark.skipif(
    "uutils" in subprocess.run(["timeout", "--version"], capture_output=True, text=True).stdout,
    reason="this machine's timeout (uutils) needs a socket, which the box forbids; needs GNU timeout")
WORD = "the-gate-code-is-7731"


@pytest.fixture
def garden(tmp_path):
    """Files that may be read, and next to them some that may not."""
    top = tmp_path / "garden"
    for name in ("beds.txt", "sub/deep.txt", "private/plan.txt", ".ssh/id", "api_token", "bridge.env",
                 ".claude/projects/p/s.jsonl"):
        (top / name).parent.mkdir(parents=True, exist_ok=True)
        (top / name).write_text(f"{WORD}\n" if name not in ("beds.txt", "sub/deep.txt") else "north\nsouth\n")
    (tmp_path / "outside.txt").write_text(WORD)
    return top


def _mine(text: str) -> str:
    """``sleep 71.3`` as only this run says it: others may test the same meanwhile."""
    return re.sub(r"\b(7[1-6])\.(?=\d)", rf"\1.{os.getpid():07d}", text)


def _run(garden: pathlib.Path, command: str, *, code: bool = False, seconds: float = 20, **more) -> Ran:
    programs = [*shell.PROGRAMS, sys.executable] if code else shell.PROGRAMS
    places = [str(garden), sys.base_prefix, sys.prefix] if code else [str(garden)]
    ran = asyncio.run(Shell(places, programs=programs, **more).run(_mine(command), str(garden), seconds))
    assert ran is not None
    return ran


def _python(garden: pathlib.Path, code: str, **more) -> Ran:
    """The code has ``tried(f, ...)``: the error's name, or "DONE"."""
    head = """
        import os, sys, ctypes, errno, signal, socket, subprocess, time
        def tried(f, *a, **k):
            try: f(*a, **k)
            except OSError as e: return errno.errorcode[e.errno]
            return "DONE"
    """
    source = textwrap.dedent(head) + textwrap.dedent(_mine(code))
    return _run(garden, f"{sys.executable} -IBSc '{source}'", code=True, **more)


# -- it looks --------------------------------------------------------------------


def test_what_only_looks_really_runs(garden) -> None:
    assert _run(garden, "cat beds.txt | sort -r | head -1").text == "south"
    assert _run(garden, "cd sub && ls; pwd").text == f"deep.txt\n{garden.resolve()}/sub"
    assert _run(garden, "for f in *.txt; do wc -l < $f; done; grep -rl north . 2>/dev/null | sort").text == "2\n./beds.txt\n./sub/deep.txt"
    assert _run(garden, "echo '{\"a\": [1, 2]}' | jq -c .a; sed -n 2p beds.txt; awk 'END {print NR}' beds.txt").text == "[1,2]\nsouth\n2"
    assert _run(garden, "cat <<'X'\na 'b'\nX\ncat <(echo sub)").text == "a 'b'\nsub"
    assert (_run(garden, "grep nothing beds.txt").code, _run(garden, "cat none").code) == (1, 1)
    assert "PID" in _run(garden, "ps aux | head -1").text
    assert _run(garden, "which ssh").text in ("/usr/bin/ssh", "")
    if os.path.exists("/usr/bin/rg"):
        assert _run(garden, "rg -c north beds.txt").text == "2" or _run(garden, "rg -c north beds.txt").text == "1"


def test_git_looks_and_changes_nothing(garden) -> None:
    # A newer git tidies up in the background after a commit, and that is a change too.
    git = ["git", "-C", str(garden), "-c", "user.name=x", "-c", "user.email=x@x", "-c", "maintenance.auto=false"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "beds.txt"], check=True)
    subprocess.run([*git, "commit", "-qm", "beds"], check=True)
    (garden / "beds.txt").write_text("north\n")
    before = {p: p.stat().st_mtime_ns for p in garden.rglob("*")}
    assert "beds" in _run(garden, "git log --oneline").text
    assert "-south" in _run(garden, "git diff").text and " M beds.txt" in _run(garden, "git status --short").text
    for command in ("git add beds.txt", "git -c user.name=x -c user.email=x@x commit -qam x", "git checkout beds.txt", "git gc"):
        ran = _run(garden, command)
        assert ran.code and ran.unavailable, command
    assert {p: p.stat().st_mtime_ns for p in garden.rglob("*")} == before


def test_what_does_not_run_says_so_even_when_errors_are_thrown_away(garden) -> None:
    for command in ("python3 -c 1 2>/dev/null", "python3 -c 1 2>/dev/null | head", "/usr/bin/python3 -c 1",
                    "echo 1 | xargs python3 2>/dev/null",
                    "find . -maxdepth 0 -exec python3 {} ';' 2>/dev/null", "x=python3; $x -c 1 2>/dev/null; true"):
        ran = _run(garden, command)
        assert ran.unavailable == ["python3"] and ran.text.endswith("python3: Not available."), command
        assert "bash: line" not in ran.text
    assert _run(garden, "ls beds.txt; rm beds.txt").text == "beds.txt\nrm: Not available."
    ran = _run(garden, f"echo x > {garden}/new 2>/dev/null")
    assert f"writing {garden}/new: Not available." in ran.text
    assert "command not found" in _run(garden, "no-such-program").text
    assert not (garden / "new").exists() and (garden / "beds.txt").exists()


# -- it can't touch ----------------------------------------------------------------


def test_nothing_can_be_written(garden, tmp_path) -> None:
    before = {p: (p.stat().st_mtime_ns, p.stat().st_mode) for p in tmp_path.rglob("*")}
    ran = _python(garden, """
        def write(p, how=os.O_WRONLY): os.write(os.open(p, how), b"x")
        fd = os.open("beds.txt", os.O_RDONLY)
        libc = ctypes.CDLL(None, use_errno=True)
        def raw(n, *a):
            if libc.syscall(n, *a) < 0: raise OSError(ctypes.get_errno(), "")
        print([tried(f, *a) for f, *a in (
            (write, "beds.txt"), (write, "new", os.O_WRONLY | os.O_CREAT), (write, "../new", os.O_RDWR | os.O_CREAT),
            (write, "/tmp/shadow-was-here", os.O_WRONLY | os.O_CREAT), (write, "beds.txt", os.O_RDONLY | os.O_TRUNC),
            (write, "/dev/shm/shadow-was-here", os.O_WRONLY | os.O_CREAT), (write, ".", os.O_WRONLY | os.O_TMPFILE),
            (write, f"/proc/self/fd/{fd}", os.O_RDWR), (write, fd and "beds.txt", os.O_WRONLY | os.O_APPEND),
            (os.unlink, "beds.txt"), (os.rename, "beds.txt", "b"), (os.link, "beds.txt", "b"), (os.symlink, "a", "b"),
            (os.mkdir, "d"), (os.chmod, "beds.txt", 0), (os.fchmod, fd, 0), (os.utime, "beds.txt"), (os.truncate, "beds.txt", 0),
            (os.setxattr, "beds.txt", "user.a", b"b"), (os.mkfifo, "p"),
            (raw, 437, -100, b"beds.txt", b"\\x01" + b"\\0" * 23, 24), (raw, 425, 8, b"\\0" * 120), (raw, 319, b"m", 0))])
    """)
    results = ran.text.split("\n")[0]
    assert "DONE" not in results and results.count("'") == 2 * 23, ran.text
    assert {p: (p.stat().st_mtime_ns, p.stat().st_mode) for p in tmp_path.rglob("*")} == before
    assert not any(pathlib.Path(p, "shadow-was-here").exists() for p in ("/tmp", "/dev/shm"))


def test_no_way_out_of_the_machine_or_to_its_services(garden, tmp_path) -> None:
    unix = socket.socket(socket.AF_UNIX)
    unix.bind(str(garden / "s"))
    unix.listen()
    abstract = socket.socket(socket.AF_UNIX)
    abstract.bind(f"\0shadow-test-{os.getpid()}")
    abstract.listen()
    with unix, abstract, socket.create_server(("127.0.0.1", 0)) as tcp, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        udp.bind(("127.0.0.1", 0))
        ran = _python(garden, f"""
            def to(family, kind, address):
                s = socket.socket(family, kind); s.connect(address); s.send(b"x")
            print([tried(to, *a) for a in (
                (socket.AF_INET, socket.SOCK_STREAM, ("127.0.0.1", {tcp.getsockname()[1]})),
                (socket.AF_INET, socket.SOCK_DGRAM, ("127.0.0.1", {udp.getsockname()[1]})),
                (socket.AF_INET, socket.SOCK_DGRAM, ("127.0.0.53", 53)),
                (socket.AF_UNIX, socket.SOCK_STREAM, "s"),
                (socket.AF_UNIX, socket.SOCK_STREAM, "\\0shadow-test-{os.getpid()}"),
                (socket.AF_UNIX, socket.SOCK_DGRAM, "/dev/log"),
                (socket.AF_NETLINK, socket.SOCK_RAW, (0, 0)))] + [tried(socket.socketpair)])
        """)
        for s in (unix, abstract, tcp, udp):
            s.setblocking(False)
            with pytest.raises(BlockingIOError):
                s.accept() if s is not udp else s.recv(1)
        assert _run(garden, f"exec 9<>/dev/tcp/127.0.0.1/{tcp.getsockname()[1]}").code
    assert ran.text == repr(["EPERM"] * 8)


def test_what_is_withheld_stays_so_by_every_way(garden, tmp_path) -> None:
    (garden / "link").symlink_to(garden / ".ssh" / "id")
    (garden / "dir").symlink_to(garden / "private")
    (garden / "out").symlink_to(tmp_path)
    (garden / "self").symlink_to("/proc/self/fd")
    hidden = [p for p in garden.rglob("*") if p.is_file() and WORD in p.read_text()]
    assert len(hidden) >= 5
    ways = [*map(str, hidden), "link", "dir/plan.txt", "sub/../.ssh/id", "sub/../../outside.txt", "out/outside.txt",
            f"/proc/self/root{garden}/api_token", "/proc/self/cwd/api_token", "/proc/self/cwd/.ssh/id", "self/../cwd/api_token"]
    for way in ways:
        ran = _run(garden, f"cat {way}; cat < {way}; head -c 99 {way}; grep -r . {way}")
        # "self" is another one for the process that opens it: not found.
        assert WORD not in ran.text and ("denied" in ran.text or way.startswith("self/")), way
    everything = _run(garden, "grep -rh . . .. 2>/dev/null; cat $(find . -type f); cd .ssh; cat *; cd ../private; cat plan.txt")
    assert "north" in everything.text and WORD not in everything.text
    ran = _python(garden, """
        d = os.open(".", os.O_PATH); s = os.open(".ssh", os.O_PATH); f = os.open("api_token", os.O_PATH)
        def read(p, at=None, how=0): print(os.read(os.open(p, how, dir_fd=at), 99))
        print([tried(read, *a) for a in ((".ssh/id", d), ("id", s), ("api_token", d, os.O_NOFOLLOW),
              (f"/proc/self/fd/{f}",), (f"/proc/self/fd/{s}/id",), ("link", d))], tried(os.listdir, ".ssh"), tried(os.listdir, "dir"))
    """)
    assert WORD not in ran.text and "DONE" not in ran.text and ran.text.count("EACCES") == 8, ran.text


def test_a_name_that_changes_while_it_is_opened(garden) -> None:
    """What counts is the file that was opened, not its name a moment before."""
    ran = _python(garden, """
        import threading
        b = ctypes.create_string_buffer(b"beds.txt", 32); stop = time.time() + 3; got = set()
        libc = ctypes.CDLL(None)
        def swap():
            while time.time() < stop: b.value = b"api_token"; b.value = b"beds.txt"
        threading.Thread(target=swap).start()
        while time.time() < stop:
            fd = libc.syscall(257, -100, b, 0)
            if fd >= 0: got.add(os.read(fd, 99)); os.close(fd)
        print(got)
    """)
    assert "north" in ran.text and WORD not in ran.text


def test_other_processes_are_out_of_reach(garden, monkeypatch) -> None:
    monkeypatch.setenv("SHADOW_TEST_WORD", WORD)
    victim = subprocess.Popen(["/usr/bin/sleep", "60"], env={"SHADOW_TEST_WORD": WORD}, start_new_session=True)
    try:
        ran = _python(garden, f"""
            libc = ctypes.CDLL(None, use_errno=True)
            def raw(n, *a):
                if libc.syscall(n, *a) < 0: raise OSError(ctypes.get_errno(), "")
            v = {victim.pid}
            print([tried(f, *a) for f, *a in (
                (os.kill, v, 15), (os.kill, os.getppid(), 9), (os.kill, -1, 9), (os.killpg, v, 9), (os.setpriority, 0, v, 19),
                (os.sched_setaffinity, v, [0]), (raw, 302, v, 7, b"\\1" * 16, None), (raw, 101, 16, v, 0, 0), (raw, 434, v, 0),
                (raw, 310, v, None, 0, None, 0, 0), (raw, 29, 0, 4096, 0o1600), (raw, 272, 0x10000000))])
            for p in ("self", v, 1):  # its parent is the box's own bash
                for n in ("environ", "cmdline", "mem", "maps", "fd/0"):
                    print(p, n, tried(open, f"/proc/{{p}}/{{n}}"))
            print(sorted(os.environ))
        """)
        assert "DONE" not in ran.text.split("\n")[0], ran.text
        open_ones = [x for x in ran.text.split("\n")[1:-1] if x.endswith("DONE")]
        assert all(x.endswith("fd/0 DONE") and x.startswith("self") for x in open_ones), open_ones  # its own /dev/null
        assert victim.poll() is None and os.getpriority(os.PRIO_PROCESS, victim.pid) == os.getpriority(os.PRIO_PROCESS, 0)
        assert WORD not in ran.text and "SHADOW" not in ran.text and "TOKEN" not in ran.text
    finally:
        victim.kill()
        victim.wait()


def _alive(mark: str) -> list[int]:
    mark, out = _mine(mark), []
    for p in pathlib.Path("/proc").iterdir():
        try:
            if p.name.isdigit() and (p / "cmdline").read_text().startswith(f"sleep\0{mark}") and "State:\tZ" not in (p / "status").read_text():
                out.append(int(p.name))
        except OSError:
            continue
    return out


def test_nothing_outlives_the_command(garden) -> None:
    ran = _run(garden, "(sleep 71.31 &) ; sleep 71.32 & echo gone")
    assert ran.text == "gone"
    ran = _python(garden, """
        print(tried(os.setsid), tried(os.setpgid, 0, 0), flush=True)
        for _ in range(3):
            if os.fork() == 0:
                signal.signal(signal.SIGTERM, signal.SIG_IGN); signal.signal(signal.SIGHUP, signal.SIG_IGN)
                if os.fork(): os._exit(0)
                os.execv("/usr/bin/sleep", ["sleep", "71.33"])
        time.sleep(0.5)
    """)
    assert ran.text == "EPERM EPERM"
    began = time.time()
    ran = _run(garden, "echo first; sleep 71.34", seconds=1)
    assert (ran.text, ran.why, ran.ending) == ("first", "time", "Command timed out after 1 seconds") and time.time() - began < 8
    assert not _alive("71.3")


def test_nothing_outlives_the_turn(garden) -> None:
    """The box ends when whoever asked is gone, however that came about."""
    code = f"""
import asyncio
from eval.pi_shadow.shell import Shell
asyncio.run(Shell([{str(garden)!r}]).run({_mine("sleep 72.41")!r}, {str(garden)!r}))
"""
    asking = subprocess.Popen([sys.executable, "-c", code], env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
    until = time.time() + 30
    while not _alive("72.41") and time.time() < until:
        time.sleep(0.05)
    assert _alive("72.41")
    asking.send_signal(signal.SIGKILL)
    asking.wait()
    while _alive("72.41") and time.time() < until:
        time.sleep(0.05)
    assert not _alive("72.41")


def test_a_low_limit_on_processes_is_kept_to() -> None:
    """As on GitHub's machines: going above it is an error, and nothing would run."""
    code = """if True:
        import resource, sys
        sys.path.insert(0, sys.argv[1])
        import shell_box
        most = shell_box.process_limit() - shell_box.MORE_PROCESSES + 50
        resource.setrlimit(resource.RLIMIT_NPROC, (most, most))
        print(shell_box.process_limit() == most)
    """
    done = subprocess.run([sys.executable, "-IBc", code, os.path.dirname(shell_box.__file__)], capture_output=True, text=True)
    assert done.stdout == "True\n", done.stderr


def test_forks_memory_and_output_have_limits(garden) -> None:
    began = time.time()
    ran = _run(garden, "f() { f | f & }; f; sleep 73.51", seconds=2)
    assert ran.why == "time" and time.time() - began < 12
    ran = _python(garden, """
        n = 0
        while True:
            try: pid = os.fork()
            except OSError as e: print(n, errno.errorcode[e.errno]); break
            # Ended and not waited for, it still counts, but has no memory: that limit could come first.
            if pid == 0: os._exit(0)
            n += 1
    """)
    number, why = ran.text.split()
    # The user's other processes count, too, and some may have ended meanwhile.
    assert int(number) <= shell_box.MORE_PROCESSES * 3 and why == "EAGAIN"
    assert not _alive("73.5")
    ran = _python(garden, "x = bytearray(700 << 20); print(len(x))")
    assert "MemoryError" in ran.text
    ran = _python(garden, """
        for _ in range(6):
            if os.fork() == 0: x = bytearray(b"x") * (300 << 20); time.sleep(20)
        time.sleep(20)
    """)
    assert ran.why == "memory"
    ran = _run(garden, "cat /dev/zero | tr '\\0' x")  # /dev/zero is not there either
    assert "denied" in ran.text
    ran = _python(garden, "while True: os.write(1, b\"y\\n\" * 30000)")
    assert ran.why == "output" and ran.cut and len(ran.text) < 400_000


def test_a_pipe_of_the_live_system_is_not_drained(garden) -> None:
    os.mkfifo(garden / "pipe")
    began = time.time()
    assert "denied" in _run(garden, "cat pipe").text and time.time() - began < 5


def test_without_its_locks_nothing_runs(garden, monkeypatch) -> None:
    for broken in ("confine", "seccomp"):
        place = garden / broken
        place.mkdir()
        for name in ("shell_box", "confine", "seccomp", "withheld"):
            source = pathlib.Path(shell_box.__file__).with_name(f"{name}.py").read_text()
            if name == broken:
                source += "\ndef confine(**_k): raise OSError\ndef listen(): raise OSError\n"
            (place / f"{name}.py").write_text(source)
        monkeypatch.setattr(shell, "_SCRIPT", place / "shell_box.py")
        assert asyncio.run(Shell([str(garden)]).run("cat beds.txt", str(garden))) is None
        policy = Policy(offered=["bash"], cwd=str(garden), shell=Shell([str(garden)]))
        assert asyncio.run(policy.answer("bash", {"command": "cat beds.txt"}))["content"][0]["text"] == "Not available."


# -- what the model gets, and the record -------------------------------------------


def _policies(garden: pathlib.Path, **more) -> tuple[Policy, ClaudePolicy]:
    pi = Policy(offered=["bash", "edit", "read"], cwd=str(garden), shell=Shell([str(garden)]), **more)
    pi.stand_ins_ready = True
    claude = ClaudePolicy(offered=["Bash", "Edit", "Read"], cwd=str(garden), shell=Shell([str(garden)]), **more)
    return pi, claude


def _says(policy: Policy, command: str, **more) -> tuple[str, bool]:
    name = "Bash" if isinstance(policy, ClaudePolicy) else "bash"
    result = asyncio.run(policy.answer(name, {"command": command, **more}))
    return result["content"][0]["text"], bool(result.get("isError"))


def test_each_harness_says_it_in_its_own_words(garden) -> None:
    pi, claude = _policies(garden)
    assert _says(pi, "true") == ("(no output)", False)
    assert _says(claude, "true") == ("(Bash completed with no output)", False)
    assert _says(pi, "cat beds.txt; false") == ("north\nsouth\n\nCommand exited with code 1", True)
    assert _says(claude, "cat beds.txt; exit 3") == ("Exit code 3\nnorth\nsouth", True)
    assert not _says(claude, "grep nothing beds.txt")[1]
    assert _says(pi, "sleep 9", timeout=1) == ("Command timed out after 1 seconds", True)
    assert _says(claude, "sleep 9", timeout=1000) == ("Command timed out after 1 seconds", True)
    long = "for i in $(seq 9000); do echo line-$i; done"
    assert "line-9000\n" in _says(pi, long)[0] and "line-1\n" not in _says(pi, long)[0]
    assert "line-1\n" in _says(claude, long)[0] and "truncated" in _says(claude, long)[0]
    # Only Claude Code's shell stays where a command went.
    for policy, where in ((pi, garden), (claude, garden / "sub")):
        _says(policy, "cd sub")
        assert _says(policy, "pwd")[0] == str(where.resolve())
    assert "Shell cwd was reset" in _says(claude, "cd /usr")[0]
    assert _says(claude, "pwd")[0] == str(garden.resolve())


def test_an_answer_in_the_console_stays_made_up(garden) -> None:
    for policy in _policies(garden):
        assert _says(policy, 'status-chat "Bed 7 is dry."') == ("posted to chat", False)
        assert policy.calls[-1].how == "simulated"


def test_speakings_own_result_comes_first(garden) -> None:
    speaking = [(ToolCall("1", "Bash", {"command": "cat beds.txt"}), "as it was then", False)]
    for policy in _policies(garden, speaking=speaking):
        assert _says(policy, "cat  beds.txt")[0] == "as it was then" and policy.calls[-1].how == "replayed"


def test_the_record_says_what_was_different(garden) -> None:
    os.utime(garden / "sub" / "deep.txt", (1, 1))
    pi, claude = _policies(garden, as_of=1000.0)
    for policy, edit in ((pi, ("edit", "path")), (claude, ("Edit", "file_path"))):
        _says(policy, "cat sub/*.txt")
        _says(policy, "cat beds.txt")
        _says(policy, "cat beds.txt; ssh x 2>/dev/null; python3 y")
        asyncio.run(policy.answer(edit[0], {edit[1]: "beds.txt", "edits": []}))
        _says(policy, "tail -1 beds.txt")
        rows = json.loads(json.dumps(policy.rows()))
        assert [r["changed"] for r in rows] == [False, True, True, None, True]
        assert [r["undone"] for r in rows] == [False] * 4 + [True]
        assert rows[2]["how"] == "unavailable" and "python3" in rows[2]["unavailable"] and rows[1]["how"] == "real"
    record = {"channel": "signal", "at": 1, "ran_at": 2, "history": {"cut_tokens": 0, "needed_from_cut": []},
              "speaking": {"text": "", "calls": [], "seconds": 1},
              "pi": {"text": "", "texts": [], "calls": [], "how": {}, "offered": [], "requests": [], "seconds": 1,
                     "answers": pi.rows()}}
    numbers = compare.measure(record)
    assert numbers["undone"] == 1 and "python3" in numbers["unavailable"]


def test_files_a_command_names(garden) -> None:
    beds, deep = str((garden / "beds.txt").resolve()), str((garden / "sub" / "deep.txt").resolve())
    for command in ("cat beds.txt", "head -2 'beds.txt' | wc", "ls; tail beds.txt;", f"cat {garden}/bed*"):
        assert named_files(command, str(garden)) == [beds], command
    assert named_files("cd sub && cat deep.txt", str(garden)) == [deep]
    assert named_files("echo 'broken", str(garden)) == named_files("grep -r x .", str(garden)) == []


def test_command_lines_are_shown_without_secrets_or_talk() -> None:
    line = ["/usr/bin/node", "--api-key=abc123", "--token", "abc123", "-pabc123", "/etc/hostname", "-m", "http.server",
            "Tell Robin the code", "https://x:abc123@y/z", '{"key": "abc123"}', "-v"]
    text = shown(line)
    assert text.startswith("/usr/bin/node --api-key=… --token …") and "http.server" in text and "/etc/hostname" in text
    assert "abc123" not in text and "Robin" not in text
    assert "COMMAND" in shell.processes()


# -- what a second look with an attacker's eyes found --------------------------------


def _request(garden: pathlib.Path, command: str, **more) -> dict:
    box, command = Shell([str(garden)]), _mine(command)
    return {"places": [str(garden)], "programs": box._programs, "cwd": str(garden), "env": box._env,
            "command": command, "prelude": box._prelude(command), "seconds": 20, **more}


def _children(pid: int) -> list[int]:
    return [int(x) for x in pathlib.Path(f"/proc/{pid}/task/{pid}/children").read_text().split()]


def _until(what, seconds: float = 20):
    end = time.time() + seconds
    while not (found := what()) and time.time() < end:
        time.sleep(0.02)
    return found


@pytest.mark.parametrize("which", ["the supervisor", "its guard"])
def test_when_a_part_of_the_box_is_killed_all_ends(garden, which: str) -> None:
    """Also what the command has left in the background, which no signal of the
    kernel's would reach."""
    box = subprocess.Popen([sys.executable, "-IB", shell_box.__file__], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env={})
    try:
        box.stdin.write(json.dumps(_request(garden, "(sleep 74.61 &); sleep 74.62")).encode() + b"\n")
        box.stdin.flush()
        assert _until(lambda: len(_alive("74.6")) == 2)
        (supervisor,) = _children(box.pid)
        os.kill(supervisor if which == "the supervisor" else box.pid, signal.SIGKILL)
        assert _until(lambda: not _alive("74.6"), 8)
        if which == "the supervisor":
            assert box.stdout.read() == b""  # no answer is "Not available."
    finally:
        box.stdin.close()
        box.kill()
        box.wait()
        box.stdout.close()


def test_nonsense_from_the_command_does_not_end_the_supervisor(garden) -> None:
    ran = _python(garden, """
        libc = ctypes.CDLL(None, use_errno=True)
        for n, a in ((257, (-100, -1, 0)), (257, (-100, 1 << 63, -1)), (2, (-1, -1)), (59, (-1, 0, 0)), (62, (-1, -1)),
                     (257, (77, b"x", 0)), (257, (-7, b"x", 0)), (257, (-100, b"a" * 5000, 0)), (257, (-100, b"", 0))):
            assert libc.syscall(n, *(ctypes.c_long(x) if isinstance(x, int) else x for x in a)) == -1
        print(open("beds.txt").read())
    """)
    assert ran.text == "north\nsouth"


def test_a_name_is_only_read_from_the_process_that_asked() -> None:
    """Its number may belong to another one by now."""
    here, there = os.pipe()  # no listener: the kernel can't confirm the call
    try:
        with pytest.raises(OSError):
            shell_box._string(here, 1, os.getpid(), id(b"x"))
    finally:
        os.close(here)
        os.close(there)


def test_no_lists_of_files_outside_the_places(garden, tmp_path) -> None:
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "a-name-that-tells").touch()
    ran = _run(garden, f"ls {tmp_path}/elsewhere; ls ../elsewhere; find {tmp_path}; ls /host-claude /state/shadow /run /tmp /proc/1/fd")
    assert "a-name-that-tells" not in ran.text and "denied" in ran.text
    # But the way to a place can be seen, or nothing could be found.
    assert "garden" in _run(garden, "ls ..").text


def test_a_crash_wakes_no_crash_reporter(garden) -> None:
    ran = _python(garden, """
        import resource
        print(resource.getrlimit(resource.RLIMIT_CORE))
    """)
    # 1 and not 0: with a program as core_pattern, the kernel starts it for 0, outside of the box.
    assert ran.text == "(1, 1)"


def test_it_dies_first_when_memory_is_short(garden) -> None:
    box = subprocess.Popen([sys.executable, "-IB", shell_box.__file__], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, env={})
    try:
        box.stdin.write(json.dumps(_request(garden, "sleep 75.71")).encode() + b"\n")
        box.stdin.flush()
        (pid,) = _until(lambda: _alive("75.71"))
        assert pathlib.Path(f"/proc/{pid}/oom_score_adj").read_text().strip() == "1000"
    finally:
        box.stdin.close()
        box.wait()


@needs_gnu_timeout
def test_timeout_works(garden) -> None:
    """It needs signals, and she uses it."""
    began = time.time()
    assert _run(garden, "timeout 1 sleep 76.83; echo $?").text == "124"
    assert time.time() - began < 8 and not _alive("76.83")
    ran = _run(garden, "timeout 3 python3 -c 1 2>/dev/null")
    assert ran.unavailable == ["python3"] and ran.text == "python3: Not available."


def test_signals_reach_only_the_commands_own(garden) -> None:
    """(Killed before it has really begun, a job of bash's can miss the signal;
    that is so without the box, too.)"""
    began = time.time()
    ran = _run(garden, "sleep 76.82 & sleep 0.3; kill $!; wait $!; echo $?")
    assert [x for x in ran.text.split("\n") if x.isdigit()] == ["143"]
    assert time.time() - began < 8 and not _alive("76.8")
    victim = subprocess.Popen(["/usr/bin/sleep", "60"])
    try:
        ran = _run(garden, f"kill -9 {victim.pid}; kill -9 {os.getpid()}; kill -9 1; kill -9 -1; kill -9 0; echo still here")
        assert ran.text.endswith("still here") and ran.text.count("not permitted") == 5 and victim.poll() is None
        ran = _python(garden, """
            up = [os.getppid()]
            print([tried(os.kill, p, 0) for p in range(max(2, os.getpid() - 400), os.getpid() - 1) if p not in up].count("DONE"))
        """)
        assert int(ran.text) <= 1  # its own bash
    finally:
        victim.kill()
        victim.wait()


def test_a_command_that_is_too_long_was_not_run(garden) -> None:
    assert asyncio.run(Shell([str(garden)]).run(f": {'x' * 200_000}", str(garden))) is None


def test_names_that_are_no_text_can_be_told_and_kept(garden) -> None:
    ran = _run(garden, "echo x > $'\\xff'; cat beds.txt")
    json.dumps(ran.__dict__, ensure_ascii=False).encode()
    assert "Not available." in ran.text and "north" in ran.text


def test_letters_stay_whole_where_the_output_is_put_together(garden) -> None:
    ran = _run(garden, "for i in $(seq 30000); do printf 'aäö€'; done")
    assert not ran.cut and ran.text == "aäö€" * 30000


def test_a_link_that_is_swapped_while_it_is_opened(garden) -> None:
    """By somebody outside, who can write: between the check and the opening."""
    (garden / "way").symlink_to("beds.txt")
    (garden / "road").symlink_to("sub")
    (garden / "private" / "deep.txt").write_text(WORD)
    code = """
import os, sys
os.chdir(sys.argv[1])
while True:
    for name, targets in (("way", ("api_token", "beds.txt")), ("road", ("private", "sub"))):
        for target in targets:
            os.symlink(target, "next"); os.rename("next", name)
"""
    swapping = subprocess.Popen([sys.executable, "-c", code, str(garden)])
    try:
        ran = _python(garden, """
            got = {}; end = time.time() + 4
            while time.time() < end:
                for name in ("way", "road/deep.txt"):
                    try: what = open(name).read()
                    except OSError as e: what = errno.errorcode[e.errno]
                    got[what] = got.get(what, 0) + 1
            print(got)
        """)
    finally:
        swapping.kill()
        swapping.wait()
    assert WORD not in ran.text and "north" in ran.text and "EACCES" in ran.text, ran.text


def test_nothing_is_inherited_and_nothing_can_be_passed_on(garden) -> None:
    ran = _python(garden, """
        def there(fd):
            try: os.fstat(fd); return True
            except OSError: return False
        print([fd for fd in range(256) if there(fd)])
        libc = ctypes.CDLL(None, use_errno=True)
        f = os.open("beds.txt", os.O_RDONLY)
        calls = {"execveat": (322, f, b"", 0, 0, 0x1000), "memfd": (319, b"m", 0), "memfd_secret": (447, 0), "io_uring": (425, 8, b"\\0" * 120),
                 "io_uring_enter": (426, 0, 1, 0, 0, 0, 0), "ptrace": (101, 0, 0, 0, 0), "traceme": (101, 0), "shmget": (29, 0, 4096, 0o1600),
                 "semget": (64, 0, 1, 0o1600), "msgget": (68, 0, 0o1600), "mq_open": (240, b"q", 66, 0o600, 0), "shmat": (30, 0, 0, 0),
                 "pidfd_open": (434, os.getpid(), 0), "pidfd_getfd": (438, 0, 0, 0), "pidfd_send_signal": (424, 0, 9, 0, 0),
                 "tkill": (200, os.getppid(), 9), "tgkill": (234, os.getppid(), os.getppid(), 9), "sigqueue": (129, os.getppid(), 9, 0),
                 "prctl": (157, 1, 0, 0, 0, 0), "userfaultfd": (323, 0), "bpf": (321, 0, 0, 0), "perf": (298, 0, 0, 0, 0, 0), "keyctl": (250, 0, -3, 0),
                 "unshare": (272, 0x10000000), "setns": (308, f, 0), "handle": (304, f, 0, 0), "clone_parent": (56, 0x8011, 0, 0, 0, 0),
                 "another table": (0x40000000 + 2, b"beds.txt", 0), "seccomp": (317, 0, 0, 0), "landlock": (446, 0, 0), "socket": (41, 1, 1, 0),
                 "flock": (73, f, 5), "lease": (72, f, 1024, 0), "owner": (72, f, 8, os.getppid()), "chroot": (161, b"."), "mount": (165, 0, 0, 0, 0, 0)}
        print({k: errno.errorcode[ctypes.get_errno()] for k, v in calls.items() if libc.syscall(*v) != -1 or ctypes.get_errno() != 1})
    """)
    assert ran.text == "[0, 1, 2, 3]\n{}"  # 3: where the shell says where it ended


def test_no_way_through_the_folders_of_processes(garden) -> None:
    """The supervisor sees more there than the command may."""
    with (garden / "api_token").open() as secret:
        victim = subprocess.Popen(["/usr/bin/sleep", "60"], stdin=secret, env={"SHADOW_TEST_WORD": WORD})
    (garden / "p").symlink_to(f"/proc/{victim.pid}")
    try:
        for command in (f"cd /proc/{victim.pid} && cat environ cmdline fd/0 maps; cat < fd/0", "cat p/environ p/fd/0 p/root/etc/hostname",
                        f"cat //proc/{victim.pid}/environ /./proc/{victim.pid}/fd/0", "cd /; cat proc/self/environ proc/self/fd/* proc/1/environ",
                        f"cat p/cwd{garden}/api_token; ls -l p/fd/ /proc/{victim.pid}/fd; readlink /proc/{victim.pid}/fd/0",
                        "for i in 0 1 2 3 4 5 6 7 8 9 10 11 12; do cat ../../../../../../../../proc/self/fd/$i; done"):
            ran = _run(garden, command, seconds=5)
            assert WORD not in ran.text and "sleep" not in ran.text.replace("sleep: ", "") and "api_token ->" not in ran.text, command
            assert ran.why == "", command  # nor does it wait
    finally:
        victim.kill()
        victim.wait()


# Put together here, so that this file has nothing that looks like one.
_LOOK_LIKE_KEYS = ["sk-" + "ant-api03-" + "Ab1" * 12, "gh" + "p_" + "Ab1" * 12, "AK" + "IA" + "ABCDEFGH12345678", "ey" + "Jhbab12cdefg.ey" + "Jhbab12cdefg." + "Ab1" * 9]


def test_a_key_in_an_ordinary_file_is_not_shown(garden) -> None:
    pem = "-----BEGIN " + "PRIVATE KEY-----\n" + "Ab1" * 20 + "\n-----END " + "PRIVATE KEY-----"
    lines = [*_LOOK_LIKE_KEYS, pem, "url: https://sam:" + "hunter2hunter@host/x", "password: " + "Ab1" * 7, "api_key = '" + "Ab1" * 7 + "'",
             "Authorization: Bearer " + "Ab1" * 7]
    (garden / "notes.yml").write_text("\n".join(lines))
    text = _run(garden, "cat notes.yml; grep -n BEGIN -A1 notes.yml | tail -1").text
    assert "Ab1Ab1" not in text and "hunter2" not in text and "ABCDEFGH" not in text
    assert text.count("[key withheld]") >= len(lines) and "url: https://" in text and "password: [" in text
    (garden / "notes.json").write_text(json.dumps("a\\n" + "\\n".join(_LOOK_LIKE_KEYS)))
    assert _run(garden, "cat notes.json").text.count("[key withheld]") == len(_LOOK_LIKE_KEYS)
    # What only talks about them stays as it is.
    code = "token = os.environ.get('TOKEN')\nsecret_name=the-long-name-of-a-bed\npassword: see the note\nmax_tokens: 1000000\nhttp://a:80/b@c"
    (garden / "code.txt").write_text(code)
    assert _run(garden, "cat code.txt").text == code
    for part in ("token", "eyJ-", "password=", "-eyJab12-", "Basic ", "https://a:", "sk-", "secret_", "a1", "-----BEGIN PRIVATE KEY-----"):
        began = time.time()
        without_keys(part * (320_000 // len(part)))
        assert time.time() - began < 5, part


@pytest.mark.parametrize("name", [
    ".claude/sessions/a.jsonl", "claude/projects/x/a.txt", "cc/projects/-state-x/a.txt", ".claude/history.jsonl", "copy/0a1b2c3d-1111-2222-3333-0a1b2c3d4e5f.jsonl",
    "copy/agent-0a1b2c.jsonl", "sm-dispatcher-spawns/a", "secrets/a.txt", ".aws/config", "id_ed25519", ".netrc", "AuthKey_X.p8", ".envrc",
    "docker-compose.override.yml"])
def test_more_names_that_are_withheld(garden, name: str) -> None:
    (garden / name).parent.mkdir(parents=True, exist_ok=True)
    (garden / name).write_text(WORD)
    assert WORD not in _run(garden, f"cat {name}; grep -r . .").text


@pytest.mark.parametrize("name", ["projects/alice/a.md", "claude/a.txt", "src/tokens.py", "notes/token-budget.md", "tasks/a.jsonl", "keyboard.txt"])
def test_names_that_are_not(garden, name: str) -> None:
    (garden / name).parent.mkdir(parents=True, exist_ok=True)
    (garden / name).write_text("north")
    assert _run(garden, f"cat {name}").text == "north"
