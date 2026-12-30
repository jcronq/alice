"""Secrets the owner sends by Signal: ``secret <name>`` and the value.

Signal is encrypted, but signal-cli writes what it decrypts into its log, and the
daemon reads it from there (:mod:`.infra.signal_rpc`). So the gate sits in that
reader. For a message of the owner's own, in his direct chat, that begins with
"secret", in this order:

1. the value goes into a locked file (:class:`SecretStore`);
2. an attachment it came in is deleted, and the line in signal-cli's log is
   overwritten where it stands, by one that holds a :class:`Receipt`;
3. only then does the rest of the daemon get the message: the receipt.

After a crash in between, the line is read again and the same happens once more.
When in doubt nothing is saved, but the text is cut out all the same: a sentence
that is lost can be written again, a password that got out can't be taken back.

Nothing in here may log, raise or return a value, or a name that wasn't accepted:
that could be the value, put in the wrong place. See ``docs/components/secrets.md``.
"""

from __future__ import annotations

import contextlib
import datetime
import json
import logging
import os
import pathlib
import re
import secrets
from dataclasses import asdict, dataclass
from typing import Any, Callable, Optional

from .pipeline.trace_redact import redact_text

log = logging.getLogger(__name__)

MAX_BYTES = 64 * 1024
#: Signal sends a long text as a file as well; signal-cli puts all of it in the message.
LONG_TEXT = "text/x-signal-plain"

_WORD = re.compile(r"\s*secret(?=[\s:=]|$)", re.I)
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,47}")
#: A long run without a separator is more likely the value than its name.
_NO_NAME = re.compile(r"[A-Za-z0-9]{24,}")
#: How a value of several lines may begin on the line of the name.
_OPENS = ("-----BEGIN", "{", "[")

#: Why nothing was saved: (to the owner, to Alice).
_WHY = {
    "no_name": ("It needs a name: \"secret github-token\", and the value on the next line.", "it had no name"),
    "bad_name": (
        "The name has to be one word of letters, digits, dots and dashes, and the value goes on the next line.",
        "the name can't be used",
    ),
    "no_value": ("There was only a name. Name and value have to be in the same message.", "it had no value"),
    "two_places": (
        "There was something after the name and on the next line too, so I couldn't tell which is the value.",
        "it wasn't clear which part was the value",
    ),
    "file": ("I can only take one small text file, with \"secret\" and the name as its caption.", "the file can't be used"),
    "failed": ("Something went wrong on the server.", "saving it failed; the daemon's log has the kind of error"),
}


class Refused(Exception):
    """Nothing is saved. Carries a key of ``_WHY`` and never any text."""


@dataclass
class Receipt:
    """What is left of the message: all that anybody but the gate gets to see."""

    #: ``new``, ``replaced``, ``same`` (as the one there), or a key of ``_WHY``.
    outcome: str
    name: str = ""
    chars: int = 0
    #: The value was several words on the line of the name: maybe just a sentence.
    sentence: bool = False
    #: A copy couldn't be removed.
    leftover: bool = False

    @property
    def saved(self) -> bool:
        return self.outcome in ("new", "replaced", "same")

    @classmethod
    def read(cls, raw: Any) -> Optional["Receipt"]:
        try:
            return cls(**raw) if isinstance(raw, dict) else None
        except TypeError:
            return None

    def for_owner(self) -> str:
        if self.saved:
            text = f"Saved as {self.name} ({self.chars} characters)"
            text += {
                "new": ".",
                "replaced": ". The one before it is kept as the previous version.",
                "same": ". It's the same as the one I had.",
            }[self.outcome]
            text += " Now delete the message on your phone."
            if self.sentence:
                text += " If that was just a sentence, begin it with another word and send it again."
        else:
            text = f"I haven't saved that, and I've cut it out on my side. {_WHY[self.outcome][0]}"
            text += " Delete the message on your phone and send it again."
        if self.leftover:
            text += " One copy is still on the server. I'll see to it."
        return text

    def for_alice(self, timestamp_ms: int) -> str:
        at = datetime.datetime.fromtimestamp(timestamp_ms / 1000).astimezone().strftime("%Y-%m-%d %H:%M")
        if self.saved:
            state = "same value as before" if self.outcome == "same" else self.outcome
            text = f"[Secret {self.name} received, {at}, {self.chars} characters, {state}.]"
        else:
            text = f"[A message beginning with \"secret\" came in, {at}. Nothing was saved: {_WHY[self.outcome][1]}.]"
        if self.leftover:
            text += (
                " [A copy is left in signal-cli's log or its attachments folder. It has to go, "
                "and nobody may open it to do that.]"
            )
        return text


class SecretStore:
    """One file per secret, readable only by the user Alice runs as.

    The version before the current one is kept in ``.previous``."""

    def __init__(self, folder: pathlib.Path) -> None:
        self.folder = pathlib.Path(folder)

    def put(self, name: str, value: bytes) -> str:
        """Save ``value``. Returns ``new``, ``replaced`` or ``same``."""
        previous = self.folder / ".previous"
        for d in (self.folder, previous):
            d.mkdir(mode=0o700, parents=True, exist_ok=True)
            d.chmod(0o700)
        for left in self.folder.glob(".incoming-*"):  # from a crash
            left.unlink(missing_ok=True)
        target = self.folder / name
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise OSError("not a plain file")
        there = target.exists()
        if there and target.read_bytes() == value:
            target.chmod(0o600)
            return "same"
        new = self.folder / f".incoming-{secrets.token_hex(8)}"
        try:
            fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(value)
                f.flush()
                os.fsync(f.fileno())
            if there:
                # A second name for the old file, so there's no moment without it.
                aside = previous / f".incoming-{secrets.token_hex(8)}"
                os.link(target, aside)
                aside.chmod(0o600)
                os.replace(aside, previous / name)
            os.replace(new, target)
        finally:
            new.unlink(missing_ok=True)
        for d in (previous, self.folder):
            fd = os.open(d, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        return "replaced" if there else "new"


def is_command(text: Any) -> bool:
    """Does it begin with the word, and go on after it?"""
    m = _WORD.match(text) if isinstance(text, str) else None
    return m is not None and bool(text[m.end():].strip())


def parse(text: str) -> tuple[str, str]:
    """``(name, value)`` of a message :func:`is_command` is true for. The value
    may be empty: then it should be in a file."""
    rest = text.replace("\r\n", "\n")
    rest = rest[_WORD.match(rest).end():].lstrip(":=")
    head, _, below = rest.partition("\n")
    name, _, beside = head.strip().partition(" ")
    name, beside, below = name.rstrip(":="), re.sub(r"^[:=]\s+", "", beside.strip()), below.strip()
    if not name:
        raise Refused("no_name")
    if not _NAME.fullmatch(name) or _NO_NAME.fullmatch(name) or redact_text(name) != name:
        raise Refused("bad_name")
    if beside and below:
        if not beside.startswith(_OPENS):
            raise Refused("two_places")
        return name, f"{beside}\n{below}"
    return name, beside or below


def _read_file(files: list) -> bytes:
    if len(files) != 1:
        raise Refused("file")
    path = files[0]
    if path is None or path.is_symlink() or not path.is_file():
        raise Refused("file")
    with path.open("rb") as f:
        data = f.read(MAX_BYTES + 1)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("file") from None
    if len(data) > MAX_BYTES or "\0" in text:
        raise Refused("file")
    if not text.strip():
        raise Refused("no_value")
    return data


def _delete(path: pathlib.Path) -> bool:
    """Overwrite and delete. False when a copy may be left."""
    try:
        if not path.is_symlink():
            with path.open("r+b") as f:
                f.write(b"\0" * path.stat().st_size)
                f.flush()
                os.fsync(f.fileno())
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        log.error("secret: an attachment couldn't be deleted: %s", type(exc).__name__)
        return False
    return True


@dataclass
class Screened:
    """What takes the place of a line of signal-cli's log."""

    data: dict
    #: The receipt as it stands in ``data``; ``None`` when only a quote was cut.
    receipt: Optional[dict]


def _message(envelope: dict) -> tuple[Optional[dict], bool]:
    """The message in an envelope, new or edited, and whether it came as a copy
    of what our own account sent from another device."""
    sent = (envelope.get("syncMessage") or {}).get("sentMessage")
    outer = sent if isinstance(sent, dict) else envelope
    edited = (outer.get("editMessage") or {}).get("dataMessage")
    if edited:
        return edited, outer is sent
    return (sent, True) if outer is sent else (envelope.get("dataMessage"), False)


class SecretGate:
    def __init__(
        self,
        store: SecretStore,
        *,
        is_owner: Callable[[str], bool],
        seen: Callable[[int], bool],
    ) -> None:
        """``is_owner``: is this Signal id the owner's? ``seen``: was the message
        with this timestamp dealt with before? Then it is only cut out: an old
        value read again must not replace a newer one."""
        self._store, self._is_owner, self._seen = store, is_owner, seen

    def screen(
        self,
        line: str,
        *,
        attachments_dir: pathlib.Path,
        note_to_self: Callable[[dict, dict], bool] = lambda _env, _sent: False,
    ) -> Optional[Screened]:
        """``None``: nothing for the gate, use the line as it is.

        ``note_to_self``: is this copy of a sent message the owner's own note to
        an account he shares with Alice?"""
        if "secret" not in line.lower() or not line.startswith("{"):
            return None
        try:
            data = json.loads(line)
            envelope = data.get("envelope") or {}
            message, synced = _message(envelope)
        except (ValueError, AttributeError):
            return None  # nor can the reader make anything of it
        if not isinstance(message, dict) or message.get("groupInfo") or message.get("groupV2"):
            return None
        text, quote = message.get("message"), message.get("quote")
        quoted = isinstance(quote, dict) and is_command(quote.get("text"))
        if not is_command(text) and not quoted:
            return None
        if synced and not note_to_self(envelope, envelope["syncMessage"]["sentMessage"]):
            return None
        source = envelope.get("source") or envelope.get("sourceNumber")
        try:
            owner = bool(source) and self._is_owner(str(source))
        except Exception as exc:  # noqa: BLE001 — not known: save nothing, but don't let it through
            log.error("secret: can't tell who sent it: %s", type(exc).__name__)
            owner = None
        if owner is False:
            return None
        if not is_command(text):
            quote["text"] = ""  # his own message from before; that one was dealt with
            return Screened(data, None)

        files = [
            (a.get("contentType"), self._path(attachments_dir, a.get("id")))
            for a in message.get("attachments") or []
            if isinstance(a, dict)
        ]
        receipt = self._take(text, files, envelope.get("timestamp")) if owner else Receipt("failed")
        for _, path in files:
            if path is not None and not _delete(path):
                receipt.leftover = True
        kept = {"timestamp": envelope.get("timestamp"), "secret": asdict(receipt)}
        clean = {k: envelope.get(k) for k in ("source", "sourceNumber", "sourceUuid", "timestamp")}
        if synced:
            sent = envelope["syncMessage"]["sentMessage"]
            kept |= {k: sent.get(k) for k in ("destination", "destinationNumber", "destinationUuid")}
            clean["syncMessage"] = {"sentMessage": kept}
        else:
            clean["dataMessage"] = kept
        return Screened({"envelope": clean}, kept["secret"])

    @staticmethod
    def _path(folder: pathlib.Path, name: Any) -> Optional[pathlib.Path]:
        ok = isinstance(name, str) and name not in ("", ".", "..") and pathlib.PurePath(name).name == name
        return folder / name if ok else None

    def _take(self, text: str, files: list, timestamp: Any) -> Receipt:
        try:
            name, value = parse(text)
            files = [path for kind, path in files if kind != LONG_TEXT]
            if value and files:
                raise Refused("file")
            if files:
                data = _read_file(files)
                chars = len(data.decode("utf-8"))
            elif value:
                # Programs that read keys want the last line to end.
                data, chars = (value + "\n" * ("\n" in value)).encode("utf-8"), len(value)
            else:
                raise Refused("no_value")
            if len(data) > MAX_BYTES:
                raise Refused("file")
            again = isinstance(timestamp, int) and self._seen(timestamp)
            outcome = "same" if again else self._store.put(name, data)
        except Refused as why:
            log.info("secret: not saved (%s)", why)
            return Receipt(str(why))
        except Exception as exc:  # noqa: BLE001 — cut it out whatever happens, and say no more than this
            log.error("secret: not saved: %s", type(exc).__name__)
            return Receipt("failed")
        log.info("secret: saved %s (%s)", name, outcome)
        return Receipt(outcome, name, chars, sentence=not files and "\n" not in text.strip() and " " in value)


def blank_line(path: pathlib.Path, at: int, old: bytes, new: bytes) -> bool:
    """Overwrite the line ``old``, which begins at byte ``at``, with ``new``, filled
    up with spaces so that everything after it stays where it is. signal-cli goes
    on appending meanwhile. False when a copy may be left."""
    try:
        with path.open("r+b") as f:
            f.seek(at)
            if f.read(len(old)) != old:
                raise OSError("the log has moved on")
            f.seek(at)
            f.write((new if len(new) <= len(old) else b"").ljust(len(old)))
            f.flush()
            os.fsync(f.fileno())
        return True
    except OSError as exc:
        log.error("secret: signal-cli's log couldn't be cleaned: %s", type(exc).__name__)
        return False


def lock_log(path: pathlib.Path) -> None:
    """Nobody but the user Alice runs as needs to read what signal-cli writes."""
    with contextlib.suppress(OSError):
        path.chmod(0o600)
