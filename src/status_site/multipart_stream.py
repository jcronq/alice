"""Streaming ``multipart/form-data`` parser for the status-site's chat uploads.

The status-site is stdlib-only (``cgi`` is gone in 3.13 and buffered
anyway), and phone videos are hundreds of MB, so file parts are written
straight to disk in fixed-size chunks — memory use stays at a couple of
chunks regardless of upload size. Text fields are kept in memory but
capped.

Usage::

    fields, files = parse(rfile, content_type, content_length, spool_dir,
                          max_file_bytes=..., max_files=...)

``files`` is a list of :class:`Upload` whose ``path`` lives under
``spool_dir``; the caller moves them into place (same filesystem →
``os.replace``) or calls :func:`cleanup`. On any error every spooled
file is removed before :class:`MultipartError` propagates.
"""

from __future__ import annotations

import os
import re
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

CHUNK = 256 * 1024
MAX_HEADER_BYTES = 16 * 1024
MAX_FIELD_BYTES = 64 * 1024
MAX_FIELDS = 32


class MultipartError(Exception):
    def __init__(self, code: int, msg: str):
        super().__init__(msg)
        self.code = code
        self.msg = msg


@dataclass
class Upload:
    field: str
    filename: str
    content_type: str
    path: Path
    size: int


def boundary_of(content_type: str) -> bytes:
    m = re.search(r'boundary="?([^";,]+)"?', content_type or "", re.I)
    if not m or not content_type.lower().startswith("multipart/form-data"):
        raise MultipartError(400, "bad multipart")
    return m.group(1).encode("latin-1")


def _disposition(headers: dict[str, str]) -> tuple[str, str | None]:
    cd = headers.get("content-disposition", "")
    name = re.search(r'(?:^|;)\s*name="([^"]*)"', cd)
    fname = re.search(r'(?:^|;)\s*filename="([^"]*)"', cd)
    if not name:
        raise MultipartError(400, "bad multipart")
    return name.group(1), (fname.group(1) if fname else None)


def cleanup(files: list[Upload]) -> None:
    for f in files:
        try:
            f.path.unlink()
        except OSError:
            pass


class _Reader:
    """Bounded buffered reader over ``rfile`` (exactly ``length`` bytes)."""

    def __init__(self, rfile: BinaryIO, length: int):
        self.rfile = rfile
        self.left = length
        self.buf = b""

    def fill(self) -> bool:
        if self.left <= 0:
            return False
        chunk = self.rfile.read(min(CHUNK, self.left))
        if not chunk:
            raise MultipartError(400, "upload truncated")
        self.left -= len(chunk)
        self.buf += chunk
        return True


def parse(
    rfile: BinaryIO,
    content_type: str,
    content_length: int,
    spool_dir: Path,
    *,
    max_file_bytes: int,
    max_files: int,
) -> tuple[dict[str, str], list[Upload]]:
    boundary = boundary_of(content_type)
    delim = b"\r\n--" + boundary
    r = _Reader(rfile, content_length)
    fields: dict[str, str] = {}
    files: list[Upload] = []
    spool_dir.mkdir(parents=True, exist_ok=True)
    try:
        # Preamble: the body starts with ``--boundary``. Prefix a CRLF so
        # the first delimiter matches the same pattern as the rest.
        r.buf = b"\r\n"
        while True:
            i = r.buf.find(delim)
            if i >= 0:
                r.buf = r.buf[i + len(delim):]
                break
            r.buf = r.buf[-len(delim):]
            if not r.fill():
                raise MultipartError(400, "bad multipart")
        while True:
            while len(r.buf) < 2:
                if not r.fill():
                    raise MultipartError(400, "bad multipart")
            if r.buf.startswith(b"--"):
                break  # closing delimiter
            if not r.buf.startswith(b"\r\n"):
                raise MultipartError(400, "bad multipart")
            r.buf = r.buf[2:]
            while b"\r\n\r\n" not in r.buf:
                if len(r.buf) > MAX_HEADER_BYTES or not r.fill():
                    raise MultipartError(400, "bad multipart")
            raw, r.buf = r.buf.split(b"\r\n\r\n", 1)
            headers: dict[str, str] = {}
            for line in raw.decode("utf-8", "replace").split("\r\n"):
                k, _, v = line.partition(":")
                headers[k.strip().lower()] = v.strip()
            name, filename = _disposition(headers)
            if filename is None:
                if len(fields) >= MAX_FIELDS:
                    raise MultipartError(400, "too many fields")
                value = _read_part(r, delim, None, MAX_FIELD_BYTES, "field")
                fields[name] = value.decode("utf-8", "replace")
                continue
            if len(files) >= max_files:
                raise MultipartError(413, f"at most {max_files} attachments")
            path = spool_dir / f".part-{os.getpid()}-{secrets.token_hex(6)}"
            up = Upload(
                field=name,
                filename=filename,
                content_type=headers.get("content-type", "").split(";")[0].strip(),
                path=path,
                size=0,
            )
            files.append(up)
            with open(path, "wb") as out:
                up.size = _read_part(r, delim, out, max_file_bytes, filename or "file")
        return fields, files
    except BaseException:
        cleanup(files)
        raise


def _read_part(
    r: _Reader, delim: bytes, out: BinaryIO | None, cap: int, label: str
) -> int | bytes:  # type: ignore[return]
    """Consume one part body up to (not including) ``delim``.

    Writes to ``out`` (returns byte count) or collects (returns bytes).
    Holds back ``len(delim)`` bytes so a delimiter split across reads is
    still found.
    """
    size = 0
    acc = bytearray()
    keep = len(delim)
    while True:
        i = r.buf.find(delim)
        if i >= 0:
            data, r.buf = r.buf[:i], r.buf[i + len(delim):]
        elif len(r.buf) > keep:
            data, r.buf = r.buf[:-keep], r.buf[-keep:]
        else:
            data = b""
        if data:
            size += len(data)
            if size > cap:
                if out is None:
                    raise MultipartError(400, "field too long")
                mb = cap // (1024 * 1024)
                raise MultipartError(413, f"{label} is over {mb} MB")
            if out is None:
                acc += data
            else:
                out.write(data)
        if i >= 0:
            return size if out is not None else bytes(acc)
        if not r.fill():
            raise MultipartError(400, "upload truncated")
