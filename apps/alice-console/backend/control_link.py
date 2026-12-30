"""Alice's services without a container runtime: the client of ``alice-control``.

On the author's hosts the console runs ``docker exec`` / ``podman exec``. In an install made by
``install.sh`` it is a container itself and gets no Docker socket: whoever holds that is root on the
computer. There ``ALICE_CONSOLE_CONTAINER_RUNTIME=control``, and what the console wants done goes as
one JSON line over a Unix socket to a small service in Alice's container
(``sandbox/control/alice-control.py``), which knows a fixed list of requests and no commands.

``exec_like`` takes the few command lines ``main._docker_exec`` is called with and answers as the
command would, so its callers don't change. Anything else is refused here already.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
from typing import Any

SOCKET = os.environ.get("ALICE_CONSOLE_CONTROL_SOCKET", "/state/control/control.sock")
MAX_REPLY = 32 * 1024 * 1024
ACTIONS = {"-u": "start", "-Dd": "stop", "-t": "restart"}
_RUN = "/run/service/"


def ask(request: dict[str, Any], timeout: float = 10) -> dict[str, Any]:
    """One request, one answer. Raises OSError (nobody there) or ValueError."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(SOCKET)
        s.sendall(json.dumps(request).encode() + b"\n")
        data = bytearray()
        while chunk := s.recv(65536):
            data += chunk
            if len(data) > MAX_REPLY:
                raise ValueError("answer too long")
    out = json.loads(data)
    if not isinstance(out, dict):
        raise ValueError("not an answer")
    return out


def exec_like(*args: str, timeout: float = 10) -> subprocess.CompletedProcess[str]:
    def done(code: int, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(list(args), code, out, err)

    if args[:2] == ("sh", "-c"):          # main._SUPERVISOR_PROBE: this container always has s6
        return done(0, "s6\n")
    if args[0] == "/command/s6-svstat" and len(args) == 2:
        request = {"op": "status", "name": args[1].removeprefix(_RUN)}
    elif args[0] == "/command/s6-svc" and len(args) == 3 and args[1] in ACTIONS:
        request = {"op": "service", "name": args[2].removeprefix(_RUN), "action": ACTIONS[args[1]]}
    else:
        return done(126, err="not available in this install")
    try:
        a = ask(request, timeout)
    except (OSError, ValueError):
        return done(1, err="Alice isn't running")
    return done(0 if a.get("ok") else 1, str(a.get("out") or ""), str(a.get("error") or ""))


def restart() -> subprocess.CompletedProcess[str]:
    """Her whole container, for a changed key. Docker starts it again."""
    try:
        a = ask({"op": "restart"}, 30)
    except (OSError, ValueError):
        a = {"error": "Alice isn't running"}
    return subprocess.CompletedProcess(["restart"], 0 if a.get("ok") else 1, "", str(a.get("error") or ""))


def context(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """main._daemon_context_call's request to the speaking daemon."""
    try:
        a = ask({"op": "context", "payload": payload}, 120)
        return int(a["status"]), dict(a["body"])
    except OSError:
        return 503, {"error": "Alice isn't running"}
    except (ValueError, KeyError, TypeError):
        return 502, {"error": "bad daemon response"}
