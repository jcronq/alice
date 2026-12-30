"""``speaking.media``: where films, series and books come from and go to.

Every value is held to a narrow form, because some of them become part of a command. What doesn't fit
switches its part off; nothing is guessed.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Optional

log = logging.getLogger(__name__)

_HOST = re.compile(r"(?:[A-Za-z0-9_][\w.-]*@)?[A-Za-z0-9][A-Za-z0-9.-]*")
_NAME = re.compile(r"[A-Za-z0-9][\w.-]*")
_PATH = re.compile(r"(?:/[\w-][\w.-]*)+")
#: Somebody's book comes into the chat, as a file.
CHAT = "chat"


@dataclass(frozen=True)
class Server:
    """Radarr or Sonarr."""

    container: str
    port: int
    folder: str
    profile: int


@dataclass(frozen=True)
class Books:
    container: str
    #: The library, as the container sees it.
    library: str
    #: Where books wait to be taken into the library: on the host, and as the container sees it.
    inbox: str
    inbox_there: str
    #: Where finished downloads land on the host.
    landing: str
    #: Person id -> their user in the library, whose reading address stands there, or :data:`CHAT`.
    readers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Settings:
    host: str
    films: Optional[Server] = None
    series: Optional[Server] = None
    books: Optional[Books] = None


def _text(form: re.Pattern[str], value: Any) -> str:
    if not isinstance(value, str) or not form.fullmatch(value):
        raise ValueError("a value is missing or has a form that isn't allowed")
    return value


def _number(value: Any) -> int:
    if type(value) is not int or not 0 < value < 65536:
        raise ValueError("a number is missing or out of range")
    return value


def _server(got: dict) -> Server:
    return Server(_text(_NAME, got.get("container")), _number(got.get("port")), _text(_PATH, got.get("folder")), _number(got.get("profile")))


def _books(got: dict) -> Books:
    readers = got.get("readers") or {}
    return Books(*(_text(_NAME if k == "container" else _PATH, got.get(k)) for k in ("container", "library", "inbox", "inbox_there", "landing")),
                 readers={who: user for who, user in readers.items() if isinstance(who, str) and isinstance(user, str) and _NAME.fullmatch(user)})


def read(speaking: Any) -> Optional[Settings]:
    """``None``: nothing is set up."""
    got = (speaking or {}).get("media")
    if not isinstance(got, dict) or not got:
        return None
    try:
        host = _text(_HOST, got.get("host"))
    except ValueError as exc:
        log.warning("speaking.media.host: %s; films and books are off", exc)
        return None
    parts: dict[str, Any] = {}
    for name, make in (("films", _server), ("series", _server), ("books", _books)):
        if isinstance(got.get(name), dict):
            try:
                parts[name] = make(got[name])
            except (ValueError, AttributeError) as exc:
                log.warning("speaking.media.%s: %s; that part is off", name, exc)
    return Settings(host, **parts) if parts else None
