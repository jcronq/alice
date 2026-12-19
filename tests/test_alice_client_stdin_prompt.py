"""``alice-client -p -`` reads the one-shot prompt from stdin.

Privacy fix (Dec 18): chat UIs ran ``alice-client --json -p "<message>"``,
so the message text sat in ``ps`` / ``/proc/<pid>/cmdline`` for the whole
turn. ``-p -`` keeps it out of argv. These tests drive the real script as a
subprocess against a fake Unix socket server (no daemon, no live Alice) and
check that stdin mode sends byte-for-byte the same request as ``-p``.
"""

from __future__ import annotations

import json
import os
import pathlib
import socket
import subprocess
import sys
import threading
import time

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
CLIENT = REPO_ROOT / "bin" / "alice-client"

SECRET = "SECRET-91c2 first line\nsecond line — ünïcode\n\n  trailing ws  "


class FakeAliceSocket:
    """Accepts one connection, records the request line, then (once
    ``release`` is set) answers with a minimal turn."""

    def __init__(self, path: pathlib.Path) -> None:
        self.path = path
        self.requests: list[dict] = []
        self.got_request = threading.Event()
        self.release = threading.Event()
        self.release.set()
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(str(path))
        self._srv.listen(1)
        self._t = threading.Thread(target=self._serve, daemon=True)
        self._t.start()

    def _serve(self) -> None:
        conn, _ = self._srv.accept()
        with conn:
            buf = b""
            while b"\n" not in buf:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                buf += chunk
            self.requests.append(json.loads(buf.split(b"\n", 1)[0]))
            self.got_request.set()
            self.release.wait(10)
            for ev in (
                {"type": "ack"},
                {"type": "chunk", "text": "ok"},
                {"type": "done"},
            ):
                conn.sendall((json.dumps(ev) + "\n").encode())

    def close(self) -> None:
        self._srv.close()


@pytest.fixture
def sock_path(tmp_path):
    # AF_UNIX paths are length-limited; keep it short.
    d = pathlib.Path(os.environ.get("TMPDIR", "/tmp"))
    p = d / f"ac-{os.getpid()}-{time.monotonic_ns() % 10**8}.sock"
    yield p
    p.unlink(missing_ok=True)


def _run(
    sock_path: pathlib.Path, args: list[str], stdin: bytes | None
) -> tuple[dict, subprocess.CompletedProcess]:
    srv = FakeAliceSocket(sock_path)
    try:
        cp = subprocess.run(
            [sys.executable, str(CLIENT), "--socket", str(sock_path), "--json", *args],
            input=stdin,
            capture_output=True,
            timeout=20,
        )
    finally:
        srv.close()
    assert cp.returncode == 0, cp.stderr
    assert len(srv.requests) == 1
    return srv.requests[0], cp


def test_stdin_mode_sends_same_request_as_argv(sock_path):
    via_argv, cp1 = _run(sock_path, ["--conversation", "c1", "-p", SECRET], None)
    sock_path.unlink(missing_ok=True)
    via_stdin, cp2 = _run(
        sock_path, ["--conversation", "c1", "-p", "-"], SECRET.encode("utf-8")
    )
    assert (
        via_stdin
        == via_argv
        == {"type": "message", "text": SECRET, "conversation": "c1"}
    )
    assert cp1.stdout == cp2.stdout


def test_long_prompt_over_pipe_buffer(sock_path):
    big = ("x" * 1000 + "\n") * 200  # > 64 KiB pipe buffer
    req, _ = _run(sock_path, ["-p", "-"], big.encode())
    assert req["text"] == big


def test_prompt_not_in_cmdline_during_turn(sock_path):
    """While the turn is open, /proc/<pid>/cmdline (what ``ps -o args``
    reads) carries no message text."""
    srv = FakeAliceSocket(sock_path)
    srv.release.clear()
    proc = subprocess.Popen(
        [sys.executable, str(CLIENT), "--socket", str(sock_path), "--json", "-p", "-"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        proc.stdin.write(SECRET.encode())
        proc.stdin.close()
        assert srv.got_request.wait(10), "client never sent the request"
        cmdline = pathlib.Path(f"/proc/{proc.pid}/cmdline").read_bytes()
        assert b"SECRET-91c2" not in cmdline and b"second line" not in cmdline
        assert cmdline.split(b"\0")[-3:-1] == [b"-p", b"-"]
        ps = subprocess.run(
            ["ps", "-o", "args=", "-p", str(proc.pid)], capture_output=True, text=True
        )
        if ps.returncode == 0:
            assert "SECRET-91c2" not in ps.stdout
        srv.release.set()
        assert proc.wait(timeout=10) == 0, proc.stderr.read()
        assert srv.requests[0]["text"] == SECRET
    finally:
        if proc.poll() is None:
            proc.kill()
        srv.close()


def test_help_advertises_stdin_feature():
    cp = subprocess.run(
        [sys.executable, str(CLIENT), "--help"], capture_output=True, text=True
    )
    assert cp.returncode == 0
    assert "prompt-stdin" in cp.stdout


def test_alice_wrapper_never_forwards_prompt_in_argv(tmp_path):
    """bin/alice (host wrapper): bare and ``-p`` prompts reach ``docker
    exec`` on stdin, not argv. Uses a fake docker + alice-up on PATH."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    # Copy the wrapper next to stub helpers so ALICE_ROOT resolves to tmp.
    (bindir / "alice").write_text((REPO_ROOT / "bin" / "alice").read_text())
    (bindir / "_alice-env.sh").write_text(
        'ALICE_CONTAINER="${ALICE_CONTAINER:-alice}"\n'
    )
    (bindir / "alice-up").write_text("#!/bin/sh\nexit 0\n")
    log = tmp_path / "docker.log"
    (bindir / "docker").write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"open({str(log)!r}, 'a').write(json.dumps({{'argv': sys.argv[1:], 'stdin': sys.stdin.read()}}) + '\\n')\n"
    )
    for f in ("alice", "alice-up", "docker"):
        (bindir / f).chmod(0o755)
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"}
    for args in (
        ["SECRET-aa multi word"],
        ["--json", "-p", "SECRET-aa multi word"],
        ["--prompt=SECRET-aa multi word", "--json"],
    ):
        log.unlink(missing_ok=True)
        cp = subprocess.run(
            ["bash", str(bindir / "alice"), *args],
            env=env,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=10,
        )
        assert cp.returncode == 0, cp.stderr
        rec = json.loads(log.read_text())
        assert not any("SECRET-aa" in a for a in rec["argv"]), rec["argv"]
        assert rec["argv"][-2:] == ["-p", "-"]
        assert rec["stdin"] == "SECRET-aa multi word"
