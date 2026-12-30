#!/usr/bin/env python3
"""alice-control: what the app may ask of Alice's container.

The app (apps/alice-console) runs in a container of its own without the Docker socket. This is the
narrow way in: a Unix socket in a folder both containers have, one JSON line in, one out.

    {"op": "status", "name": S}                 s6-svstat of one service
    {"op": "service", "name": S, "action": A}   A: start, stop, restart
    {"op": "restart"}                           the whole container; Docker starts it again
    {"op": "context", "payload": {...}}         the speaking daemon's route for editing a message

S must be in SERVICES. No request takes a command, a path or an address.

It runs as root, because s6 wants that. So it is part of the image, not of the checkout, which Alice
can write to, and it runs with ``python3 -I``. Only root and the owner's user can open the socket.
"""
from __future__ import annotations

import json
import os
import pwd
import socketserver
import subprocess
import sys
import urllib.error
import urllib.request

SOCKET = os.environ.get("ALICE_CONTROL_SOCKET", "/state/control/control.sock")
SVSTAT, SVC = "/command/s6-svstat", "/command/s6-svc"
HALT = "/run/s6/basedir/bin/halt"
MAX_REQUEST = 16 * 1024 * 1024
FLAGS = {"start": ("-u",), "stop": ("-Dd",), "restart": ("-t",)}
SERVICES = frozenset({
    "alice-speaking", "alice-thinker", "alice-thinker-watchdog", "alice-memory-worker",
    "alice-reload-watcher", "alice-viewer", "alice-face-caption", "alice-gh-watcher",
    "alice-gh-reconciler", "alice-gh-state-mirror", "alice-sm-dispatcher", "alice-autopush",
    "alice-index-rebuild", "alice-repo-autopull", "alice-embedder", "signal-daemon",
})


def run(*cmd: str) -> dict:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"ok": False, "error": type(e).__name__}
    return {"ok": r.returncode == 0, "out": r.stdout.strip(), "error": r.stderr.strip()}


def context(payload: dict) -> dict:
    port = os.environ.get("ALICE_VIEWER_CHAT_PORT", "") or "8181"
    req = urllib.request.Request(f"http://127.0.0.1:{int(port)}/api/viewer-chat/context",
                                 data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            code, body = r.status, r.read()
    except urllib.error.HTTPError as e:
        code, body = e.code, e.read()
    except OSError:
        return {"status": 503, "body": {"error": "Alice is starting"}}
    try:
        return {"status": code, "body": json.loads(body or b"{}")}
    except ValueError:
        return {"status": 502, "body": {"error": "bad daemon response"}}


def answer(q: object) -> dict:
    if not isinstance(q, dict):
        return {"ok": False, "error": "not a request"}
    op, name = q.get("op"), q.get("name")
    if op in ("status", "service"):
        if not isinstance(name, str) or name not in SERVICES:
            return {"ok": False, "error": "unknown service"}
        if op == "status":
            return run(SVSTAT, f"/run/service/{name}")
        action = q.get("action")
        if not isinstance(action, str) or action not in FLAGS:
            return {"ok": False, "error": "unknown action"}
        return run(SVC, *FLAGS[action], f"/run/service/{name}")
    if op == "restart":
        return run(HALT)
    if op == "context" and isinstance(q.get("payload"), dict):
        return context(q["payload"])
    return {"ok": False, "error": "unknown request"}


class Handler(socketserver.StreamRequestHandler):
    timeout = 120

    def handle(self) -> None:
        try:
            line = self.rfile.readline(MAX_REQUEST + 1)
            reply = answer(json.loads(line)) if len(line) <= MAX_REQUEST else {"ok": False, "error": "too long"}
        except ValueError:
            reply = {"ok": False, "error": "not a request"}
        except OSError:
            return
        if len(line) < 65536:        # a message being edited stays out of the log
            print("alice-control:", self.said(line), "ok" if reply.get("ok") or reply.get("status") == 200 else "refused",
                  flush=True)
        try:
            self.wfile.write(json.dumps(reply).encode())
        except OSError:
            pass

    @staticmethod
    def said(line: bytes) -> str:
        try:
            q = json.loads(line)
            return " ".join(str(q.get(k)) for k in ("op", "name", "action") if q.get(k))[:120]
        except (ValueError, AttributeError):
            return "?"


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


def main() -> int:
    os.makedirs(os.path.dirname(SOCKET), exist_ok=True)
    if os.path.lexists(SOCKET):
        os.unlink(SOCKET)
    old = os.umask(0o177)
    try:
        server = Server(SOCKET, Handler)
    finally:
        os.umask(old)
    if os.geteuid() == 0:
        try:
            owner = pwd.getpwnam("alice")
            os.chown(SOCKET, owner.pw_uid, owner.pw_gid)
        except KeyError:
            pass
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
