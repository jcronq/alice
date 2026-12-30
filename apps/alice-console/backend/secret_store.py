"""Secrets on the server: one locked file each in ``~/.alice-secrets``.

The console's Secrets page writes them (``secrets_page.py``), and
``bin/alice-secret`` (:func:`main`) lists them, gives one to a command, removes
one or brings the previous one back. Standard library only.

No value is ever printed, logged or put in an error. :meth:`SecretStore.read` and
:meth:`SecretStore.older` give one to the code that tests it, puts it where it is
used or hands it to a command. :meth:`SecretStore.names` doesn't open the files. See ``docs/components/secrets.md``.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import fcntl
import json
import os
import re
import secrets
import subprocess
import sys
import threading
from pathlib import Path
from typing import IO, Callable, Iterator
from urllib.parse import quote

MAX_BYTES = 64 * 1024
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
NAME_RULE = "A name is one word of letters, digits, dots, dashes and underscores (at most 64)."
MASK = b"[secret]"


class SecretError(Exception):
    """Something the person can be told. Never holds a value."""


class Exists(SecretError):
    """There is one of that name, and nobody said to replace it."""


def folder() -> Path:
    return Path(os.environ.get("ALICE_SECRETS_DIR") or "~/.alice-secrets").expanduser()


def checked_name(name: object) -> str:
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise SecretError(NAME_RULE)
    return name


def tidy(value: str) -> bytes:
    """A pasted value as it goes into the file: no space or empty line around it.
    One of several lines ends with a newline, as programs that read keys expect."""
    value = value.replace("\r\n", "\n").strip()
    if not value:
        raise SecretError("There is no value.")
    if "\0" in value:
        raise SecretError("The value has to be text.")
    try:
        data = (value + "\n" * ("\n" in value)).encode("utf-8")
    except UnicodeEncodeError:
        raise SecretError("The value has to be text.") from None
    if len(data) > MAX_BYTES:
        raise SecretError(f"The value is too long (at most {MAX_BYTES // 1024} KB).")
    return data


class SecretStore:
    """The folder is 0700 and each file 0600. The version before the current one
    is kept in ``.previous``, also when a secret is removed."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.previous = self.root / ".previous"

    def names(self) -> list[dict]:
        """``[{name, saved, bytes}]``: what can be known without opening a file."""
        out = []
        with contextlib.suppress(FileNotFoundError):
            for p in sorted(self.root.iterdir(), key=lambda p: p.name.lower()):
                if NAME_RE.fullmatch(p.name) and p.is_file() and not p.is_symlink():
                    st = p.stat()
                    out.append({"name": p.name, "saved": int(st.st_mtime), "bytes": st.st_size})
        return out

    def _file(self, name: str, *, there: bool = True) -> Path:
        path = self.root / checked_name(name)
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise SecretError(f"{name} is not a plain file.")
        if there and not path.exists():
            raise SecretError(f"There is no secret called {name}.")
        return path

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        """One change at a time, in folders nobody else can look into."""
        for d in (self.root, self.previous):
            d.mkdir(mode=0o700, parents=True, exist_ok=True)
            d.chmod(0o700)
        fd = os.open(self.root, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            for left in [*self.root.glob(".new-*"), *self.previous.glob(".new-*")]:   # from a crash
                left.unlink(missing_ok=True)
            yield
            os.fsync(fd)
        finally:
            os.close(fd)

    def _keep(self, path: Path) -> None:
        """A second name for the current file, so there is no moment without it."""
        aside = self.previous / f".new-{secrets.token_hex(8)}"
        os.link(path, aside)
        aside.chmod(0o600)
        os.replace(aside, self.previous / path.name)

    def put(self, name: str, value: bytes | Callable[[bytes | None], bytes], *, replace: bool = False,
            keep_for: str = "") -> str:
        """Save ``value``: ``"new"`` or ``"replaced"``. A function gets what is there now
        (or None) and gives what shall be there. ``keep_for``: a service whose key got
        out; the version with that key is kept until it is known to be refused."""
        checked_name(name)
        with self._locked():
            path = self._file(name, there=False)
            there = path.exists()
            if there and not replace:
                raise Exists(f"There is already a secret called {name}.")
            if callable(value):
                value = value(path.read_bytes() if there else None)
            if keep_for and there and not self._leaked(keep_for, name).exists():
                aside = self.previous / f".new-{secrets.token_hex(8)}"
                os.link(path, aside)
                aside.chmod(0o600)
                os.replace(aside, self._leaked(keep_for, name))
            new = self.root / f".new-{secrets.token_hex(8)}"
            try:
                fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as f:
                    os.fchmod(f.fileno(), 0o600)
                    f.write(value)
                    f.flush()
                    os.fsync(f.fileno())
                if there and path.read_bytes() != value:      # the same again: the one before stays
                    self._keep(path)
                os.replace(new, path)
            finally:
                new.unlink(missing_ok=True)
        return "replaced" if there else "new"

    def remove(self, name: str) -> None:
        with self._locked():
            path = self._file(name)
            self._keep(path)
            path.unlink()

    def restore(self, name: str) -> None:
        """Bring the previous version back; the current one takes its place."""
        with self._locked():
            path, old = self._file(name, there=False), self.previous / checked_name(name)
            if not old.is_file():
                raise SecretError(f"There is no previous version of {name}.")
            new = self.root / f".new-{secrets.token_hex(8)}"
            os.rename(old, new)
            if path.exists():
                self._keep(path)
            os.replace(new, path)

    def read(self, name: str) -> bytes:
        return self._file(name).read_bytes()

    # The key that got out, while it may still work (secret_services.py).
    def _leaked(self, service: str, name: str) -> Path:
        return self.previous / f".leaked-{checked_name(service)}-{checked_name(name)}"

    def older(self, name: str, service: str = "") -> dict[str, bytes]:
        """The versions that aren't in use any more: ``{"previous": …, "leaked": …}``."""
        out = {}
        for what, p in (("previous", self.previous / checked_name(name)),
                        ("leaked", self._leaked(service, name) if service else None)):
            with contextlib.suppress(FileNotFoundError):
                if p is not None:
                    out[what] = p.read_bytes()
        return out

    def forget_leaked(self, service: str, name: str) -> None:
        with self._locked():
            self._leaked(service, name).unlink(missing_ok=True)


# ─── giving one to a command ─────────────────────────────────────────


def _forms(value: bytes) -> list[bytes]:
    """The value, and how it is likely to turn up in what a program prints."""
    whole = value.strip()
    lines = [s for line in whole.splitlines() if len(s := line.strip()) >= 6]
    out = {value, whole, *lines}
    for v in {whole, *lines}:
        text = v.decode("utf-8", "replace")
        out |= {quote(text, safe="").encode(), json.dumps(text)[1:-1].encode(),
                json.dumps(text, ensure_ascii=False)[1:-1].encode()}
        for n in (0, 1, 2):         # inside a longer text, as in "user:value"
            part = base64.b64encode(b"\0" * n + v)[-(-n * 8 // 6):(n + len(v)) * 8 // 6]
            if len(part) >= 8:
                out |= {part, part.replace(b"+", b"-").replace(b"/", b"_")}
        if len(v) >= 4:
            out |= {v.hex().encode(), v.hex().upper().encode()}
    return sorted((f for f in out if f.strip()), key=len, reverse=True)


class Masker:
    """Takes the value out of a stream, also where it is cut into pieces."""

    def __init__(self, value: bytes) -> None:
        self._forms = _forms(value)
        self._re = re.compile(b"|".join(map(re.escape, self._forms))) if self._forms else None
        self._rest = b""

    def _may_begin(self, buf: bytes, start: int) -> int:
        """Where a form may begin whose end isn't there yet; else the end."""
        for i in range(max(start, len(buf) - len(self._forms[0]) + 1), len(buf)):
            tail = None
            for f in self._forms:
                if f[0] == buf[i] and f.startswith(buf[i:i + 16]):
                    tail = buf[i:] if tail is None else tail
                    if len(f) > len(tail) and f.startswith(tail):
                        return i
        return len(buf)

    def feed(self, data: bytes, *, last: bool = False) -> bytes:
        buf, pos, out = self._rest + data, 0, []
        if self._re is None:
            return buf
        while True:
            hold = len(buf) if last else self._may_begin(buf, pos)
            m = self._re.search(buf, pos)
            if m is None or m.start() >= hold:
                out.append(buf[pos:hold])
                self._rest = buf[hold:]
                return b"".join(out)
            out += [buf[pos:m.start()], MASK]
            pos = m.end()


def _pump(src: IO[bytes], dst: IO[bytes], value: bytes) -> None:
    masker = Masker(value)
    while True:
        data = os.read(src.fileno(), 1 << 16)
        with contextlib.suppress(OSError, ValueError):      # nobody reads it any more: let the command finish
            dst.write(masker.feed(data, last=not data))
            dst.flush()
        if not data:
            return


def use(value: bytes, command: list[str], env: str | None = None) -> int:
    """Run ``command`` with the value on its stdin, or in the environment variable
    ``env``, and take the value out of what it prints."""
    environ = dict(os.environ)
    if env:
        if b"\0" in value:
            raise SecretError("This one can't go into an environment variable.")
        environ[env] = os.fsdecode(value.rstrip(b"\n"))
    try:
        proc = subprocess.Popen(command, env=environ, stdin=None if env else subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as e:
        raise SecretError(f"{command[0]} can't be run ({type(e).__name__}).") from None
    pumps = [threading.Thread(target=_pump, args=a, daemon=True) for a in (
        (proc.stdout, sys.stdout.buffer, value), (proc.stderr, sys.stderr.buffer, value))]
    for t in pumps:
        t.start()
    if proc.stdin is not None:
        with contextlib.suppress(BrokenPipeError):
            proc.stdin.write(value)
        with contextlib.suppress(BrokenPipeError):
            proc.stdin.close()
    while True:
        try:
            code = proc.wait()
            break
        except KeyboardInterrupt:       # the command got it too; it decides
            continue
    for t in pumps:
        t.join()
    return code if code >= 0 else 128 - code


# ─── bin/alice-secret ────────────────────────────────────────────────

_HELP = """\
Secrets are saved in the console (your picture, then Secrets). Never open or print
one of these files. Give it to the command that needs it:

  alice-secret use github-token --env GH_TOKEN -- gh api user
  alice-secret use registry-password -- docker login -u me --password-stdin registry.example

The value goes to the command's standard input, or into the one environment variable
named by --env. If the command prints it, "[secret]" stands there instead, also for its
base64, hex and URL forms. That is against mistakes. A command that is made to write the
value somewhere else, or to change it first, still can.

When you printed a key, or find one where it doesn't belong, mark it in the same turn:

  alice-secret mark github yellow --why "It stood in my transcript of 3 May."

The services are GitHub and the others in the console's list; alice-secret list shows them.
"""

_MARK_HELP = """\
The colours:

{rule}

The sentence is shown to the owner. Plain words, and never the key or a part of it.
Red needs --who as well, and sends the owner one message.
"""


def main(argv: list[str] | None = None) -> int:
    from . import secret_services, secret_tools     # they need this module first

    ap = argparse.ArgumentParser(prog="alice-secret", description="Use the secrets on this server without seeing them.",
                                 epilog=_HELP, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="names, dates, sizes and colours")
    p = sub.add_parser("use", help="give one to a command",
                       usage="alice-secret use <name> [--env VARIABLE] -- command [argument ...]")
    p.add_argument("name")
    p.add_argument("--env", metavar="VARIABLE", help="put it in this environment variable instead of standard input")
    for cmd, text in (("remove", "remove one; it is kept as the previous version"),
                      ("restore", "bring the previous version back")):
        sub.add_parser(cmd, help=text).add_argument("name")
    p = sub.add_parser("mark", help="set a key's colour: green, yellow or red", formatter_class=argparse.RawDescriptionHelpFormatter,
                       epilog=_MARK_HELP.format(rule=secret_services.RULE))
    p.add_argument("name", metavar="service")
    p.add_argument("colour", choices=("green", "yellow", "red"))
    p.add_argument("--why", required=True, help="one plain sentence: what happened, or what you looked at")
    p.add_argument("--who", default="", help="for red: who has read it, or where it got out to")
    p = sub.add_parser("apply", help="put a service's key where it is used, on the host; it restarts nothing")
    p.add_argument("name", metavar="service")
    p.add_argument("--dry-run", action="store_true", help="only print the paths")
    p.add_argument("--anyway", action="store_true", help="also a key the service refuses")
    p = sub.add_parser("scan", help="find a service's key, and the one before it, in folders; prints paths only")
    p.add_argument("name", metavar="service")
    p.add_argument("folder", nargs="+")
    p = sub.add_parser("fields", help="the names in a service's file, without the values")
    p.add_argument("name", metavar="service")
    args = list(sys.argv[1:] if argv is None else argv)
    command: list[str] = []
    if "--" in args:
        at = args.index("--")
        args, command = args[:at], args[at + 1:]
    a = ap.parse_args(args)
    store = SecretStore(folder())
    try:
        if a.cmd in ("list", "mark", "apply", "scan", "fields"):
            return secret_tools.main(a, store)
        if a.cmd == "use":
            if not command:
                ap.error("which command? alice-secret use <name> -- command")
            if a.env and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", a.env):
                ap.error("--env needs the name of a variable")
            return use(store.read(a.name), command, a.env)
        else:
            getattr(store, a.cmd)(a.name)
            print(f"{a.name}: {a.cmd}d")
    except SecretError as e:
        print(f"alice-secret: {e}", file=sys.stderr)
        return 2
    except OSError as e:
        where = " The folder is read-only here: do it on the host, or in the console." if e.errno == 30 else ""
        print(f"alice-secret: that didn't work ({type(e).__name__}).{where}", file=sys.stderr)
        return 2
    return 0
