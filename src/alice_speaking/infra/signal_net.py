"""Passwords and keys out of what signal-cli wrote down, before anybody reads it.

signal-cli writes every message it decrypts into its log, and the daemon gets its
messages by reading that log (:mod:`.signal_rpc`). So the net (:mod:`core.secret_net`)
sits in the reader: the line is overwritten in the log where it stands, attachments
in signal-cli's folder too, and the daemon gets the message as it is after that.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import pathlib
from typing import Any, Optional

from core import secret_net

log = logging.getLogger(__name__)

#: Where a person's words are, in signal-cli's ``JsonMessageEnvelope``. The rest is
#: ids, numbers and names.
_WORDS = frozenset({"message", "text", "caption", "title", "description", "url", "filename", "question"})
#: Set on an attachment that something was cut out of.
CUT = "secretRemoved"
#: signal-cli may save a long text as a file and not say so. It can't be older than
#: the message, give or take a clock that is wrong.
_EARLY_S = 600
#: What the daemon can do without, when the line needs room.
_SPARE = (
    "serverReceivedTimestamp", "serverDeliveredTimestamp", "sourceDevice", "isUnidentifiedSender",
    "expiresInSeconds", "isExpirationUpdate", "viewOnce", "hasProfileKey",
)


def screen(line: str, attachments: pathlib.Path) -> Optional[dict]:
    """The envelope without its secrets, or ``None`` when there are none. Files in
    ``attachments`` that belong to it are cleaned on the way."""
    if not line.startswith("{"):
        return None
    try:
        data = json.loads(line)
    except ValueError:
        return None  # nor can the reader make anything of it
    originals: list[str] = []
    listed: set[str] = set()
    found = _walk(data, attachments, originals, listed)
    if originals:
        sent = (data.get("envelope") or {}).get("timestamp")
        _unlisted(attachments, originals, listed, sent / 1000 - _EARLY_S if isinstance(sent, int) else 0)
    return data if found else None


def _walk(node: Any, folder: pathlib.Path, originals: list[str], listed: set[str]) -> bool:
    if isinstance(node, list):
        return any([_walk(x, folder, originals, listed) for x in node])
    if not isinstance(node, dict):
        return False
    found = False
    for key, value in node.items():
        if key == "attachments" and isinstance(value, list):
            found |= any([_attachment(a, folder, listed) for a in value if isinstance(a, dict)])
        if key in _WORDS and isinstance(value, str):
            text, spans = secret_net.cut(value)
            if spans:
                found = True
                originals.append(value)
                node[key] = text
                if key in ("message", "text"):
                    _shift(node, value, spans)
        else:
            found |= _walk(value, folder, originals, listed)
    return found


def _shift(node: dict, text: str, spans: list[tuple[int, int]]) -> None:
    """Mentions and styles say where they are in the text, in UTF-16 units."""

    def units(upto: int) -> int:
        return len(text[:upto].encode("utf-16-le", "surrogatepass")) // 2

    cuts = [(units(s), units(e)) for s, e in spans]
    for key in ("mentions", "textStyles"):
        kept = []
        for m in node.get(key) or []:
            start = m.get("start") if isinstance(m, dict) else None
            if not isinstance(start, int):
                kept.append(m)
            elif not any(s <= start < e for s, e in cuts):
                gone = sum(e - s - len(secret_net.MARK) for s, e in cuts if e <= start)
                kept.append({**m, "start": start - gone})
        if node.get(key):
            node[key] = kept


def _attachment(entry: dict, folder: pathlib.Path, listed: set[str]) -> bool:
    name = entry.get("id")
    if not isinstance(name, str) or name in ("", ".", "..") or pathlib.PurePath(name).name != name:
        return False
    listed.add(name)
    path = folder / name
    if not secret_net.clean_file(path):
        return False
    entry[CUT] = True
    with contextlib.suppress(OSError):
        entry["size"] = path.stat().st_size
    return True


def _unlisted(folder: pathlib.Path, originals: list[str], listed: set[str], since: float) -> None:
    """A file nobody mentions that holds one of these texts, or the beginning of it."""
    try:
        files = list(os.scandir(folder))
    except OSError:
        return
    for f in files:
        try:
            st = f.stat(follow_symlinks=False)
            if (
                f.name in listed or not f.is_file(follow_symlinks=False)
                or not 0 < st.st_size <= secret_net.MAX_FILE or st.st_mtime < since
            ):
                continue
            text = pathlib.Path(f.path).read_bytes().decode("utf-8").strip()
            if text and any(text in o or o.strip() in text for o in originals):
                clean, spans = secret_net.cut(text)
                if spans:
                    secret_net.overwrite(pathlib.Path(f.path), clean)
        except UnicodeDecodeError:
            continue
        except Exception as exc:  # noqa: BLE001
            log.error("secret net: a file of signal-cli's couldn't be cleaned: %s", type(exc).__name__)


def rewrite(path: pathlib.Path, at: int, old: bytes, data: dict) -> str:
    """Put ``data`` in the place of the line ``old``, which begins at byte ``at`` of
    the log, filled up with spaces so that everything after it stays where it is.
    signal-cli goes on appending meanwhile. Returns the line."""
    line = _dump(data)
    new = line.encode("utf-8", "replace")
    if len(new) > len(old) and isinstance(data.get("envelope"), dict):
        new = _dump(_without_spare(data)).encode("utf-8", "replace")
    try:
        with path.open("r+b") as f:
            f.seek(at)
            if f.read(len(old)) != old:
                raise OSError("the log has moved on")
            f.seek(at)
            f.write((new if len(new) <= len(old) else b"").ljust(len(old)))
            f.flush()
            os.fsync(f.fileno())
    except OSError as exc:
        log.error("secret net: a secret is left in signal-cli's log: %s", type(exc).__name__)
    return line


def _dump(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _without_spare(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _without_spare(v) for k, v in node.items() if k not in _SPARE}
    return [_without_spare(v) for v in node] if isinstance(node, list) else node


def lock(path: pathlib.Path) -> None:
    """Nobody but the user Alice runs as needs to read what signal-cli writes."""
    with contextlib.suppress(OSError):
        path.chmod(0o600)
