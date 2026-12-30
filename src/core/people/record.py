"""What the people file says, checked. Reading it from disk: :mod:`.live`."""

from __future__ import annotations

import functools
import pathlib
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

import yaml

OFF, COMPARE, ON = "off", "compare", "on"
MODES = (OFF, COMPARE, ON)

#: The rings from the inside out, by the names in the plan (``core/note_rings.yaml`` still stores ``parents``).
HOME_ADMINS, PUBLIC = "home admins", "public"
RINGS = ("personal", HOME_ADMINS, "home", "family", "friends", "contributors", PUBLIC)
_RING_ALIAS = {"parents": HOME_ADMINS}

SURE, LIKELY = "sure", "likely"
#: The ways in, and how sure each makes it who is there. Not here: a stranger.
WAYS = {
    "signal": SURE, "console": SURE, "cli": SURE, "a2a": SURE, "discord": SURE, "modern-mud": SURE,
    "calls": LIKELY,          # the line says whose phone it is, not who is speaking
    "voice": LIKELY,
    "gmail": LIKELY,          # a sender's address can be forged
    "ws": LIKELY, "viewer-chat": LIKELY,      # one shared key: can't tell people apart
}

ID = re.compile(r"[a-z][a-z0-9_-]{0,31}")
#: They mean something else where ids stand (notes, chat files).
RESERVED = frozenset({"system", "unknown", "user", "alice", "trace", "status", "reactions", "multiple", "short", "signal", "self"})


class Broken(ValueError):
    """The file doesn't hold together. The message never holds an address."""


@dataclass(frozen=True)
class Agent:
    """A program that speaks for somebody, or for another household (``person`` "")."""

    id: str
    name: str = ""
    person: str = ""
    ring: str = PUBLIC
    roles: tuple[str, ...] = ()
    ways: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    blocked: bool = False


@dataclass(frozen=True)
class Person:
    id: str
    name: str = ""
    ring: str = PUBLIC
    home_admin: bool = False
    roles: tuple[str, ...] = ()
    ways: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    agents: tuple[Agent, ...] = ()
    settings: Mapping[str, Any] = field(default_factory=dict)
    welcomed: str = ""
    #: Known, but may nothing.
    blocked: bool = False
    #: When they were removed. The entry stays, so that nobody else ever gets the id.
    removed: str = ""


@dataclass(frozen=True)
class Record:
    mode: str = OFF
    owner: str = ""
    takes_over: str = ""
    people: Mapping[str, Person] = field(default_factory=dict)          # with those removed
    agents: Mapping[str, Agent] = field(default_factory=dict)           # everybody's, and those of other households
    roles: Mapping[str, frozenset[str]] = field(default_factory=dict)
    #: (way, address) → (person id, agent id); one of the two may be "".
    ways: Mapping[tuple[str, str], tuple[str, str]] = field(default_factory=dict)
    broken: str = ""


def address(way: str, raw: str) -> str:
    """The one form an address has."""
    raw = raw.strip()
    if way in ("gmail", "modern-mud", "voice"):
        return raw.lower()
    return f"user:{raw}" if way == "discord" and ":" not in raw else raw


# -- the roles ------------------------------------------------------------------


@dataclass(frozen=True)
class Catalogue:
    permissions: Mapping[str, Mapping[str, Any]]
    everybody: frozenset[str]
    roles: Mapping[str, frozenset[str]]
    home_admins_only: frozenset[str]

    def big(self, permission: str) -> bool:
        return permission not in self.permissions or self.permissions[permission].get("big") is True

    def owner_only(self, permission: str) -> bool:
        return permission not in self.permissions or self.permissions[permission].get("owner_only") is True


@functools.cache
def catalogue() -> Catalogue:
    doc = yaml.safe_load(pathlib.Path(__file__).with_name("roles.yaml").read_text(encoding="utf-8"))
    known = doc["permissions"]
    out = Catalogue(known, frozenset(doc["everybody"]), {n: frozenset(r["may"]) for n, r in doc["roles"].items()},
                    frozenset(n for n, r in doc["roles"].items() if r.get("home_admins_only")))
    for name, may in out.roles.items():
        if wrong := sorted(p for p in may if out.owner_only(p)):
            raise Broken(f"role {name}: can't hold {', '.join(wrong)}")
    return out


# -- the file ---------------------------------------------------------------------


class _Loader(yaml.SafeLoader):
    """Refuses a key that stands there twice: else an id could quietly go to somebody new."""


def _mapping(loader: _Loader, node: yaml.MappingNode, deep: bool = False) -> dict:
    keys = [loader.construct_object(k, deep=True) for k, _ in node.value]
    if len({str(k) for k in keys}) != len(keys):
        raise Broken(f"line {node.start_mark.line + 1}: something stands there twice")
    return yaml.SafeLoader.construct_mapping(loader, node, deep)


_Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, lambda ld, n: _mapping(ld, n, True))


def load_doc(text: str) -> dict[str, Any]:
    try:
        doc = yaml.load(text, _Loader)  # noqa: S506 — a SafeLoader
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        raise Broken("not YAML" + (f" (line {mark.line + 1})" if mark else "")) from None
    if not isinstance(doc, dict):
        raise Broken("it has to be a mapping")
    return doc


def mode_of(raw: Any) -> str:
    """YAML reads a bare ``on`` and ``off`` as true and false."""
    said = {True: ON, False: OFF, None: OFF}.get(raw, raw) if raw is None or isinstance(raw, (bool, str)) else raw
    if said not in MODES:
        raise Broken(f"mode has to be one of {', '.join(MODES)}")
    return said


def mode_in(text: str) -> str:
    """The mode of a file that is broken otherwise."""
    m = re.search(r"^mode:[ \t]*[\"']?(\w+)", text, re.M)
    return {"on": ON, "true": ON, "yes": ON, "compare": COMPARE}.get(m[1].lower() if m else "", OFF)


def _only(where: str, body: Any, keys: Iterable[str]) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise Broken(f"{where} has to be a mapping")
    if wrong := sorted(str(k) for k in body if k not in set(keys)):
        raise Broken(f"{where}: unknown: {', '.join(wrong)}")
    return body


def _flag(where: str, body: dict[str, Any], key: str) -> bool:
    if not isinstance(got := body.get(key, False), bool):
        raise Broken(f"{where}: {key} has to be true or false")
    return got


def _word(where: str, body: dict[str, Any], key: str) -> str:
    if (got := body.get(key)) is None:
        return ""
    if key in ("welcomed", "removed") and hasattr(got, "isoformat"):
        return got.isoformat()                 # YAML has made a date of it
    if not isinstance(got, str):
        raise Broken(f"{where}: {key} has to be text")
    return got.strip()


def ring(where: str, raw: Any) -> str:
    if raw is None:
        return PUBLIC
    name = " ".join(raw.lower().replace("_", " ").split()) if isinstance(raw, str) else ""
    name = _RING_ALIAS.get(name, name)
    if name not in RINGS[1:]:
        raise Broken(f"{where}: ring has to be one of {', '.join(RINGS[1:])}")
    return name


def outer(a: str, b: str) -> str:
    return max(a, b, key=RINGS.index)


def _roles(where: str, raw: Any, known: Mapping[str, frozenset[str]], closed: frozenset[str]) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(r, str) for r in raw):
        raise Broken(f"{where}: roles has to be a list")
    for r in raw:
        if r not in known:
            raise Broken(f"{where}: no such role: {r}")
        if r in closed:
            raise Broken(f"{where}: {r} is for home admins only")
    return tuple(dict.fromkeys(raw))


def _ways(where: str, raw: Any) -> dict[str, tuple[str, ...]]:
    out = {}
    for way, given in _only(f"{where}: ways_in", raw or {}, WAYS).items():
        given = given if isinstance(given, list) else [given]
        if not all(isinstance(a, str) and a.strip() for a in given):
            raise Broken(f"{where}: every address of {way} has to be text, in quotation marks")
        out[way] = tuple(dict.fromkeys(address(way, a) for a in given))
    return out


_AGENT = ("name", "ring", "roles", "ways_in", "blocked")
_PERSON = (*_AGENT, "home_admin", "agents", "settings", "welcomed", "removed")


def parse(text: str) -> Record:
    """Raises :class:`Broken`: a file with one mistake in it counts as no answer at all."""
    doc = _only("the file", load_doc(text), ("mode", "owner", "takes_over", "people", "agents", "roles"))
    cat = catalogue()
    roles = dict(cat.roles)
    for name, body in (_only("roles", doc.get("roles") or {}, (doc.get("roles") or {}))).items():
        may = _only(f"role {name}", body, ("may",)).get("may")
        if name in roles:
            raise Broken(f"role {name}: there is one by that name already")
        if not isinstance(name, str) or not isinstance(may, list) or not all(isinstance(p, str) for p in may):
            raise Broken(f"role {name}: may has to be a list")
        # What only home admins may do isn't to be given away under another name.
        if wrong := sorted(p for p in may if cat.owner_only(p) or any(p in cat.roles[r] for r in cat.home_admins_only)
                           and not any(p in cat.roles[r] for r in cat.roles.keys() - cat.home_admins_only)):
            raise Broken(f"role {name}: can't hold {', '.join(wrong)}")
        roles[name] = frozenset(may)

    people: dict[str, Person] = {}
    agents: dict[str, Agent] = {}
    ways: dict[tuple[str, str], tuple[str, str]] = {}

    def new_id(raw: Any) -> str:
        if not isinstance(raw, str) or not ID.fullmatch(raw) or raw in RESERVED:
            raise Broken(f"{raw!r} can't be an id")
        if raw in people or raw in agents:
            raise Broken(f"{raw} is there twice")
        return raw

    def reached_by(who: tuple[str, str], theirs: Mapping[str, tuple[str, ...]]) -> None:
        for way, given in theirs.items():
            for a in given:
                if ways.setdefault((way, a), who) != who:
                    raise Broken(f"{who[1] or who[0]}: an address of {way} is somebody else's too")

    def agent(aid: Any, body: Any, person: str = "", live: bool = True) -> Agent:
        where = new_id(aid)
        body = _only(where, body or {}, _AGENT)
        got = agents[where] = Agent(
            where, _word(where, body, "name") or where, person, ring(where, body.get("ring")),
            _roles(where, body.get("roles"), roles, frozenset() if person else cat.home_admins_only),
            _ways(where, body.get("ways_in")), _flag(where, body, "blocked"))
        if live:
            reached_by((person, where), got.ways)
        return got

    raw_people = doc.get("people")
    if not isinstance(raw_people, dict) or not raw_people:
        raise Broken("people is missing")
    for pid, body in raw_people.items():
        pid = new_id(pid)
        body = _only(pid, body or {}, _PERSON)
        admin, removed = _flag(pid, body, "home_admin"), _word(pid, body, "removed")
        if "removed" in body and not removed:
            raise Broken(f"{pid}: removed has to be a date")
        people[pid] = Person(pid, "", removed=removed)          # the id is taken, for their agents too
        theirs = tuple(agent(a, b, pid, not removed)
                       for a, b in _only(f"{pid}: agents", body.get("agents") or {}, body.get("agents") or {}).items())
        stands = ring(pid, body.get("ring")) if "ring" in body or not admin else HOME_ADMINS
        if admin != (stands == HOME_ADMINS):
            raise Broken(f"{pid}: home_admin and the ring home admins go together")
        if not isinstance(settings := body.get("settings") or {}, dict):
            raise Broken(f"{pid}: settings has to be a mapping")
        people[pid] = Person(
            pid, _word(pid, body, "name") or pid, stands, admin,
            _roles(pid, body.get("roles"), roles, frozenset() if admin else cat.home_admins_only),
            _ways(pid, body.get("ways_in")), theirs, settings, _word(pid, body, "welcomed"),
            _flag(pid, body, "blocked"), removed)
        if not removed:
            reached_by((pid, ""), people[pid].ways)
    for aid, body in _only("agents", doc.get("agents") or {}, doc.get("agents") or {}).items():
        agent(aid, body)

    owner, heir = _word("the file", doc, "owner"), _word("the file", doc, "takes_over")
    for what, pid in (("owner", owner), ("takes_over", heir)):
        if what == "takes_over" and not pid:
            continue
        if (p := people.get(pid)) is None or p.removed or p.blocked or not p.home_admin:
            raise Broken(f"{what} has to be the id of a home admin who is there")
    if owner == heir:
        raise Broken("takes_over can't be the owner")
    return Record(mode_of(doc.get("mode")), owner, heir, people, agents, roles, ways)
