"""A media host of the test's own: Radarr, Sonarr, a book library, mail, and an ``ssh`` that runs commands right here.

The real commands of :mod:`alice_speaking.media.remote` run in a real shell, so an escape that doesn't hold would show.
Nothing outside the test's folder is touched. Everything in it is made up.
"""

from __future__ import annotations

import json
import os
import pathlib
import socketserver
import sqlite3
import stat
import sys
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

KEY = "0123456789abcdef0123456789abcdef"
ADDRESS = "sam-reader@example.com"

_SSH = """#!/bin/sh
while [ "$1" != "--" ]; do shift; done
shift 2
printf '%s\\0' "$1" >> "$MEDIA_ROOT/commands"
[ -e "$MEDIA_ROOT/away" ] && exit 255
exec sh -c "$1"
"""

_DOCKER = """#!PYTHON
import json, os, pathlib, shutil, sqlite3, subprocess, sys
root = pathlib.Path(os.environ["MEDIA_ROOT"])
args = [a for a in sys.argv[2:] if a != "-i"]
box, args = args[0], args[1:]
if args[0] == "sh":
    sys.exit(subprocess.run(["sh", "-c", args[2].replace("/config/config.xml", str(root / box / "config.xml"))]).returncode)
if args[0] == "python3":
    given = sys.stdin.read().replace('"/config"', json.dumps(str(root / "config")))
    sys.exit(subprocess.run([sys.executable, *args[1:]], input=given, text=True).returncode)
if args[0] == "calibredb":
    assert args[1] == "add" and len(args) == 4, args
    lib, path = pathlib.Path(args[2].split("=", 1)[1]), pathlib.Path(args[3])
    title, _, author = path.stem.partition(" - ")
    db = sqlite3.connect(lib / "metadata.db")
    if db.execute("SELECT 1 FROM books WHERE title = ?", (title,)).fetchone():
        print("The following books were not added as they already exist"); sys.exit()
    n = db.execute("SELECT max(id) FROM books").fetchone()[0] + 1
    (lib / str(n)).mkdir(); shutil.copy(path, lib / str(n) / "book.epub")
    db.execute("INSERT INTO books VALUES (?, ?, ?, 1.0)", (n, title, str(n)))
    db.execute("INSERT INTO data VALUES (?, 'EPUB', 'book')", (n,))
    db.execute("INSERT INTO authors VALUES (?, ?)", (n + 1000, author)); db.execute("INSERT INTO books_authors_link VALUES (?, ?, ?)", (n, n, n + 1000))
    db.commit(); print("Added book ids: %d" % n); sys.exit()
sys.exit("not a command this host knows: %r" % args)
"""


def epub(path: pathlib.Path, title: str, author: str, **more: str) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("x/content.opf", f"<package><dc:title id='t'>{title}</dc:title><dc:creator>{author}</dc:creator></package>")
        for name, text in more.items():
            z.writestr(name.replace("_", "."), text)
    return path


class _Mail(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        def say(line: str) -> None:
            self.wfile.write(line.encode() + b"\r\n")

        say("220 hi")
        got: dict = {"to": []}
        while line := self.rfile.readline().decode().strip():
            verb = line.split()[0].upper()
            if verb == "EHLO":
                say("250-hi")
                say("250 AUTH PLAIN")
            elif verb == "AUTH":
                say("235 ok")
            elif verb == "RCPT":
                got["to"].append(line)
                say("250 ok")
            elif verb == "DATA":
                say("354 go")
                text = b""
                while (part := self.rfile.readline()) != b".\r\n":
                    text += part
                self.server.mails.append(got | {"text": text})  # type: ignore[attr-defined]
                say("250 ok")
            elif verb == "QUIT":
                return say("221 bye")
            else:
                say("250 ok")


class MediaHost:
    def __init__(self, root: pathlib.Path, monkeypatch) -> None:
        from cryptography.fernet import Fernet

        self.root = root
        for name in ("bin", "radarr", "sonarr", "config", "books", "inbox", "landing"):
            (root / name).mkdir(parents=True)
        self.films: dict[int, dict] = {}
        self.series: dict[int, dict] = {}
        self.queue: list[dict] = []
        self.requests: list[tuple[str, str, dict, object]] = []
        self.refuses = False
        self.lookup = {
            "movie": [{"title": "The Walrus", "year": 2001, "tmdbId": 11}, {"title": "The Walrus Returns", "year": 2004, "tmdbId": 12},
                      *({"title": f"Film {n}", "year": 2010, "tmdbId": 100 + n} for n in range(3))],
            "series": [{"title": "Harbour", "year": 1999, "tvdbId": 21, "seasons": [{"seasonNumber": n} for n in range(4)]},
                       {"title": "Lighthouse", "year": 2005, "tvdbId": 22, "seasons": [{"seasonNumber": 1}]}],
        }
        for name in ("radarr", "sonarr"):
            (root / name / "config.xml").write_text(f"<Config>\n  <Port>1</Port>\n  <ApiKey>{KEY}</ApiKey>\n</Config>\n")
        self._program("ssh", _SSH)
        self._program("docker", _DOCKER.replace("PYTHON", sys.executable))
        self._program("python3", f'#!/bin/sh\nexec {sys.executable} "$@"\n')
        monkeypatch.setenv("PATH", f"{root / 'bin'}:{os.environ['PATH']}")
        monkeypatch.setenv("MEDIA_ROOT", str(root))
        self.web = self._serve(ThreadingHTTPServer(("127.0.0.1", 0), self._web()))
        self.mail = self._serve(socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Mail))
        self.mail.mails = []  # type: ignore[attr-defined]

        db = sqlite3.connect(root / "books/metadata.db")
        db.executescript("""CREATE TABLE books (id INTEGER, title, path, series_index); CREATE TABLE data (book, format, name);
            CREATE TABLE authors (id, name); CREATE TABLE books_authors_link (id, book, author);
            CREATE TABLE series (id, name); CREATE TABLE books_series_link (book, series);
            INSERT INTO books VALUES (1, 'Salt and Rope', 'Ada/Salt', 2.0); INSERT INTO data VALUES (1, 'EPUB', 'Salt');
            INSERT INTO authors VALUES (1, 'Ada O''Neil'); INSERT INTO books_authors_link VALUES (1, 1, 1);
            INSERT INTO series VALUES (1, 'The Quay'); INSERT INTO books_series_link VALUES (1, 1);
            INSERT INTO books VALUES (2, 'Only a PDF', 'x', 1.0); INSERT INTO data VALUES (2, 'PDF', 'x');""")
        db.commit()
        epub(root / "books/Ada/Salt/Salt.epub", "Salt and Rope", "Ada O'Neil", oceanofpdf_com="ad")
        secret = Fernet.generate_key()
        (root / "config/.key").write_bytes(secret)
        app = sqlite3.connect(root / "config/app.db")
        app.executescript("""CREATE TABLE user (name, kindle_mail);
            CREATE TABLE settings (mail_server, mail_port, mail_login, mail_password_e, mail_from, mail_use_ssl, mail_size);
            INSERT INTO user VALUES ('samreads', 'sam-reader@example.com'), ('noaddress', '');""")
        app.execute("INSERT INTO settings VALUES ('127.0.0.1', ?, 'me', ?, 'me@example.com', 0, 26214400)",
                    (self.mail.server_address[1], Fernet(secret).encrypt(b"pass")))
        app.commit()

    def _program(self, name: str, text: str) -> None:
        path = self.root / "bin" / name
        path.write_text(text)
        path.chmod(path.stat().st_mode | stat.S_IXUSR)

    @staticmethod
    def _serve(server):
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def close(self) -> None:
        for server in (self.web, self.mail):
            server.shutdown()
            server.server_close()

    def settings(self, **readers: str) -> dict:
        port = self.web.server_address[1]
        r = str(self.root)
        return {"host": "me@media.example",
                "films": {"container": "radarr", "port": port, "folder": "/data/Films", "profile": 6},
                "series": {"container": "sonarr", "port": port, "folder": "/data/Series", "profile": 4},
                "books": {"container": "library", "library": f"{r}/books", "inbox": f"{r}/inbox", "inbox_there": f"{r}/inbox",
                          "landing": f"{r}/landing", "readers": readers}}

    @property
    def commands(self) -> list[str]:
        path = self.root / "commands"
        return path.read_text().split("\0")[:-1] if path.exists() else []

    @property
    def posts(self) -> list[tuple[str, dict]]:
        return [(path, body) for verb, path, _, body in self.requests if verb == "POST"]

    def _web(host):  # noqa: N805
        class Web(BaseHTTPRequestHandler):
            def log_message(self, *a) -> None:
                pass

            def answer(self) -> None:
                url = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                size = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(size)) if size else None
                what = url.path.removeprefix("/api/v3/")
                host.requests.append((self.command, what, query, body))
                code, out = 200, None
                if self.headers.get("X-Api-Key") != KEY:
                    code = 401
                elif what.endswith("/lookup"):
                    have = host.films if what.startswith("movie") else host.series
                    out = [x | ({"id": 1} if (x.get("tmdbId") or x["tvdbId"]) in have else {}) for x in host.lookup[what.split("/")[0]]]
                elif what == "queue/details":
                    out = host.queue
                elif what in ("movie", "series"):
                    have, key = (host.films, "tmdbId") if what == "movie" else (host.series, "tvdbId")
                    if self.command == "POST" and host.refuses:
                        code = 400
                    elif self.command == "POST":
                        have[body[key]] = out = body | {"id": len(have) + 1, "hasFile": False}
                    else:
                        out = [x for n, x in have.items() if n == int(query[key])]
                else:
                    code = 404
                data = json.dumps(out).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_DELETE = answer

        return Web
