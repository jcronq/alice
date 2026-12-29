"""The socket the apps come to, and who may.

Alice's daemon writes ``policy.json`` from her settings: where the socket is, who may, which
numbers there are. No file, a broken one, or no socket in it means there is none. The socket
stands alone in a folder that only this user can open (made here with mode 700; one that others
can open is refused), and whoever connects has to be this user.

One conversation at a time. JSON lines, docs/components/text_talk.md. What comes in is never
sent back or logged, neither in an error nor when something breaks: an app gets a code from a
fixed list, and the log the same code.
"""
from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import logging
import os
import re
import socket
import stat
import struct
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .talk import Deps, Talk

log = logging.getLogger("alice-console.text")

POLICY_EVERY_S = 5.0
LINE = 1 << 16               # bytes
MAX_SAID = 4000              # characters
MAX_ASIDE = 300
MAX_PLACE = 160
MAX_WAITING = 1 << 20        # bytes the app hasn't read: it has stopped reading
_CONVERSATION = re.compile(r"[A-Za-z0-9_-]{1,64}")
_FIELDS = {"open": {"person", "conversation", "place"}, "said": {"id", "text"}, "numbers": {"numbers"},
           "aside": {"text"}, "end": set()}


@dataclass(frozen=True)
class Policy:
    socket: Path
    people: dict[str, str]                     # id → name
    quick: str = ""
    numbers: dict[str, int] = field(default_factory=dict)


def read_policy(path: Path) -> Policy | None:
    """``None``: there are no text conversations."""
    try:
        d = json.loads(path.read_text())
        if not d.get("socket"):
            return None
        where = Path(str(d["socket"])).expanduser()
        if not where.is_absolute():
            raise ValueError
        return Policy(where, {str(p["id"]): str(p["name"]) for p in d["people"]}, str(d.get("quick") or ""),
                      {str(n): int(step) for n, step in (d.get("numbers") or {}).items()})
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError) as e:
        log.warning("text: policy.json can't be used (%s), so there are no text conversations", type(e).__name__)
        return None


def own_folder(path: Path) -> bool:
    """Is that a folder only this user can open? It is made if it isn't there."""
    with contextlib.suppress(FileExistsError):
        path.mkdir(mode=0o700)
    st = os.lstat(path)
    return stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077


def same_user(w: asyncio.StreamWriter) -> bool:
    try:
        raw = w.get_extra_info("socket").getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        return struct.unpack("3i", raw)[1] == os.getuid()
    except (OSError, AttributeError, struct.error):
        return False


class Refused(Exception):
    """Not like that. ``args[0]``: the code the app gets."""


def _words(m: dict[str, Any], key: str, most: int) -> str:
    text = m.get(key)
    if not isinstance(text, str) or not text.strip():
        raise Refused("bad_message")
    if len(text) > most:
        raise Refused("too_long")
    try:
        text.encode()
    except UnicodeEncodeError:                 # half an emoji: nobody could pass that on
        raise Refused("bad_message") from None
    return text.strip()


class Door:
    """``folder``: shared with Alice's daemon (``policy.json``, ``talk.sock``)."""

    def __init__(self, folder: Path, deps: Deps) -> None:
        self._folder, self._deps = folder, deps
        self._policy: Policy | None = None
        self._server: asyncio.AbstractServer | None = None
        self._where: Path | None = None
        self._file: tuple[int, ...] | None = None
        self._lock: int | None = None
        self._said = ""                        # the trouble that is in the log already
        self.talk: Talk | None = None

    async def run(self) -> None:
        """Follow the policy file until cancelled."""
        try:
            while True:
                self._policy = p = read_policy(self._folder / "policy.json")
                if self.talk is not None and (p is None or self.talk.person not in p.people):
                    self.talk.over("switched_off" if p is None else "not_allowed")
                if p is None or p.socket != self._where:
                    self._shut()
                if p is not None and not self._stands():
                    await self._open(p.socket)
                await asyncio.sleep(POLICY_EVERY_S)
        finally:
            if self.talk is not None:
                self.talk.leave()
            self._shut()
            if self._lock is not None:
                os.close(self._lock)

    # ── the socket ──

    @staticmethod
    def _id(path: Path | None) -> tuple[int, ...] | None:
        try:
            st = os.lstat(path) if path is not None else None
            return (st.st_dev, st.st_ino, st.st_mtime_ns) if st is not None else None
        except OSError:
            return None

    def _stands(self) -> bool:
        return self._server is not None and self._id(self._where) == self._file

    def _trouble(self, what: str) -> None:
        if what != self._said:
            log.warning("text: %s, so there are no text conversations", what)
        self._said = what

    def _claim(self) -> bool:
        """No other console attends to this folder."""
        if self._lock is None:
            fd = os.open(self._folder / "console.lock", os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(fd)
                return False
            self._lock = fd
        return True

    async def _open(self, path: Path) -> None:
        self._shut()
        try:
            if not self._claim():
                return self._trouble("another console has the socket")
            if not own_folder(path.parent):
                return self._trouble("the socket's folder isn't this user's alone (mode 700)")
            with contextlib.suppress(FileNotFoundError):
                if not stat.S_ISSOCK(os.lstat(path).st_mode):
                    return self._trouble("something else is where the socket should be")
                path.unlink()
            # From 3.13 on asyncio deletes the file itself, going by its number only.
            how = {"cleanup_socket": False} if sys.version_info >= (3, 13) else {}
            try:
                self._server = await asyncio.start_unix_server(self._serve, str(path), limit=LINE, **how)
            except asyncio.CancelledError:     # the console stops at this very moment
                path.unlink(missing_ok=True)
                raise
            os.chmod(path, 0o600)
        except OSError as e:                   # the next look tries again
            self._shut()
            return self._trouble(f"no socket ({type(e).__name__})")
        self._where, self._file, self._said = path, self._id(path), ""
        log.info("text: the socket is there")

    def _shut(self) -> None:
        if self._server is not None:
            self._server.close()
            if self._file is not None and self._id(self._where) == self._file:       # another's stays
                self._where.unlink(missing_ok=True)
        self._server = self._where = self._file = None

    # ── an app ──

    async def _serve(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        mine: list[Talk] = []

        def out(**msg: Any) -> None:
            if w.is_closing():
                return
            w.write(json.dumps(msg, ensure_ascii=False).encode() + b"\n")
            if w.transport.get_write_buffer_size() > MAX_WAITING:
                w.transport.abort()

        def error(code: str) -> None:
            log.info("text: refused: %s", code)
            out(op="error", code=code)

        try:
            if not same_user(w):
                log.warning("text: turned away another user")
                return
            last = 0
            while True:
                try:
                    line = await r.readline()
                except ValueError:             # longer than any line may be; what follows can't be told apart
                    error("too_long")
                    return
                if not line or (mine and mine[0].ended):
                    return
                try:
                    m = self._read(line)
                    if m["op"] == "open":
                        if mine:
                            raise Refused("already_open")
                        await self._begin(m, out, mine, w)
                    elif not mine:
                        raise Refused("not_open")
                    elif m["op"] == "said":
                        number, text = m.get("id"), _words(m, "text", MAX_SAID)
                        if type(number) is not int or not last < number < 1 << 53:
                            raise Refused("bad_id")
                        last = number
                        mine[0].said(number, text)
                    elif m["op"] == "numbers":
                        if not mine[0].numbers.take(m.get("numbers")):
                            raise Refused("bad_numbers")
                    elif m["op"] == "aside":
                        mine[0].aside(" ".join(_words(m, "text", MAX_ASIDE).split()))
                    else:
                        mine[0].over("ended")
                        return
                except Refused as e:
                    error(e.args[0])
                    if not mine and e.args[0] in ("busy", "not_allowed", "unavailable"):
                        return
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        except Exception as e:  # noqa: BLE001 — its text may have words in it
            log.warning("text: %s", type(e).__name__)
        finally:
            if mine:
                mine[0].over("ended")
                if self.talk is mine[0]:
                    self.talk = None
            w.close()

    @staticmethod
    def _read(line: bytes) -> dict[str, Any]:
        try:
            m = json.loads(line)
        except (ValueError, RecursionError):
            raise Refused("bad_line") from None
        if not isinstance(m, dict) or not isinstance(m.get("op"), str):
            raise Refused("bad_line")
        if m["op"] not in _FIELDS:
            raise Refused("unknown_op")
        if set(m) - {"op"} - _FIELDS[m["op"]]:
            raise Refused("bad_message")
        return m

    async def _begin(self, m: dict[str, Any], out: Any, mine: list[Talk], w: asyncio.StreamWriter) -> None:
        person, conversation = m.get("person"), m.get("conversation")
        if not isinstance(person, str) or not isinstance(conversation, str) or not _CONVERSATION.fullmatch(conversation):
            raise Refused("bad_message")
        place = " ".join(_words(m, "place", MAX_PLACE).split()) if m.get("place") else ""
        p = self._policy
        if p is None or person not in p.people:
            raise Refused("not_allowed")
        if self.talk is not None and not self.talk.ended:
            raise Refused("busy")
        talk = self.talk = Talk(person, p.people[person], conversation, place, model=p.quick, steps=p.numbers,
                                socket=self._folder / "talk.sock", deps=self._deps, out=out, over=w.close)
        try:
            why = await talk.open()
        except BaseException:
            talk.leave(begun=False)
            self.talk = None
            raise
        if why:
            talk.leave(begun=False)
            self.talk = None
            raise Refused(why)
        mine.append(talk)
        out(op="opened")
