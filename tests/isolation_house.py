"""A made-up household on a real console and a real status site, for the isolation tests
(tests/test_alice_console_isolation*.py).

Both run in a process of their own, with nothing of this machine's environment: the console
takes its folders and the status site's address when it is imported, and the defaults are the
live ones. Speech engines are the console's own fakes, no address it knows leads anywhere,
and what would go to a push service goes into a file.

robin is the owner. sam and kim live there too. alex is a second owner. gone was in the
household until just now: the sign-in is still there, the name isn't on the list any more.
"""
from __future__ import annotations

import base64
import contextlib
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "made-up-password"
KEY = "k" * 24
PEOPLE = ("robin", "alex", "sam", "kim", "gone")
#: What each of them has written, and what is in their files. In nobody else's answers.
WORDS = {p: f"{p}-wrote-this" for p in PEOPLE}
FILES = {p: f"{p}-has-this-file".encode() for p in PEOPLE}
DAY = "2026-12-20"
LIST = """principals:
  robin: {role: owner, primary: true, display_name: Robin}
  alex: {role: owner, display_name: Alex}
  sam: {role: household, display_name: Sam}
  kim: {role: household, display_name: Kim}
"""


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def attachment(person: str) -> str:
    return f"{DAY}/20261220-120000-0-{person}.txt"


def _write(tmp: Path) -> None:
    status, uploads = tmp / "mind/inner/status", tmp / "uploads/chat" / DAY
    for d in (status, uploads, tmp / "mind/inner/surface", tmp / "mind/inner/status-server", tmp / "home", tmp / "cfg"):
        d.mkdir(parents=True, exist_ok=True)
    (tmp / "mind/inner/status-server/key").write_text(KEY)
    (status / "index.md").write_text("# Overview\n")
    (status / "pages.json").write_text("[]")
    for n, p in enumerate(PEOPLE):
        name = attachment(p)
        (uploads / name.split("/")[1]).write_bytes(FILES[p])
        rows = [{"id": f"id-{p}", "client_id": f"client-{p}", "from": "jason" if p == "robin" else p, "text": WORDS[p],
                 "at": f"2026-12-20T12:00:0{n}-0500",
                 "attachments": [{"name": f"{p}.txt", "path": f"/up/chat/{name}", "bytes": 9}]},
                {"id": f"answer-{p}", "from": "alice", "text": f"Answer to {WORDS[p]}", "at": f"2026-12-20T12:01:0{n}-0500"}]
        log = status / (".chat.jsonl" if p == "robin" else f".chat-{p}.jsonl")
        log.write_text("".join(json.dumps(r) + "\n" for r in rows))
    asks = [{"id": f"ask-{p}", "text": f"To do: {WORDS[p]}", "created": "2026-12-20T12:00:00Z",
             **({} if p == "robin" else {"for": p})} for p in PEOPLE]
    (status / "asks.jsonl").write_text("".join(json.dumps(a) + "\n" for a in asks))
    from alice_forge.task_store import TaskStore

    store = TaskStore(tmp / "mind/inner/tasks")
    for p in PEOPLE:
        t = store.create(title=WORDS[p], kind="woy", verb="Read", target=WORDS[p], context="x")
        if p != "robin":
            with (tmp / "mind/inner/tasks" / t.id / "task.yaml").open("a") as fh:
                fh.write(f"for: {p}\n")
    (tmp / "cfg/principals.yaml").write_text(LIST)
    (tmp / "voice").mkdir()


def _serve(tmp: Path) -> None:
    """In the process of its own."""
    from status_site import server as site
    from status_site._sse import SectionBroadcaster

    cfg = site.Config(status_dir=tmp / "mind/inner/status", surface_dir=tmp / "mind/inner/surface",
                      upload_dir=tmp / "uploads", upload_dir_alias="/up", key=KEY, port=0, host="127.0.0.1")
    cfg.broadcaster = SectionBroadcaster(site.section_renderers(cfg), tick_seconds=0.2,
                                         snapshot_augmentor=lambda: site.build_todo_snapshot_fields(cfg))
    cfg.broadcaster.start()
    srv = site.make_server(cfg)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    os.environ["ALICE_CONSOLE_STATUS_SITE_URL"] = f"http://127.0.0.1:{srv.server_address[1]}"

    import uvicorn
    from backend import push

    async def sender(sub, data, _vapid) -> int:
        with (tmp / "pushed.jsonl").open("a") as fh:
            fh.write(json.dumps({"to": sub["user"], "endpoint": sub["endpoint"], **json.loads(data)}) + "\n")
        return 201

    push.webpush_sender = sender
    push.watch_loop.__defaults__ = (0.1,)
    from backend import main, nav

    nav.SNAPSHOT_TTL_S = 0.0
    main._PUSH.window = 0.0
    for p in PEOPLE:
        salt = secrets.token_bytes(16)
        f = tmp / "cfg/auth.json" if p == "robin" else tmp / f"cfg/users/{p}/auth.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"username": p, "salt": _b64(salt), "hash": _b64(main._scrypt(PASSWORD, salt)),
                                 "session_key": _b64(secrets.token_bytes(32))}))
        f.with_name("passkeys.json").write_text(json.dumps({"user_id": _b64(b"x" * 32), "credentials": [
            {"id": f"passkey{p}", "public_key": "x", "sign_count": 1, "rp_id": "console.jcronq.com", "label": f"{p}'s phone"}]}))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    (tmp / "ports.tmp").write_text(json.dumps({"console": sock.getsockname()[1], "site": srv.server_address[1]}))
    server = uvicorn.Server(uvicorn.Config(main.app, log_level="warning"))

    def ready() -> None:
        while not server.started:
            time.sleep(0.02)
        os.replace(tmp / "ports.tmp", tmp / "ports.json")

    threading.Thread(target=ready, daemon=True).start()
    server.run(sockets=[sock])


class House:
    def __init__(self, tmp: Path) -> None:
        import httpx

        self.tmp, self._httpx, self._clients = tmp, httpx, []
        _write(tmp)
        nowhere = "http://127.0.0.1:1"
        env = {
            "PATH": "/usr/bin:/bin", "HOME": str(tmp / "home"), "ALICE_MIND": str(tmp / "mind"), "ALICE_REPO": str(ROOT),
            "PYTHONPATH": os.pathsep.join(map(str, (ROOT / "apps/alice-console", ROOT / "src", ROOT))),
            "PYTHONDONTWRITEBYTECODE": "1", "ALICE_SECRETS_DIR": str(tmp / "secrets"),
            "ALICE_CONSOLE_AUTH_FILE": str(tmp / "cfg/auth.json"), "ALICE_CONSOLE_AUTH": str(tmp / "cfg/auth.json"),
            "ALICE_CONSOLE_ENV_FILE": str(tmp / "alice.env"), "ALICE_CONSOLE_CONTAINER_RUNTIME": "false",
            "ALICE_CONSOLE_LITELLM_URL": nowhere, "ALICE_CONSOLE_USAGE_URL": nowhere, "ALICE_CONSOLE_LLM_PROXY_URL": nowhere,
            "ALICE_CONSOLE_SPENDLOG_URL": "",
            "ALICE_CONSOLE_LLAMA_SERVERS": '[{"name": "none", "port": 1, "service": "none", "host": "nowhere.invalid"}]', "ALICE_CONSOLE_VOICE": "fake", "ALICE_CONSOLE_VOICE_DIR": str(tmp / "voice"),
            "ALICE_CONSOLE_VOICE_CLIPS_DIR": str(tmp / "clips"), "ALICE_CONSOLE_CHAT_ATTACH_DIR": str(tmp / "staged"),
        }
        self._log = (tmp / "log").open("wb")
        self._proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), str(tmp)], env=env, cwd=tmp,
                                      stdout=self._log, stderr=subprocess.STDOUT)
        until = time.monotonic() + 90
        while not (tmp / "ports.json").exists():
            if self._proc.poll() is not None or time.monotonic() > until:
                self.close()
                raise RuntimeError("the made-up household didn't start:\n" + (tmp / "log").read_text()[-3000:])
            time.sleep(0.05)
        ports = json.loads((tmp / "ports.json").read_text())
        self.console, self.site = (f"http://127.0.0.1:{ports[k]}" for k in ("console", "site"))

    def auth_file(self, person: str) -> Path:
        return self.tmp / "cfg/auth.json" if person == "robin" else self.tmp / f"cfg/users/{person}/auth.json"

    def cookie(self, person: str) -> dict[str, str]:
        """As the server signs one for somebody who has just signed in."""
        import hashlib
        import hmac

        a = json.loads(self.auth_file(person).read_text())
        now = int(time.time())
        body = _b64(json.dumps({"u": person, "p": person, "iat": now, "exp": now + 3600, "nonce": secrets.token_hex(4),
                                "at": now}, separators=(",", ":")).encode())
        key = base64.urlsafe_b64decode(a["session_key"] + "==")
        return {COOKIE: f"{body}.{_b64(hmac.new(key, body.encode(), hashlib.sha256).digest())}"}

    def as_(self, person: "str | None", **kw):
        """A client signed in as that person; ``None``: nobody."""
        c = self._httpx.Client(base_url=self.console, cookies=self.cookie(person) if person else None, timeout=20, **kw)
        self._clients.append(c)
        return c

    def chat(self, person: str) -> list[dict]:
        name = ".chat.jsonl" if person == "robin" else f".chat-{person}.jsonl"
        return [json.loads(x) for x in (self.tmp / "mind/inner/status" / name).read_text().splitlines()]

    def says(self, person: str, text: str) -> None:
        """Alice writes in that person's chat."""
        name = ".chat.jsonl" if person == "robin" else f".chat-{person}.jsonl"
        with (self.tmp / "mind/inner/status" / name).open("a") as fh:
            fh.write(json.dumps({"id": secrets.token_hex(6), "from": "alice", "text": text,
                                 "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}) + "\n")

    def surfaces(self) -> list[str]:
        """What has gone to Alice."""
        return [p.read_text() for p in sorted((self.tmp / "mind/inner/surface").glob("*.md"))]

    def asks(self) -> dict[str, dict]:
        rows = map(json.loads, (self.tmp / "mind/inner/status/asks.jsonl").read_text().splitlines())
        return {r["id"]: r for r in rows}

    def tasks(self) -> dict[str, Path]:
        """Whose task it is → its file."""
        found = {}
        for f in (self.tmp / "mind/inner/tasks").glob("task-*/task.yaml"):
            found[next(p for p in PEOPLE if WORDS[p] in f.read_text())] = f
        return found

    def pushed(self) -> list[dict]:
        with contextlib.suppress(FileNotFoundError):
            return [json.loads(x) for x in (self.tmp / "pushed.jsonl").read_text().splitlines()]
        return []

    def close(self) -> None:
        for c in self._clients:
            c.close()
        self._proc.terminate()
        try:
            self._proc.wait(10)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait()
        self._log.close()


COOKIE = "alice_console_session"

if __name__ == "__main__":
    _serve(Path(sys.argv[1]))
