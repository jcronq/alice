"""What runs on the media host, and nothing else does.

Each command is fixed text; only names from the settings are in it. Everything that came from a person or a server goes in
on stdin, as JSON or as escaped curl settings, so no shell ever reads it. There is no call that deletes or changes anything.

The keys of Radarr and Sonarr stay in their containers: the fixed command reads them there and hands them to curl, without
a process list or this program ever seeing them. The same goes for the mail password and the reading addresses.
"""

from __future__ import annotations

import asyncio
import json
import shlex
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import urlencode

from .settings import Books, Server

#: ``(argv, stdin, seconds) -> (exit code, stdout)``. Raises :class:`Unreachable` when it takes too long.
Run = Callable[[list[str], bytes, float], Awaitable[tuple[int, bytes]]]


class Unreachable(RuntimeError):
    """It didn't answer. Whether it did something isn't known."""


class Refused(RuntimeError):
    """It answered, and said no."""


async def run(argv: list[str], given: bytes, seconds: float) -> tuple[int, bytes]:
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(given), seconds)
    except asyncio.TimeoutError:
        raise Unreachable("took too long") from None
    finally:
        if proc.returncode is None:
            proc.kill()
    return proc.returncode or 0, out


class Host:
    def __init__(self, address: str, run: Run = run) -> None:
        self._address, self._run = address, run

    async def ask(self, command: str, given: str, seconds: float = 60.0) -> str:
        code, out = await self._run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", self._address, command], given.encode(), seconds)
        if code:
            raise Unreachable(f"exit code {code}")
        return out.decode("utf-8", "replace")

    async def script(self, code: str, given: dict[str, Any], *, container: str = "", seconds: float = 60.0) -> Any:
        """A fixed Python program, there or in a container. ``given`` is all it gets, on stdin."""
        # Not from the folder it starts in, and without settings from outside.
        command = (f"docker exec -i {container} " if container else "") + "python3 -I -c " + shlex.quote(code)
        try:
            return json.loads(await self.ask(command, json.dumps(given), seconds))
        except ValueError:
            raise Unreachable("the answer couldn't be read") from None


# -- films and series ---------------------------------------------------------------

_KEY = r'sed -n "s|.*<ApiKey>\([0-9A-Za-z]*\)</ApiKey>.*|header = \"X-Api-Key: \1\"|p" /config/config.xml'


class Arr:
    """Radarr or Sonarr: look up, add one, see how it stands."""

    def __init__(self, host: Host, server: Server, *, series: bool) -> None:
        self._host, self._server, self._series = host, server, series
        self._what, self._id = ("series", "tvdbId") if series else ("movie", "tmdbId")
        self._command = f"docker exec -i {server.container} sh -c " + shlex.quote("{ " + _KEY + "; cat; } | curl -q -sS -K -")

    async def _call(self, path: str, query: Optional[dict[str, Any]] = None, body: Any = None) -> Any:
        url = f"http://127.0.0.1:{self._server.port}/api/v3/{path}" + (f"?{urlencode(query)}" if query else "")
        # JSON in ASCII, written as a JSON string: only \" and \\ are escaped, which curl reads the same way.
        lines = [f'url = "{url}"', "globoff", "max-time = 40", r'write-out = "\n%{http_code}"', 'proto = "=http"']
        if body is not None:
            lines += ['header = "Content-Type: application/json"', f"data-raw = {json.dumps(json.dumps(body))}"]
        text, _, code = (await self._host.ask(self._command, "\n".join(lines) + "\n")).rpartition("\n")
        if code.startswith("4"):
            raise Refused(f"HTTP {code}")
        if not code.startswith("2"):
            raise Unreachable(f"HTTP {code}")
        try:
            return json.loads(text)
        except ValueError:
            raise Unreachable("the answer couldn't be read") from None

    async def look(self, term: str) -> list[dict]:
        got = await self._call(f"{self._what}/lookup", {"term": term})
        return [x for x in got if isinstance(x, dict) and type(x.get(self._id)) is int and x[self._id] > 0 and x.get("title")]

    async def have(self, ref: int) -> Optional[dict]:
        """Its entry in the library, also while the file is still missing."""
        got = await self._call(self._what, {self._id: ref})
        return next((x for x in got if x.get(self._id) == ref), None)

    async def add(self, title: str, year: int, ref: int, seasons: Optional[dict[int, bool]] = None) -> None:
        """``seasons``: number -> wanted. Folder and quality are the settings'."""
        body = {"title": title, "year": year, self._id: ref, "qualityProfileId": self._server.profile,
                "rootFolderPath": self._server.folder, "monitored": True}
        if self._series:
            body |= {"seasonFolder": True, "seriesType": "standard", "languageProfileId": 1,
                     "seasons": [{"seasonNumber": n, "monitored": on} for n, on in (seasons or {}).items()],
                     "addOptions": {"ignoreEpisodesWithFiles": True, "searchForMissingEpisodes": True}}
        else:
            body |= {"minimumAvailability": "released", "addOptions": {"searchForMovie": True}}
        await self._call(self._what, body=body)

    async def loading(self, entry: dict) -> str:
        """How far the download is, in words; "" when there is none."""
        rows = await self._call("queue/details", {"seriesId" if self._series else "movieId": entry["id"]})
        if not rows:
            return ""
        if any(r.get("trackedDownloadState") in ("importBlocked", "importFailed", "failedPending", "failed") for r in rows):
            return "downloaded, but it couldn't be put into the library"
        size = sum(r.get("size") or 0 for r in rows)
        return f"downloading, {100 * (1 - sum(r.get('sizeleft') or 0 for r in rows) / size):.0f} %" if size else "downloading"


# -- books --------------------------------------------------------------------------

_LIBRARY = r'''
import json, sqlite3, sys
from pathlib import Path
given = json.load(sys.stdin)
db = sqlite3.connect(Path(given["library"], "metadata.db").as_uri() + "?mode=ro", uri=True)
rows = db.execute("""SELECT b.id, b.title, (SELECT group_concat(a.name, ' & ') FROM books_authors_link l JOIN authors a ON a.id = l.author
  WHERE l.book = b.id) FROM books b WHERE EXISTS (SELECT 1 FROM data d WHERE d.book = b.id AND d.format = 'EPUB')""")
print(json.dumps([{"id": i, "title": t, "author": (a or "").replace("|", ",")} for i, t, a in rows]))
'''

_FILES = r'''
import json, os, sys
out = []
for top in json.load(sys.stdin)["folders"]:
    for at, dirs, names in os.walk(top):
        if at[len(top):].count("/") >= 4:
            dirs[:] = []
        for n in names:
            path = os.path.join(at, n)
            if n.lower().endswith(".epub") and os.path.isfile(path) and not os.path.islink(path):
                try:
                    path.encode()
                except UnicodeError:
                    continue
                out.append(path)
print(json.dumps(out))
'''

# What a book says about itself. A file that isn't whole yet can't be opened, and is left out.
_INSIDE = r'''
import html, json, re, sys, zipfile
out = []
for path in json.load(sys.stdin)["paths"]:
    try:
        with zipfile.ZipFile(path) as z:
            opf = next(i for i in z.infolist() if i.filename.lower().endswith(".opf") and i.file_size < 5000000)
            text = z.read(opf).decode("utf-8", "replace")
    except Exception:
        continue
    def said(tag):
        found = re.search(r"<(?:\w+:)?%s\b[^>]*>([^<]*)<" % tag, text)
        return html.unescape(found.group(1)).strip()[:300] if found else ""
    out.append({"path": path, "title": said("title"), "author": said("creator")})
print(json.dumps(out))
'''

_SHELVE = r'''
import filecmp, json, os, re, shutil, subprocess, sys
given = json.load(sys.stdin)
path, inbox = given["path"], os.path.realpath(given["inbox"])
real = os.path.realpath(path)
inside = lambda top: real.startswith(os.path.realpath(top) + os.sep)
if not real.lower().endswith(".epub") or not os.path.isfile(real) or not any(map(inside, (inbox, given["landing"]))):
    print(json.dumps({"id": 0, "why": "not a book there"})); sys.exit()
if not inside(inbox):
    stem, n = os.path.basename(real)[:-5], 1
    to = os.path.join(inbox, stem + ".epub")
    while os.path.exists(to) and not filecmp.cmp(real, to, shallow=False):
        n += 1
        to = os.path.join(inbox, "%s (%d).epub" % (stem, n))
    if not os.path.exists(to):
        shutil.copyfile(real, to + ".part"); os.replace(to + ".part", to)
    real = to
there = given["inbox_there"] + real[len(inbox):]
got = subprocess.run(["docker", "exec", given["container"], "calibredb", "add", "--library-path=" + given["library"], there],
                     stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
found = re.search(r"Added book ids?:\s*(\d+)", got.stdout.decode("utf-8", "replace"))
print(json.dumps({"id": int(found.group(1)) if found else 0, "why": "" if found else "calibredb: exit code %d" % got.returncode}))
'''

# One program for both ways, so that a book is the same in the mail and in the chat.
_OUT = r'''
import base64, io, json, os, re, smtplib, sqlite3, ssl, sys, zipfile
from email.message import EmailMessage
from pathlib import Path
given = json.load(sys.stdin)
def end(stage="", **more):
    print(json.dumps({"ok": not stage, "stage": stage, **more})); sys.exit()
lib = Path(given["library"])
db = sqlite3.connect((lib / "metadata.db").as_uri() + "?mode=ro", uri=True)
row = db.execute("SELECT b.title, b.path, d.name, b.series_index FROM books b JOIN data d ON d.book = b.id AND d.format = 'EPUB' WHERE b.id = ?",
                 (given["id"],)).fetchone()
if not row:
    end("no such book")
title, folder, stem, number = row
author = (db.execute("SELECT a.name FROM books_authors_link l JOIN authors a ON a.id = l.author WHERE l.book = ? ORDER BY l.id", (given["id"],)).fetchone() or [""])[0].replace("|", ",")
series = (db.execute("SELECT s.name FROM books_series_link l JOIN series s ON s.id = l.series WHERE l.book = ?", (given["id"],)).fetchone() or [""])[0]
data = (lib / folder / (stem + ".epub")).read_bytes()
# Mail servers refuse a book with this file in it.
with zipfile.ZipFile(io.BytesIO(data)) as z:
    if any("oceanofpdf" in n.lower() for n in z.namelist()):
        new = io.BytesIO()
        with zipfile.ZipFile(new, "w") as to:
            for i in z.infolist():
                if "oceanofpdf" not in i.filename.lower():
                    to.writestr(i, z.read(i))
        data = new.getvalue()
name = ("%s %02d - " % (series, number) if series and number is not None else "") + title + (" - " + author if author else "")
name = re.sub(r'[\x00-\x1f\x7f/\\:*?"<>|]+', " ", name).strip(" .")[:150] + ".epub"
if not given["user"]:
    if len(data) > 60000000:
        end("too big")
    end(name=name, book=base64.b64encode(data).decode())
from cryptography.fernet import Fernet
config = Path(given["config"])
app = sqlite3.connect((config / "app.db").as_uri() + "?mode=ro", uri=True)
to = (app.execute("SELECT kindle_mail FROM user WHERE name = ?", (given["user"],)).fetchone() or [""])[0] or ""
if not re.fullmatch(r"[\w.+-]+@[\w-]+(\.[\w-]+)+", to):
    end("no address")
server, port, login, secret, sender, how, most = app.execute("SELECT mail_server, mail_port, mail_login, mail_password_e, mail_from, mail_use_ssl, mail_size FROM settings").fetchone()
if len(data) * 1.4 > (most or 25000000):
    end("too big")
msg = EmailMessage()
msg["Subject"], msg["From"], msg["To"] = re.sub(r"\s+", " ", title), sender or login, to
msg.set_content("Your book.")
msg.add_attachment(data, maintype="application", subtype="epub+zip", filename=name)
try:
    password = Fernet((config / ".key").read_bytes()).decrypt(secret).decode()
    with (smtplib.SMTP_SSL if how == 2 else smtplib.SMTP)(server, int(port), timeout=60) as s:
        s.ehlo()
        if how != 2 and (how == 1 or s.has_extn("starttls")):
            s.starttls(context=ssl.create_default_context()); s.ehlo()
        s.login(login, password)
        s.send_message(msg)
except Exception as exc:
    end("mail", why=type(exc).__name__)      # its text would name the address
end(name=name)
'''


class Shelf:
    """The book library, and the folders where new books wait. Books come out of here, never in from a person."""

    def __init__(self, host: Host, books: Books) -> None:
        self._host, self.books = host, books

    async def library(self) -> list[dict]:
        return await self._host.script(_LIBRARY, {"library": self.books.library}, container=self.books.container)

    async def files(self) -> list[str]:
        return await self._host.script(_FILES, {"folders": [self.books.inbox, self.books.landing]})

    async def inside(self, paths: list[str]) -> list[dict]:
        return await self._host.script(_INSIDE, {"paths": paths}) if paths else []

    async def shelve(self, path: str) -> dict:
        b = self.books
        return await self._host.script(_SHELVE, {"path": path, "inbox": b.inbox, "inbox_there": b.inbox_there, "landing": b.landing,
                                                 "container": b.container, "library": b.library}, seconds=300)

    async def out(self, book: int, user: str) -> dict:
        """Mail it to ``user``'s own address; without one, give it back."""
        return await self._host.script(_OUT, {"id": book, "user": user, "library": self.books.library, "config": "/config"},
                                       container=self.books.container, seconds=300)


__all__ = ["Arr", "Host", "Refused", "Run", "Shelf", "Unreachable", "run"]
