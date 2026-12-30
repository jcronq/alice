"""What was said in private, word for word, for the one whose call it was, and nobody else.

In the chat log, in the messages to Alice and in every log stands :data:`.private.SAID` for what
the two said while a call was private: those are read by other parts of her, backed up, and
served to more than one person. The real words are here, on this machine only, in a folder that
no one but this user can open (``ALICE_CONSOLE_PRIVATE_DIR`` in the systemd unit, outside the
mind and outside what her container can see): one folder per person, one file per call. Two ways
lead out of it:

* the console puts them back in place for a request of the signed-in person whose call it was
  (:meth:`Kept.fill`);
* Alice's daemon gets those of a message she hasn't answered yet, and of a call whose minutes
  aren't written yet, over ``bridge.sock`` (:meth:`Kept.owed`, :meth:`Kept.of_calls`). Once she is
  done, or after :data:`OWED_S`, it gets nothing any more.

Whoever has ``keep_audio`` on has what they said in private a second time, beside its sound
(:mod:`..kept_audio`). Deleting a call here deletes it there as well.

If the folder can't be used, calls go on as ever, the words for her turns are kept in memory, and
the chat shows the marker. Nothing here ever logs a word, a length, or whose it was.
"""
from __future__ import annotations

import json
import logging
import os
import re
import stat
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from .private import SAID

log = logging.getLogger("alice-console.calls")

#: So long Alice may still ask for the words of a call (minutes can wait for twelve hours).
OWED_S = 13 * 3600.0
IN_MEMORY = 200              # messages she hasn't heard yet, if the folder can't be used
QUOTE = 140                  # as chat-helpers.js REPLY_PREVIEW_CHARS cuts a quoted message
_PERSON = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_CALL = re.compile(r"[a-z]{1,12}-[0-9a-f]{8,40}")


@dataclass
class _File:
    """One call, as it is on disk."""

    began: float = 0.0
    last: float = 0.0
    words: dict[str, str] = field(default_factory=dict)
    owed: dict[str, dict[str, Any]] = field(default_factory=dict)
    done: bool = False                         # its minutes are written, or never will be


def _flat(text: str) -> str:
    return " ".join(str(text).split())


class Kept:
    def __init__(self, folder: "Path | None", *, never_in: Iterable[Path] = (),
                 clean: Callable[[Any], Any] = lambda x: x) -> None:
        """``clean``: takes passwords and keys out of what people say (core/secret_net.py), as the status site
        does with every other message before it is written down."""
        self._folder, self._never_in, self._clean = folder, tuple(never_in), clean
        self._files: dict[Path, tuple[tuple[int, int], _File]] = {}
        self._memory: OrderedDict[tuple[str, str], tuple[float, dict[str, Any]]] = OrderedDict()
        self._trouble = ""                     # what is in the log already

    # ── the folder ──

    def _complain(self, what: str) -> None:
        if what != self._trouble:
            log.warning("calls: the words of private calls can't be kept (%s); the chat shows a marker instead", what)
        self._trouble = what

    def _own(self, path: Path) -> None:
        """Make sure that this is a folder only this user can open."""
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            pass
        st = os.lstat(path)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            raise PermissionError("not this user's folder")
        if st.st_mode & 0o077:
            os.chmod(path, 0o700)

    def _of(self, person: str, *, make: bool = False) -> "Path | None":
        """That person's folder; ``None`` if there is none, or it can't be used."""
        if self._folder is None or not _PERSON.fullmatch(person):
            return None
        try:
            real = self._folder.resolve()
            if any(real.is_relative_to(x.resolve()) for x in self._never_in):
                self._complain("the folder is inside the mind, which is backed up and read by others")
                return None
            if make:
                self._folder.parent.mkdir(parents=True, exist_ok=True)
            elif not (self._folder / person).is_dir():
                return None
            self._own(self._folder)
            self._own(self._folder / person)
        except OSError as e:
            self._complain(type(e).__name__)
            return None
        return self._folder / person

    def _append(self, person: str, call: str, row: dict[str, Any]) -> bool:
        folder = self._of(person, make=True)
        if folder is None or not _CALL.fullmatch(call):
            return False
        path = folder / f"{call}.jsonl"
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as fh:
                # On a line of its own, even if the one before broke off.
                fh.write(b"\n" + json.dumps({"at": time.time(), **row}, ensure_ascii=False).encode() + b"\n")
        except (OSError, ValueError) as e:
            self._complain(type(e).__name__)
            return False
        self._trouble = ""
        return True

    def _read(self, path: Path) -> _File:
        st = path.stat()
        sig = (st.st_mtime_ns, st.st_size)
        if (hit := self._files.get(path)) is not None and hit[0] == sig:
            return hit[1]
        f = _File()
        for line in path.read_bytes().split(b"\n"):
            try:
                row = json.loads(line)
                at = float(row["at"])
            except (ValueError, KeyError, TypeError):
                continue
            if "id" in row or "for" in row:
                f.began, f.last = f.began or at, max(f.last, at)
            if "id" in row:
                f.words[str(row["id"])] = str(row.get("text") or "")
            elif "for" in row and isinstance(row.get("real"), dict):
                f.owed[str(row["for"])] = row["real"]
            elif "told" in row:
                f.owed.pop(str(row["told"]), None)
            elif "done" in row:
                f.done = True
        self._files[path] = (sig, f)
        return f

    def _all(self, person: str) -> dict[str, _File]:
        """Every call of theirs."""
        folder, out = self._of(person), {}
        if folder is None:
            return out
        try:
            paths = sorted(folder.glob("*.jsonl"))
        except OSError as e:
            self._complain(type(e).__name__)
            return out
        for path in paths:
            try:
                if _CALL.fullmatch(path.stem) and not path.is_symlink():
                    out[path.stem] = self._read(path)
            except OSError as e:
                self._complain(type(e).__name__)
        return out

    # ── during a call ──

    def call(self, person: str, call: str) -> "Words":
        return Words(self, person, call)

    def put(self, person: str, call: str, key: str, text: str, by: str, *, at: "float | None" = None) -> None:
        """What stands as the marker in the chat row whose ``id`` or ``client_id`` is ``key``."""
        if by == "them":
            text = self._clean(text)
        if key and text.strip():
            self._append(person, call, {"id": key, "by": by, "text": text.strip(), **({"at": at} if at else {})})

    def owe(self, person: str, call: str, key: str, real: dict[str, Any]) -> None:
        """Alice has to hear this when her turn on the message ``key`` begins."""
        real = self._clean(real)
        if not self._append(person, call, {"for": key, "real": real}):
            self._memory[person, key] = time.time(), real
            while len(self._memory) > IN_MEMORY:
                self._memory.popitem(last=False)

    # ── for Alice's daemon ──

    def owed(self, person: str, key: str) -> "dict[str, Any] | None":
        """The words of a message she hasn't dealt with yet."""
        at, real = self._memory.get((person, key), (0.0, None))
        if real is not None and time.time() - at < OWED_S:
            return real
        return next((f.owed[key] for f in self._all(person).values()
                     if key in f.owed and time.time() - f.last < OWED_S), None)

    def told(self, person: str, key: str) -> None:
        self._memory.pop((person, key), None)
        for call, f in self._all(person).items():
            if key in f.owed:
                self._append(person, call, {"told": key})

    def of_calls(self, person: str, calls: Iterable[str]) -> dict[str, str]:
        """All that was said on these calls, for the minutes."""
        files, out = self._all(person), {}
        for call in calls:
            f = files.get(str(call))
            if f is not None and not f.done and time.time() - f.last < OWED_S:
                out |= f.words
        return out

    def done(self, person: str, calls: Iterable[str]) -> None:
        """The minutes of these calls are written."""
        files = self._all(person)
        for call in calls:
            if str(call) in files and not files[str(call)].done:
                self._append(person, str(call), {"done": True})

    def call_of(self, person: str, key: str) -> str:
        """On which call was that said?"""
        return next((c for c, f in self._all(person).items() if key and (key in f.words or key in f.owed)), "")

    # ── for the person whose calls they are ──

    def fill(self, person: str, rows: Iterable[Any]) -> bool:
        """Put their words back into their own chat rows, in place. ``True`` if there were any."""
        rows = [r for r in rows if isinstance(r, dict)]
        if not any(SAID in (r.get("text"), r.get("reply_quote")) for r in rows):
            return False
        words = {key: (text, call) for call, f in self._all(person).items() for key, text in f.words.items()}
        quotes: dict[str, str] = {}
        for r in rows:
            if r.get("text") != SAID:
                continue
            hit = words.get(str(r.get("id") or "")) or words.get(str(r.get("client_id") or ""))
            r["private"] = True
            if hit:
                r["text"], r["private_call"] = hit
                quotes[str(r.get("at"))] = hit[0]
        for r in rows:
            if r.get("reply_quote") == SAID and (text := quotes.get(str(r.get("reply_to")))):
                flat = _flat(text)
                r["reply_quote"] = flat if len(flat) <= QUOTE else flat[:QUOTE - 1].rstrip() + "…"
        return bool(quotes)

    def holds(self, person: str, key: str) -> bool:
        """Is that message one of theirs from a private time?"""
        return bool(self.call_of(person, key))

    def quoted(self, person: str, quote: str) -> bool:
        """Is that the beginning of one, as a reply quotes it?"""
        flat = _flat(quote).removesuffix("…").rstrip()
        return bool(flat) and any(_flat(w).startswith(flat) for f in self._all(person).values() for w in f.words.values())

    def calls(self, person: str) -> list[dict[str, Any]]:
        """What there is to delete, the newest first. When and how much, no words."""
        files = sorted(self._all(person).items(), key=lambda x: -x[1].began)
        return [{"id": c, "began": round(f.began), "ended": round(f.last), "messages": len(f.words)}
                for c, f in files if f.words or f.owed]

    def forget(self, person: str, key: str) -> None:
        """This one message."""
        call, folder = self.call_of(person, key), self._of(person)
        if not call or folder is None:
            return
        path, tmp = folder / f"{call}.jsonl", folder / f".{call}.tmp"
        try:
            keep = []
            for line in path.read_bytes().split(b"\n"):
                try:
                    if key in ((row := json.loads(line)).get("id"), row.get("for")):
                        continue
                except (ValueError, AttributeError):
                    continue
                keep.append(line)
            with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), "wb") as fh:
                fh.write(b"\n".join(keep) + b"\n")
            os.replace(tmp, path)
        except OSError as e:
            self._complain(type(e).__name__)

    def delete(self, person: str, call: "str | None" = None) -> bool:
        """The words of one call, or of all. ``False``: something of it is still there."""
        if call is None or not _CALL.fullmatch(call):
            for key in [k for k in self._memory if k[0] == person]:
                del self._memory[key]
        folder = self._of(person)
        if folder is None:
            return not (self._folder is not None and _PERSON.fullmatch(person) and (self._folder / person).exists())
        if call is not None and not _CALL.fullmatch(call):
            return True
        ok = True
        for path in [folder / f"{call}.jsonl"] if call is not None else list(folder.glob("*.jsonl")):
            self._files.pop(path, None)
            try:
                path.unlink(missing_ok=True)
            except OSError as e:
                ok = False
                self._complain(type(e).__name__)
        return ok


@dataclass(frozen=True)
class Words:
    """Those of one call."""

    kept: Kept
    person: str
    id: str

    def put(self, key: str, text: str, by: str) -> None:
        self.kept.put(self.person, self.id, key, text, by)

    def owe(self, key: str, real: dict[str, Any]) -> None:
        self.kept.owe(self.person, self.id, key, real)
