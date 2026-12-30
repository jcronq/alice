"""The people file as today's lists would have it, and where those lists don't agree. Writes nothing.

    bin/alice-people check        the differences, by kind, without names
    bin/alice-people propose      the file, on standard output, with every address
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
from collections import Counter
from typing import Any, Iterable, Mapping, NamedTuple

import yaml

from .edit import as_text
from .record import HOME_ADMINS, ID, OFF, RESERVED, WAYS, Broken, address, load_doc, outer, parse
from .record import ring as checked_ring


class Difference(NamedTuple):
    kind: str
    who: str = ""


def _map(raw: Any) -> dict[str, Any]:
    return raw if isinstance(raw, dict) else {}


def _ids(raw: Any) -> list[str]:
    return [x for x in raw if isinstance(x, str) and x] if isinstance(raw, (list, tuple)) else []


def _new_id(old: str) -> str:
    return re.sub(r"[^a-z0-9_-]", "_", old.lower())[:32]


def propose(
    principals: Mapping[str, Any],
    owner_name: str,
    speaking: Mapping[str, Any],
    peers: Iterable[str] = (),
    console: Mapping[str, Any] | None = None,
    voices: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], list[Difference]]:
    """``principals``, ``console``: the inside of the two ``principals.yaml``. ``speaking``: the settings.
    ``voices``: ``speakers.json``. ``console`` and ``voices`` are ``None`` if they can't be read here."""
    found: list[Difference] = []
    say = lambda kind, who="": found.append(Difference(kind, who))  # noqa: E731
    book = {str(k): _map(v) for k, v in principals.items()}

    def lookup(name: Any) -> str:
        low = str(name or "").strip().lower()
        hit = [k for k in book if k.lower() == low] or [
            k for k, v in book.items() if str(v.get("display_name") or "").strip().lower() == low]
        return hit[0] if low and hit else ""

    owner = lookup(owner_name)
    if not owner:
        raise Broken("the address book has nobody by the owner's name in personae.yml")
    trusted = _ids(_map(speaking.get("cue_runner")).get("private_principals"))
    rings = _map(speaking.get("people_rings"))
    calls = _ids(_map(speaking.get("calls")).get("allow")) if _map(speaking.get("calls")).get("enabled") else []
    texts = _ids(_map(speaking.get("text_talk")).get("allow")) if _map(speaking.get("text_talk")).get("socket") else []
    for listed, kind in ((trusted, "may see the notes"), (list(rings), "has a ring"), (calls, "may call"), (texts, "may write by program")):
        for who in listed:
            if who not in book:
                say(f"{kind}, but isn't in the address book", who)

    people: dict[str, dict[str, Any]] = {}
    agents: dict[str, dict[str, Any]] = {}
    taken: dict[tuple[str, str], str] = {}
    ids: dict[str, str] = {}
    peers = list(peers)

    def ways_of(old: str, body: Mapping[str, Any]) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for ch in body.get("channels") or []:
            ch = _map(ch)
            way, raw = str(ch.get("transport") or ""), str(ch.get("address") or "")
            if way == "a2a" or raw.startswith(("group", "channel:")):
                continue                    # where to write to, not who somebody is
            if way not in WAYS or not raw:
                say("a way in that nothing knows", old)
                continue
            a = address(way, raw)
            if taken.setdefault((way, a), old) != old:
                say("an address that two people have", old)
                continue
            out.setdefault(way, []).append(a)
        if old in peers:
            out["a2a"] = [old]
        return out

    for old, body in book.items():
        new = ids[old] = _new_id(old)
        if new != old:
            say("an id that had to be written differently", old)
        if not ID.fullmatch(new) or new in RESERVED or list(ids.values()).count(new) > 1:
            say("an id that can't be used: left out", old)
            del ids[old]
    for old, body in book.items():
        if old not in ids:
            continue
        for_whom = lookup(body.get("acts_on_behalf_of"))
        is_agent = bool(body.get("acts_on_behalf_of")) or old in peers or any(
            _map(ch).get("transport") == "a2a" for ch in body.get("channels") or [])
        out: dict[str, Any] = {"name": str(body.get("display_name") or old)}
        ring = "public"
        if old in rings:
            try:
                ring = checked_ring(old, rings[old])
            except Broken:
                say("a ring that isn't one", old)
        if body.get("allowed", True) is False:
            out["blocked"] = True
            say("known, but shut out", old)
        ways = ways_of(old, body)
        if is_agent:
            if body.get("acts_on_behalf_of") and not for_whom:
                say("an agent of somebody who isn't there", old)
            person = for_whom if for_whom in ids else ""
            if person and set(ways) - {"cli"}:
                say("an agent that counts as its person today, from elsewhere too", old)
            out["ring"] = ring
            if ways:
                out["ways_in"] = ways
            else:
                say("an agent with no way in", old)
            (people.setdefault(ids[person], {}).setdefault("agents", {}) if person else agents)[ids[old]] = out
            continue
        admin = old == owner or old in trusted
        if admin:
            if old in rings and ring != HOME_ADMINS:
                say("sees the notes, but has another ring", old)
            ring = HOME_ADMINS
        elif ring == HOME_ADMINS:
            ring = "home"
            say("has the ring of the home admins, but may not see the notes", old)
        out["ring"] = ring
        if admin:
            out["home_admin"] = True
        roles = [role for role, listed in (("caller", calls), ("app writer", texts)) if old in listed]
        if roles and not admin:
            out["roles"] = roles
        if calls and admin and old not in calls and "signal" in ways:
            say("a home admin who may not call today", old)
        if "modern-mud" in ways and not admin:
            say("writes from the game, and has no role for it yet", old)
        if not ways:
            say("a person with no way in", old)
        if ways:
            out["ways_in"] = ways
        people[ids[old]] = {**out, **people.get(ids[old], {})}

    for peer in peers:
        if peer not in book:
            say("another Alice that isn't in the address book", peer)
            if (new := _new_id(peer)) not in (*people, *agents) and ID.fullmatch(new):
                agents[new] = {"name": peer, "ring": outer("contributors", checked_ring(peer, rings.get(peer))) if peer in rings
                               else "public", "ways_in": {"a2a": [peer]}}

    def at_console(old: str, way: str, given: list[str]) -> None:
        people[ids[old]].setdefault("ways_in", {})[way] = given

    me = ids.get(owner, "")
    if not me:
        raise Broken("the owner's id can't be used")
    at_console(owner, "ws", [owner])
    at_console(owner, "viewer-chat", [owner])
    if console is None:
        say("the console's list wasn't there to read")
    else:
        for pid, body in console.items():
            body = _map(body)
            old = owner if body.get("primary") else lookup(pid)
            if old not in ids or ids[old] not in people:
                say("signs in to the console, but isn't a person in the address book", str(pid))
                continue
            if body.get("primary") and lookup(pid) != owner:
                say("the console's first account has another name than the owner", str(pid))
            if (body.get("role") == "owner") != (old == owner):
                say("another role in the console: there can be only one owner", str(pid))
            at_console(old, "console", [str(pid)])
        for old, new in ids.items():
            if new in people and people[new].get("home_admin") and "console" not in people[new].get("ways_in", {}):
                say("a home admin who can't sign in to the console", old)
    if voices is None:
        say("the list of voices wasn't there to read")
    else:
        for key, body in voices.items():
            old = lookup(key) or lookup(_map(body).get("display"))
            if old not in ids or ids[old] not in people:
                say("a voice of somebody who isn't in the address book", str(key))
                continue
            if not lookup(key):
                say("a voice under another name than the person", str(key))
            names = [address("voice", x) for x in (str(key), str(_map(body).get("display") or key))]
            had = people[ids[old]].setdefault("ways_in", {}).setdefault("voice", [])
            had += [n for n in dict.fromkeys(names) if n not in had]

    doc: dict[str, Any] = {"mode": OFF, "owner": me, "people": {me: people.pop(me), **people}}
    if agents:
        doc["agents"] = agents
    return doc, found


# -- from the disk ---------------------------------------------------------------------


def _yaml(path: pathlib.Path) -> dict[str, Any]:
    return load_doc(path.read_text(encoding="utf-8"))


def from_disk(mind: pathlib.Path, console: pathlib.Path) -> tuple[dict[str, Any], list[Difference]]:
    config = mind / "config"
    settings, peers_file = config / "alice.config.json", config / "a2a-peers.yaml"
    who = _yaml(mind / "personae.yml").get("user")
    voices, accounts = console / "speakers.json", console / "principals.yaml"
    raw_voices = _map(json.loads(voices.read_text(encoding="utf-8"))) if voices.is_file() else None
    if raw_voices is not None:
        raw_voices = _map(raw_voices.get("speakers", raw_voices))
    return propose(
        _map(_yaml(config / "principals.yaml").get("principals")),
        str(_map(who).get("name") or ""),
        _map(_map(json.loads(settings.read_text(encoding="utf-8")) if settings.is_file() else {}).get("speaking")),
        # The names of the peers only. Their keys aren't looked at.
        list(_map(_yaml(peers_file).get("peers"))) if peers_file.is_file() else [],
        _map(_yaml(accounts).get("principals")) if accounts.is_file() else None,
        raw_voices,
    )


def main(argv: list[str] | None = None) -> int:
    home = pathlib.Path.home()
    ap = argparse.ArgumentParser(prog="alice-people", description="The people file as today's lists would have it. Writes nothing.")
    ap.add_argument("do", choices=("check", "propose"), help="check: where the lists don't agree, without names. "
                    "propose: the file itself, WITH names and addresses")
    ap.add_argument("--mind", type=pathlib.Path, default=home / "alice-mind")
    ap.add_argument("--console", type=pathlib.Path, default=home / ".config/alice-console", help="the folder with the console's lists")
    ap.add_argument("--names", action="store_true", help="with check: say who")
    a = ap.parse_args(argv)
    try:
        doc, found = from_disk(a.mind, a.console)
        text = as_text(doc)
        rec = parse(text)
    except (Broken, OSError, ValueError, yaml.YAMLError) as e:
        # An error may quote what stands in the file.
        print(f"alice-people: {e if isinstance(e, Broken) else type(e).__name__}", file=sys.stderr)
        return 1
    if a.do == "propose":
        print(text, end="")
        return 0
    print(f"{len(rec.people)} people ({sum(p.home_admin for p in rec.people.values())} home admins), {len(rec.agents)} agents")
    print("ways in: " + ", ".join(f"{n} {w}" for w, n in sorted(Counter(w for w, _ in rec.ways).items())))
    for kind, n in Counter(d.kind for d in found).items():
        who = f": {', '.join(d.who for d in found if d.kind == kind and d.who)}" if a.names else ""
        print(f"{n} × {kind}{who}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
