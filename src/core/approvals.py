"""Asking the owner for a yes: one small request, one answer to exactly that (``docs/components/approvals.md``).

A request is a folder in ``/state/approvals`` (the same folder the console sees on the host)::

    <id>/request.json     written once, never changed; its sha256 is the request's digest
    <id>/files/01-name    copies of what he is shown, their hashes stand in request.json
    <id>/told.json        the console: a phone was told, or he has opened it
    <id>/answer.json      his answer, once: signed by the console, or noted by the daemon when it came by Signal
    <id>/closed.json      withdrawn, or another one took its place
    <id>/used             the yes was taken; there is no second time

What lies there can be written by any program of Alice's, so nothing there counts by itself. A yes counts
(:meth:`Box.take`) if the console has signed id, digest and answer with a key that is not in Alice's container, or if this
very process has heard it from him on Signal (:meth:`Box.heard`). The console's public key must be in a place this process can't
write to. Whatever is missing, broken, changed or late is a no.

Off unless ``speaking.approvals`` is true. Only the standard library, and ``cryptography`` to check an answer. The console doesn't
have this file on every host; its side is ``apps/alice-console/backend/approvals.py``, and a test holds the two together.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import logging
import os
import pathlib
import re
import secrets
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Optional, Sequence
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

FOLDER = pathlib.Path("/state/approvals")
KEY_FILE = pathlib.Path("~/.config/alice/approvals.pub")      # mounted read-only into her container
HOME = ZoneInfo("America/New_York")                          # as in the console's task_alerts.py
QUIET_FROM, QUIET_TO = 23, 8
#: How long after his answer a yes can still be taken.
USE_S = 3600.0
#: Settled requests are deleted after this.
KEEP_S = 7 * 86400.0
TITLE, DOES, WHY, TEXT, FILES, BYTES, OPEN = 80, 200, 200, 20_000, 10, 50 * 1024 * 1024, 30
MINUTES = (5, 10_080)
ID_RE = re.compile(r"[0-9]{8}-[0-9a-f]{16}")
KIND_RE = re.compile(r"[a-z][a-z0-9-]{0,39}")
APPROVE, DECLINE = "approve", "decline"
#: (payload, text, names of the files) -> (title, does): what the asking code says about them.
Words = Callable[[dict, str, list], tuple]


class Bad(ValueError):
    """It can't be asked like this; nothing was asked."""


@dataclass(frozen=True)
class Request:
    id: str
    digest: str
    kind: str
    title: str
    does: str
    text: str = ""
    why: str = ""
    files: tuple = ()                    #: {"id", "name", "bytes", "sha256"}
    payload: dict = field(default_factory=dict)
    for_: str = ""
    urgent: bool = False
    night: bool = False
    look_first: bool = True
    once: str = ""
    created: float = 0.0
    expires: float = 0.0


@dataclass(frozen=True)
class Yes:
    """What he said yes to. ``files`` are fresh copies in ``folder``, which is the taker's to delete."""

    id: str
    payload: dict
    text: str
    files: list
    folder: Optional[pathlib.Path]
    by: str
    via: str
    at: float

    def done(self) -> None:
        if self.folder is not None:
            shutil.rmtree(self.folder, ignore_errors=True)


def due(at: float, any_hour: bool) -> float:
    """``at``, or the end of the quiet hours it falls into: when he is told."""
    t = dt.datetime.fromtimestamp(at, HOME)
    if any_hour or QUIET_TO <= t.hour < QUIET_FROM:
        return at
    morning = t.replace(hour=QUIET_TO, minute=0, second=0, microsecond=0, fold=0)
    return (morning if t.hour < QUIET_TO else morning + dt.timedelta(days=1)).timestamp()


def signed_words(rid: str, digest: str, action: str, by: str, at: float) -> bytes:
    """What the console signs."""
    return "\n".join(("alice-approval-1", rid, digest, action, by, repr(float(at)))).encode()


def _line(name: str, value: Any, most: int, *, empty: bool = False) -> str:
    text = str(value or "").strip()
    if not text and not empty:
        raise Bad(f"{name} is missing")
    if len(text) > most:
        raise Bad(f"{name} is longer than {most} characters")
    if "\n" in text or any(ord(c) < 32 or 0x202A <= ord(c) <= 0x202E or 0x2066 <= ord(c) <= 0x2069 for c in text):
        raise Bad(f"{name} must be one line of plain text")
    if re.search(r"https?://|\bwww\.", text, re.I):
        raise Bad(f"{name} has a web address in it")
    return text


def _sha(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while part := fh.read(1 << 20):
            h.update(part)
    return h.hexdigest()


def _copy(src: pathlib.Path, dst: pathlib.Path, most: int = BYTES) -> tuple[str, int]:
    """Hash of what was written: reading twice could give two different files."""
    h, n = hashlib.sha256(), 0
    with open(src, "rb") as a, os.fdopen(os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as b:
        while part := a.read(1 << 20):
            n += len(part)
            if n > most:
                raise Bad(f"over {most // (1024 * 1024)} MB together")
            h.update(part)
            b.write(part)
    return h.hexdigest(), n


def _put(path: pathlib.Path, doc: dict, *, once: bool = False) -> bool:
    """In one step. ``once``: False if it is there already."""
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False)
    try:
        if not once:
            os.replace(tmp, path)
            return True
        os.link(tmp, path)
        return True
    except FileExistsError:
        return False
    finally:
        tmp.unlink(missing_ok=True)


def _get(path: pathlib.Path) -> dict:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


class Box:
    def __init__(self, folder: pathlib.Path = FOLDER, *, key: Optional[pathlib.Path] = None, enabled: Callable[[], bool] = lambda: True,
                 clock: Callable[[], float] = time.time, writable: Callable[[pathlib.Path], bool] = lambda p: os.access(p, os.W_OK)) -> None:
        """``key``: the console's public key. ``writable``: tests only."""
        self.folder, self.clock = pathlib.Path(folder), clock
        self._key_file, self._enabled, self._writable = (key or KEY_FILE).expanduser(), enabled, writable
        #: Answers this process has had from him on Signal: id -> (digest, action, by, at).
        self._heard: dict[str, tuple[str, str, str, float]] = {}
        self._told_why = ""

    # -- is it there at all ---------------------------------------------------

    @property
    def on(self) -> bool:
        why = ""
        if not self._enabled():
            return False
        if not self.folder.is_dir():
            why = f"{self.folder} isn't there"
        elif self._public() is None:
            why = "the console's public key can't be used"
        if why and why != self._told_why:
            log.error("approvals are switched on, but %s: nothing can be asked", why)
        self._told_why = why
        return not why

    def _public(self) -> Any:
        """The console's key, or None. Where a program of Alice's could put its own there, it is worth nothing."""
        try:
            if self._writable(self._key_file) or self._writable(self._key_file.parent):
                return None
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

            return Ed25519PublicKey.from_public_bytes(bytes.fromhex(self._key_file.read_text().strip()))
        except Exception:  # noqa: BLE001 — no key, no yes
            return None

    # -- asking ----------------------------------------------------------------

    def ask(self, *, kind: str, title: str, does: str, text: str = "", files: Sequence[Any] = (), payload: Optional[dict] = None,
            for_: str = "", why: str = "", minutes: float = 240, urgent: bool = False, night: bool = False, look_first: bool = True,
            once: str = "", replaces: Optional[str] = None) -> Request:
        """Puts it before him and returns at once. ``INTERFACE``: docs/components/approvals.md."""
        if not self.on:
            raise Bad("asking for a yes is switched off or not set up")
        if not KIND_RE.fullmatch(kind or ""):
            raise Bad("kind: a-z, 0-9 and dashes")
        if for_ and not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", for_):
            raise Bad("for_ is a person's id")
        if not MINUTES[0] <= minutes <= MINUTES[1]:
            raise Bad(f"minutes: {MINUTES[0]} to {MINUTES[1]}")
        text = str(text or "")
        if len(text) > TEXT:
            raise Bad(f"the text is longer than {TEXT} characters")
        if len(files) > FILES:
            raise Bad(f"at most {FILES} files")
        doc: dict[str, Any] = {"v": 1, "kind": kind, "title": _line("title", title, TITLE), "does": _line("does", does, DOES),
                               "why": _line("why", why, WHY, empty=True), "text": text, "payload": payload or {}, "for": for_,
                               "urgent": bool(urgent), "night": bool(night), "look_first": bool(look_first), "once": str(once)}
        with self._lock():
            waiting = [r for r in self.open_ones() if r.for_ == for_]
            if once and (same := next((r for r in waiting if (r.kind, r.once) == (kind, once)), None)):
                return same
            if len(waiting) >= OPEN:
                raise Bad(f"{OPEN} requests are waiting already")
            now = self.clock()
            start = due(now, urgent or night)
            rid = f"{dt.datetime.fromtimestamp(now, dt.timezone.utc):%Y%m%d}-{secrets.token_hex(8)}"
            tmp = self.folder / f".{rid}"
            (tmp / "files").mkdir(parents=True, mode=0o700)
            try:
                left, listed = BYTES, []
                for n, raw in enumerate(files, 1):
                    src = pathlib.Path(raw)
                    name = re.sub(r"[^\w .()+-]", "_", re.sub(r"^[0-9a-f]{32}-", "", src.name)).strip(". ")[-100:] or "file"
                    fid = f"{n:02d}-{name}"
                    try:
                        sha, size = _copy(src, tmp / "files" / fid, left)
                    except OSError as exc:
                        raise Bad(f"a file can't be read: {type(exc).__name__}") from None
                    if not size:
                        raise Bad(f"{name} is empty")
                    left -= size
                    listed.append({"id": fid, "name": name, "bytes": size, "sha256": sha})
                doc |= {"id": rid, "files": listed, "created": now, "expires": start + minutes * 60}
                _put(tmp / "request.json", doc)
                os.rename(tmp, self.folder / rid)
            except BaseException:
                shutil.rmtree(tmp, ignore_errors=True)
                raise
            if replaces:
                self.withdraw(replaces, replaced_by=rid)
        got = self.get(rid)
        assert got is not None
        return got

    def withdraw(self, rid: str, *, replaced_by: str = "") -> None:
        """No longer needed: it disappears everywhere."""
        if ID_RE.fullmatch(rid or "") and (self.folder / rid).is_dir():
            _put(self.folder / rid / "closed.json", {"at": self.clock(), "replaced_by": replaced_by}, once=True)

    # -- looking ------------------------------------------------------------------

    def get(self, rid: str) -> Optional[Request]:
        if not ID_RE.fullmatch(rid or ""):
            return None
        try:
            raw = (self.folder / rid / "request.json").read_bytes()
            d = json.loads(raw)
            if d["id"] != rid or d["v"] != 1:
                return None
            return Request(id=rid, digest=hashlib.sha256(raw).hexdigest(), kind=d["kind"], title=d["title"], does=d["does"], text=d["text"],
                           why=d["why"], files=tuple(d["files"]), payload=d["payload"], for_=d["for"], urgent=d["urgent"], night=d["night"],
                           look_first=d["look_first"], once=d["once"], created=float(d["created"]), expires=float(d["expires"]))
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def all(self) -> list[Request]:
        try:
            names = sorted(p.name for p in self.folder.iterdir() if ID_RE.fullmatch(p.name))
        except OSError:
            return []
        return sorted((r for n in names if (r := self.get(n))), key=lambda r: r.created)

    def open_ones(self) -> list[Request]:
        return [r for r in self.all() if self.state(r.id) == "open"]

    def state(self, rid: str) -> str:
        """For showing: "open", "approved", "declined", "expired", "withdrawn", "used", or "" if there is none."""
        r = self.get(rid)
        if r is None:
            return ""
        here = self.folder / rid
        if (here / "used").exists():
            return "used"
        if (a := self._answer(r)) is not None:
            return {APPROVE: "approved", DECLINE: "declined"}[a[0]]
        if (here / "closed.json").exists():
            return "withdrawn"
        return "expired" if self.clock() >= r.expires else "open"

    def told(self, rid: str) -> bool:
        """A phone of his has the notification, or he has opened the page. The console's word, good enough for not writing twice."""
        return ID_RE.fullmatch(rid or "") is not None and bool(_get(self.folder / rid / "told.json"))

    # -- the answer -----------------------------------------------------------------

    def _answer(self, r: Request) -> Optional[tuple[str, str, str, float]]:
        """(action, by, via, at) if it counts."""
        a = _get(self.folder / r.id / "answer.json")
        heard = self._heard.get(r.id)
        if heard is not None and heard[0] == r.digest:
            return heard[1], heard[2], "signal", heard[3]
        try:
            action, by, at = a["action"], a["by"], float(a["at"])
            if a["via"] == "signal":
                # Noted by a daemon that has been started anew since. It was his, or somebody wrote it: no yes either way.
                return DECLINE, by, "signal", at
            if a["digest"] != r.digest or a["id"] != r.id or a["for"] != r.for_ or action not in (APPROVE, DECLINE) or not r.created - 60 <= at <= r.expires:
                return None
            key = self._public()
            if key is None:
                return None
            key.verify(bytes.fromhex(a["sig"]), signed_words(r.id, r.digest, action, r.for_, at))
            return action, by, "app", at
        except Exception:  # noqa: BLE001 — also a signature that doesn't fit
            return None

    def heard(self, rid: str, digest: str, action: str, by: str) -> bool:
        """He has answered on Signal. Only for the code that reads his own chat there; False: it was settled already."""
        r = self.get(rid)
        if r is None or r.digest != digest or action not in (APPROVE, DECLINE) or self.state(rid) != "open":
            return False
        now = self.clock()
        if not _put(self.folder / rid / "answer.json", {"id": rid, "digest": digest, "action": action, "by": by, "for": r.for_, "via": "signal", "at": now}, once=True):
            if self._answer(r) is not None:
                return False
            _put(self.folder / rid / "answer.json", {"id": rid, "digest": digest, "action": action, "by": by, "for": r.for_, "via": "signal", "at": now})
        self._heard[rid] = (digest, action, by, now)
        return True

    def by_signal(self, rid: str) -> bool:
        return rid in self._heard

    def take(self, rid: str, *, kind: str, words: Optional[Words] = None) -> Optional[Yes]:
        """The yes, once; None if there is none. ``words``: what the asking code says about this payload. If he was shown other words,
        somebody else wrote the request and it isn't a yes to this."""
        r = self.get(rid)
        if r is None or r.kind != kind or not self._enabled():
            return None
        folder: Optional[pathlib.Path] = None
        with self._lock():
            if self.state(rid) != "approved":
                return None
            answer = self._answer(r)
            if answer is None or answer[0] != APPROVE or not 0 <= self.clock() - answer[3] + 60 <= USE_S + 60:
                return None
            if words is not None:
                try:
                    if tuple(words(r.payload, r.text, [f["name"] for f in r.files])) != (r.title, r.does):
                        raise ValueError("other words")
                except Exception as exc:  # noqa: BLE001
                    log.error("approval %s refused: what he was shown isn't what it would do (%s)", rid, type(exc).__name__)
                    return None
            files: list[str] = []
            try:
                if r.files:
                    folder = pathlib.Path(tempfile.mkdtemp(prefix="approved-"))
                for f in r.files:
                    if f["id"] != os.path.basename(f["id"]):
                        raise ValueError("a path")
                    (folder / f["id"][:2]).mkdir()      # type: ignore[operator]
                    to = folder / f["id"][:2] / os.path.basename(f["name"])      # type: ignore[operator]
                    if _copy(self.folder / rid / "files" / f["id"], to)[0] != f["sha256"]:
                        raise ValueError("another file")
                    files.append(str(to))
                os.close(os.open(self.folder / rid / "used", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
            except (OSError, ValueError, Bad) as exc:
                log.error("approval %s can't be used: %s", rid, type(exc).__name__)
                if folder is not None:
                    shutil.rmtree(folder, ignore_errors=True)
                return None
        return Yes(rid, r.payload, r.text, files, folder, answer[1], answer[2], answer[3])

    # -- housekeeping ----------------------------------------------------------------

    def sweep(self) -> None:
        """What is long over is deleted: it may quote something private."""
        for r in self.all():
            if self.clock() - r.expires > KEEP_S:
                shutil.rmtree(self.folder / r.id, ignore_errors=True)
                self._heard.pop(r.id, None)

    @contextlib.contextmanager
    def _lock(self) -> Iterator[None]:
        with open(self.folder / ".lock", "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            yield


def switched_on(mind: pathlib.Path) -> bool:
    try:
        return json.loads((mind / "config" / "alice.config.json").read_text(encoding="utf-8"))["speaking"]["approvals"] is True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def at(folder: pathlib.Path = FOLDER, mind: Optional[pathlib.Path] = None) -> Box:
    """The live one."""
    where = mind or pathlib.Path(os.environ.get("ALICE_MIND") or "~/alice-mind").expanduser()
    return Box(folder, enabled=lambda: switched_on(where))


__all__ = ["APPROVE", "Bad", "Box", "DECLINE", "Request", "Words", "Yes", "at", "due", "signed_words", "switched_on"]
