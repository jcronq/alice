"""Which subject agents there are, and what can be asked of each.

``speaking.subject_agents: true`` in ``alice.config.json`` switches all of it on. The agents stand in
``config/subject-agents.yaml`` in the mind (``templates/mind-scaffold/config/subject-agents.yaml.example``).
"""

from __future__ import annotations

import json
import pathlib
import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

import yaml

from core.note_fields import checked_ring, rings

FILE = "subject-agents.yaml"
#: In the container this outlives a new image. Never inside the mind: there it would be read and tidied as hers.
BASE = pathlib.Path("/state/subjects")

_NAME = re.compile(r"[a-z][a-z0-9-]{0,30}")
_PERMISSION = re.compile(r"[a-z][a-z0-9-]*\.[a-z][a-z0-9-]*")


class SettingsError(ValueError):
    """The file can't be used as it stands. Says where."""


@dataclass(frozen=True)
class Kind:
    """One thing that can be asked for."""

    name: str
    #: The permission the person who asks must have.
    needs: str
    about: str = ""
    #: Which files of the subject a request like this may change (``*`` also crosses folders). None: nothing.
    changes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Subject:
    name: str
    title: str
    #: How far out what she writes may go. A single note can be tighter.
    ring: str
    kinds: Mapping[str, Kind]
    folder: pathlib.Path
    #: Where the thing itself lives, if it is a repository. Empty: she has only her notes.
    repo: str = ""
    branch: str = "main"
    #: No request changes these, whoever asks.
    never: tuple[str, ...] = (".github/*",)
    #: "": the model the household's Alice uses.
    model: str = ""
    #: Turns a day on her own account, when nobody wants anything.
    own_turns_per_day: int = 0
    #: Above this many tokens of context she writes down what she needs and begins a new session.
    session_tokens: int = 150_000
    max_minutes: int = 120
    #: TCP ports she can connect to. 443 is the web; everything of the house is on others.
    ports: tuple[int, ...] = (443,)

    @property
    def may_at_all(self) -> frozenset[str]:
        return frozenset(k.needs for k in self.kinds.values())

    @property
    def box(self) -> pathlib.Path:
        """What she can open."""
        return self.folder / "box"

    @property
    def vault(self) -> pathlib.Path:
        return self.box / "vault"

    @property
    def kept(self) -> pathlib.Path:
        """What is about her and not in her reach: requests, keys, the log."""
        return self.folder / "kept"

    @property
    def socket(self) -> pathlib.Path:
        return self.kept / "a2a.sock"


@dataclass(frozen=True)
class Settings:
    on: bool = False
    subjects: Mapping[str, Subject] = field(default_factory=dict)


def switched_on(speaking: Any) -> bool:
    """Only a plain ``true``."""
    return isinstance(speaking, Mapping) and speaking.get("subject_agents") is True


def _only(where: str, body: Any, known: tuple[str, ...]) -> Mapping[str, Any]:
    if not isinstance(body, Mapping):
        raise SettingsError(f"{where} has to be a mapping")
    if odd := [str(k) for k in body if k not in known]:
        raise SettingsError(f"{where}: nothing is called {', '.join(odd)}")
    return body


def _words(where: str, raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, list) or not all(isinstance(x, str) and x for x in raw):
        raise SettingsError(f"{where} has to be a list of words")
    return tuple(raw)


def _number(where: str, raw: Any, low: int, high: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or not low <= raw <= high:
        raise SettingsError(f"{where} has to be a number from {low} to {high}")
    return raw


def _subject(name: str, body: Any, base: pathlib.Path) -> Subject:
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise SettingsError(f"{name!r}: a name has small letters, digits and hyphens")
    body = _only(name, body, ("title", "ring", "can", "repo", "branch", "never", "model", "own_turns_per_day",
                              "session_tokens", "max_minutes", "ports"))
    ring = checked_ring(body.get("ring"))
    if not ring or ring == rings()[0].name:
        raise SettingsError(f"{name}: ring has to be one of {', '.join(r.name for r in rings()[1:])}")
    kinds = {}
    for kind, what in _only(f"{name}.can", body.get("can"), tuple(body.get("can") or ())).items():
        what = _only(f"{name}.can.{kind}", what, ("needs", "about", "changes"))
        needs = what.get("needs")
        if not isinstance(needs, str) or not _PERMISSION.fullmatch(needs):
            raise SettingsError(f"{name}.can.{kind}: needs has to be a permission like {name}.look")
        kinds[str(kind)] = Kind(str(kind), needs, str(what.get("about") or ""),
                                _words(f"{name}.can.{kind}.changes", what.get("changes") or []))
    if not kinds:
        raise SettingsError(f"{name}: nothing can be asked of it")
    more: dict[str, Any] = {}
    if "never" in body:
        more["never"] = _words(f"{name}.never", body["never"])
    for key, low, high in (("own_turns_per_day", 0, 48), ("session_tokens", 20_000, 1_000_000), ("max_minutes", 1, 600)):
        if key in body:
            more[key] = _number(f"{name}.{key}", body[key], low, high)
    if "ports" in body:
        if not isinstance(body["ports"], list):
            raise SettingsError(f"{name}.ports has to be a list")
        more["ports"] = tuple(_number(f"{name}.ports", p, 1, 65535) for p in body["ports"])
    for key in ("repo", "branch", "model"):
        if body.get(key):
            more[key] = str(body[key])
    return Subject(name, str(body.get("title") or name), ring, kinds, base / name, **more)


def load(mind: pathlib.Path, *, base: Optional[pathlib.Path] = None) -> Settings:
    """Raises :class:`SettingsError`. Without the switch, or without the file, everything is off."""
    try:
        config = json.loads((mind / "config" / "alice.config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return Settings()
    if not isinstance(config, dict) or not switched_on(config.get("speaking")):
        return Settings()
    return read(mind, base=base)


def read(mind: pathlib.Path, *, base: Optional[pathlib.Path] = None) -> Settings:
    """The agents that are written down, for when it is known already that they are switched on."""
    path = mind / "config" / FILE
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        return Settings(on=True)
    except (OSError, yaml.YAMLError) as exc:
        raise SettingsError(f"{path} can't be read: {exc}") from exc
    agents = _only(FILE, doc, ("agents",)).get("agents") or {}
    if not isinstance(agents, Mapping):
        raise SettingsError(f"{FILE}: agents has to be a mapping")
    return Settings(True, {name: _subject(name, body, base or BASE) for name, body in agents.items()})
