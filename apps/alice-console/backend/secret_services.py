"""The services whose keys Alice uses: what each is for, whether its key works, and
its colour. The catalogue is ``secret_services.json``; how to add one and what the
colours mean: ``docs/components/secrets.md``.

What is known about a key (tested when, colour, why, history) is in the mind,
``inner/state/secret-services.json``: the console on the host writes there and Alice
in her container does too, while ``~/.alice-secrets`` is read-only for her. No value
goes there; a reason with a key or part of one in it is refused. Standard library only.
"""
from __future__ import annotations

import contextlib
import fcntl
import fnmatch
import json
import os
import re
import secrets
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from . import secret_checks, secret_lines, secret_store
from .secret_checks import REFUSED, UNCLEAR, UNTESTED, WORKS
from .secret_lines import Unclear
from .secret_store import SecretError, SecretStore

GREEN, YELLOW, RED, GREY = "green", "yellow", "red", "grey"
WORD = {GREEN: "Safe", YELLOW: "Consider swapping", RED: "Change now", GREY: "Not checked yet"}
SOON_DAYS = 14
HISTORY = 12
RULE = """\
green   Safe: looked at, and it stands only where it belongs.
yellow  Consider swapping: it stood where it doesn't belong, but inside our own systems
        (your transcript or a log, a file on the home network, a private repository),
        or it is old or about to run out. Your own slips are yellow.
red     Change now: it got out, or somebody who shouldn't have it has read it, also
        somebody inside. A key that was logged is not red unless that log has leaked
        or somebody else has accessed it."""


class Refused(SecretError):
    """The service said no, or gave no answer, and nothing was saved."""

    def __init__(self, result: dict[str, Any]) -> None:
        super().__init__(result["text"])
        self.result = result


# ─── the catalogue ───────────────────────────────────────────────────


def catalogue() -> dict[str, Any]:
    path = os.environ.get("ALICE_SECRET_SERVICES") or Path(__file__).with_suffix(".json")
    return json.loads(Path(path).read_text(encoding="utf-8"))


def file_of(s: dict, field: dict) -> str:
    return field.get("file") or s["file"]


def files(s: dict) -> list[str]:
    return list(dict.fromkeys(file_of(s, f) for f in s["fields"]))


def service(sid: object, cat: dict | None = None) -> dict:
    for s in (cat or catalogue())["services"]:
        if s["id"] == sid:
            return s
    raise SecretError("There is no such service.")


def managed(name: str, cat: dict) -> str | None:
    return next((m["what"] for m in cat["managed"] if fnmatch.fnmatchcase(name, m["files"])), None)


# ─── the values, for the code that tests and places them ─────────────


def _field(data: bytes | None, f: dict) -> tuple[str, str | None, str | None]:
    """``(state, value, path)`` of one field in its file: set, empty, none or unknown
    (the file is laid out in a way the catalogue doesn't know)."""
    if data is None:
        return "none", None, None
    try:
        text = data.decode("utf-8")
        if "path" not in f:
            return ("set" if text.strip() else "empty"), text.strip(), None
        for p in f["path"]:
            if got := secret_lines.find(text, p):
                if len(got) > 1 or got[0].value is None:
                    return "unknown", None, None
                return ("set" if got[0].value else "empty"), got[0].value, p
    except (UnicodeDecodeError, Unclear):
        pass
    return "unknown", None, None


def _read(store: SecretStore, name: str) -> bytes | None:
    try:
        return store.read(name)
    except (SecretError, FileNotFoundError):
        return None


def fields(store: SecretStore, s: dict) -> dict[str, str]:
    return {f["id"]: _field(_read(store, file_of(s, f)), f)[0] for f in s["fields"]}


def values(store: SecretStore, s: dict, version: str = "") -> dict[str, str]:
    """The saved values, or those of the version before (``previous``, ``leaked``)."""
    out = {}
    for f in s["fields"]:
        name = file_of(s, f)
        data = store.older(name, s["id"]).get(version) if version else _read(store, name)
        v = _field(data, f)[1]
        if v:
            out[f["id"]] = v
    return out


def is_secret(f: dict) -> bool:
    return f["kind"] not in ("text", "url")


def secret_values(store: SecretStore, s: dict) -> dict[str, list[str]]:
    """``{"current": […], "previous": […], "leaked": […]}``: the keys and passwords only."""
    keys = [f["id"] for f in s["fields"] if is_secret(f)]
    out = {}
    for version in ("", "previous", "leaked"):
        got = values(store, s, version)
        if mine := [got[k] for k in keys if k in got]:
            out[version or "current"] = mine
    return out


# ─── what is known about each ────────────────────────────────────────


def mind() -> Path:
    return Path(os.environ.get("ALICE_MIND") or "~/alice-mind").expanduser()


class Notes:
    """``inner/state/secret-services.json`` in the mind."""

    def __init__(self, mind_dir: Path) -> None:
        self.dir = Path(mind_dir) / "inner/state"
        self.path = self.dir / "secret-services.json"

    def all(self) -> dict[str, dict]:
        try:
            got = json.loads(self.path.read_text(encoding="utf-8"))
            return got if isinstance(got, dict) else {}
        except (OSError, ValueError):
            return {}

    @contextlib.contextmanager
    def change(self, sid: str) -> Iterator[dict]:
        if not self.dir.parent.is_dir():
            raise SecretError("Alice's mind isn't here, so there is no place for notes on a key.")
        self.dir.mkdir(exist_ok=True)
        with open(self.dir / ".secret-services.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if self.path.exists():
                try:                                # a broken file is not overwritten with an empty one
                    everything = json.loads(self.path.read_text(encoding="utf-8"))
                except ValueError:
                    raise SecretError(f"{self.path} can't be read. Repair it first.") from None
            else:
                everything = {}
            mine = everything.setdefault(sid, {})
            yield mine
            tmp = self.path.with_name(f".{self.path.name}.{secrets.token_hex(4)}")
            tmp.write_text(json.dumps(everything, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
            os.replace(tmp, self.path)


def _log(note: dict, text: str) -> None:
    note["history"] = [{"at": int(time.time()), "text": text}, *note.get("history", [])][:HISTORY]


def _set_mark(note: dict, colour: str, why: str) -> None:
    note["mark"] = {"colour": colour, "why": why, "at": int(time.time())}
    _log(note, f"{WORD[colour]}: {why}")


def _nice(at: float) -> str:
    return secret_checks._nice(time.strftime("%Y-%m-%d", time.localtime(at)))


def colour_of(s: dict, note: dict, saved: int | None) -> dict[str, Any]:
    """The mark, or what the calendar says if that is worse."""
    mark = note.get("mark") or {"colour": GREY, "why": "Nobody has looked yet where this key stands.", "at": None}
    if mark["colour"] in (GREEN, GREY):
        day = (note.get("check") or {}).get("expires")
        if day and (left := secret_checks.days_left(day)) <= SOON_DAYS:
            when = "It has run out." if left < 0 else "It runs out today." if not left else f"It runs out in {left} day{'s' * (left != 1)}."
            mark = {"colour": YELLOW, "why": when, "at": note["check"]["at"]}
        elif saved and (age := s.get("max_age_days")) and time.time() - saved > age * 86400:
            old = datetime.fromtimestamp(saved)
            mark = {"colour": YELLOW, "why": f"It has been the same since {_nice(saved)}.", "at": int((old + timedelta(days=age)).timestamp())}
    return {**mark, "word": WORD[mark["colour"]]}


def view(store: SecretStore, mind_dir: Path) -> dict[str, Any]:
    """What the page and ``alice-secret list`` show. No value, and no part of one."""
    cat, notes = catalogue(), Notes(mind_dir).all()
    there = {n["name"]: n for n in store.names()}
    known, out = set(), []
    for s in cat["services"]:
        mine = [there[n] for n in files(s) if n in there]
        known |= set(files(s))
        note = notes.get(s["id"], {})
        got = fields(store, s) if mine else {f["id"]: "none" for f in s["fields"]}
        is_set = any(got[f["id"]] in ("set", "unknown") for f in s["fields"] if is_secret(f))
        saved = max((n["saved"] for n in mine), default=None)
        check = _valid_check(store, s, note)
        out.append({
            "id": s["id"], "name": s["name"], "for": s["for"], "get": s.get("get"), "manage": s.get("manage"),
            "rights": [r["text"] for r in s.get("rights", [])], "set": is_set, "offer": bool(s.get("always")),
            "saved": saved, "files": files(s), "testable": secret_checks.testable(s),
            "fields": [{"id": f["id"], "label": f["label"], "kind": f["kind"], "optional": bool(f.get("optional")),
                        "state": got[f["id"]]} for f in s["fields"]],
            "check": check and {k: check[k] for k in ("state", "text", "at") if k in check},
            "mark": colour_of(s, {**note, "check": check}, saved) if is_set else None,
            "old": note.get("old") if (note.get("old") or {}).get("open") else None,
            "history": note.get("history", []), "used": [p["what"] for p in s.get("places", [])],
        })
    rest = [n for n in there.values() if n["name"] not in known]
    ours = [{**n, "what": managed(n["name"], cat)} for n in rest if managed(n["name"], cat)]
    for n in (others := [n for n in rest if not managed(n["name"], cat)]) + ours:
        n["mark"] = colour_of({}, notes.get(n["name"], {}), None) if notes.get(n["name"]) else None
    return {"services": out, "secrets": others, "managed": ours}


def _stamp(store: SecretStore, s: dict) -> list:
    """Changes when a file does, also from outside."""
    return [[n, (store.root / n).stat().st_mtime_ns] for n in files(s) if (store.root / n).is_file()]


def _valid_check(store: SecretStore, s: dict, note: dict) -> dict | None:
    check = note.get("check")
    return check if check and check.get("stamp") == _stamp(store, s) else None


# ─── saving and testing ──────────────────────────────────────────────


def _tidy(f: dict, value: object) -> bytes:
    if not isinstance(value, str):
        raise SecretError("There is no value.")
    data = secret_store.tidy(value)
    text = data.decode()
    if f["kind"] == "token" and re.search(r"[^\x21-\x7e]", text):
        raise SecretError(f"{f['label']}: there is a space, a line break or an odd character in it. Copy it again.")
    if f["kind"] == "google-json":
        try:
            got = json.loads(text)
        except ValueError:
            got = None
        if not isinstance(got, dict) or got.get("type") != "service_account" or not all(
                isinstance(got.get(k), str) for k in ("client_email", "private_key")):
            raise SecretError("That isn't the file of a Google service account. Open the file and copy all of it, from { to }.")
    elif f["kind"] != "block" and re.search(r"[\x00-\x1f\x7f]", text):
        raise SecretError(f"{f['label']}: there is a line break in it. Copy it again.")
    return data


def _into(old: bytes | None, s: dict, name: str, new: dict[str, bytes]) -> bytes:
    """The content of file ``name`` with the new values in it and the rest as it was."""
    mine = [f for f in s["fields"] if file_of(s, f) == name and f["id"] in new]
    if "path" not in mine[0]:
        return new[mine[0]["id"]]
    try:
        if old is None or not old.strip():
            return secret_lines.fresh({f["path"][0]: new[f["id"]].decode() for f in mine}).encode()
        text = old.decode("utf-8")
        for f in mine:
            path = next((p for p in f["path"] if secret_lines.find(text, p)), None)
            if path is None:
                raise Unclear("a name")
            text = secret_lines.put(text, path, new[f["id"]].decode())
        return text.encode()
    except (Unclear, UnicodeDecodeError):
        raise SecretError(f"The file on the server is laid out differently, so nothing was changed. "
                          f"Ask Alice to look at the names in it: alice-secret fields {s['id']}") from None


def _record(note: dict, s: dict, check: dict, stamp: list) -> None:
    note["check"] = {**check, "at": int(time.time()), "stamp": stamp}
    if note.get("new") and check["state"] == WORKS:
        _set_mark(note, GREEN, "A new key, saved here and tested.")
        note.pop("new")


def save(store: SecretStore, mind_dir: Path, sid: object, given: object, *, anyway: bool = False) -> dict[str, Any]:
    """Test the new values and put them in place. :class:`Refused`: nothing was saved;
    ``anyway`` saves all the same."""
    s, notes = service(sid), Notes(mind_dir)
    if not isinstance(given, dict):
        raise SecretError("There is no value.")
    new = {f["id"]: _tidy(f, given[f["id"]]) for f in s["fields"]
           if isinstance(given.get(f["id"]), str) and given[f["id"]].strip()}
    if not new:
        raise SecretError("There is no value.")
    before = values(store, s)
    whole = {**before, **{k: v.decode().strip() for k, v in new.items()}}
    lacking = [f["label"] for f in s["fields"] if not f.get("optional") and f["id"] not in whole]
    unknown = [k for k, v in fields(store, s).items() if v == "unknown" and k not in new]
    if lacking and not unknown:
        raise SecretError(f"Still missing: {', '.join(lacking)}.")
    touched = list(dict.fromkeys(file_of(s, f) for f in s["fields"] if f["id"] in new))
    for n in touched:                               # would it fit in, before anybody is asked
        _into(_read(store, n), s, n, new)
    check = secret_checks.run(s, whole)
    if not anyway and (check["state"] == REFUSED or (check["state"] == UNCLEAR and before)):
        raise Refused(check)

    secret = [f["id"] for f in s["fields"] if is_secret(f)]
    past = [values(store, s, v) for v in ("", "previous", "leaked")]
    is_new = any(k in new and all(p.get(k) != whole[k] for p in past) for k in secret)
    back = not is_new and any(k in new and before.get(k) != whole[k] for k in secret)     # an earlier one again
    note = notes.all().get(s["id"], {})
    red = (note.get("mark") or {}).get("colour") == RED
    what = "new"
    for n in touched:
        if store.put(n, lambda old, n=n: _into(old, s, n, new), replace=True, keep_for=s["id"] if red and is_new else "") == "replaced":
            what = "replaced"
    noted = True
    try:
        with notes.change(s["id"]) as note:
            _log(note, "A new value was saved." if is_new else "An earlier value was put back." if back else "Saved again, the same value as before.")
            if is_new:
                note["new"] = True
                if red:
                    note["old"] = {"open": True, "since": int(time.time()), "tested": secret_checks.testable(s)}
                if check["state"] != WORKS:         # what was known was about the key before
                    note["mark"] = {"colour": GREY, "at": int(time.time()), "why": f"{s['name']} refuses the new key."
                                    if check["state"] == REFUSED else "A new value that couldn't be tested."}
                if check["state"] == UNTESTED:
                    note.pop("new")
            elif back:
                got_out = any(values(store, s, "leaked").get(k) == whole[k] for k in secret if k in new)
                note.pop("new", None)
                if got_out:
                    _set_mark(note, RED, "This is the key that got out.")
                elif not red:
                    _set_mark(note, GREY, "An earlier key was put back. Nobody has looked where it stands.")
            _record(note, s, check, _stamp(store, s))
    except (SecretError, OSError):                  # it is saved; only the note about it is not
        noted = False
    return {"service": s["id"], "name": s["name"], "state": what, "same": not is_new and not back, "check": check, "noted": noted,
            "old": bool(red and is_new), "bytes": sum((store.root / n).stat().st_size for n in touched), "files": touched}


def test(store: SecretStore, mind_dir: Path, sid: object) -> dict[str, Any]:
    s = service(sid)
    got, stamp = values(store, s), _stamp(store, s)
    if not got:
        raise SecretError(f"Nothing is saved for {s['name']}, or the file is laid out differently.")
    check = secret_checks.run(s, got)
    with Notes(mind_dir).change(s["id"]) as note:
        _record(note, s, check, stamp)
    return {"service": s["id"], "name": s["name"], "check": check}


def old_one(store: SecretStore, mind_dir: Path, sid: object, *, gone: bool = False) -> dict[str, Any]:
    """Does the service still take the key that got out? Only when it says no, or
    where it can't be asked and he says it's deleted, is the matter closed."""
    s = service(sid)
    old = values(store, s, "leaked")
    check = secret_checks.run(s, {**values(store, s), **old}) if old else secret_checks.result(UNTESTED, "The old key isn't kept here any more.")
    closed = check["state"] == REFUSED or (check["state"] == UNTESTED and gone)
    if check["state"] == WORKS:
        text = f"{s['name']} still accepts the old key. Delete it there."
    elif check["state"] == REFUSED:
        text = f"{s['name']} refuses the old key. That matter is closed."
    else:
        text = "Closed: you deleted the old key yourself." if closed else check["text"]
    with Notes(mind_dir).change(s["id"]) as note:
        _log(note, text)
        if closed:
            note.pop("old", None)
    if closed:
        for n in files(s):
            store.forget_leaked(s["id"], n)
    return {"service": s["id"], "name": s["name"], "closed": closed, "text": text, "state": check["state"]}


def forget(store: SecretStore, mind_dir: Path, sid: object) -> dict[str, Any]:
    """Delete a service's files; only files that are all its own."""
    cat = catalogue()
    s = service(sid, cat)
    shared = [x["name"] for x in cat["services"] if x["id"] != s["id"] and set(files(x)) & set(files(s))]
    mine = [n for n in files(s) if (store.root / n).is_file()]
    if shared:
        raise SecretError(f"{s['name']} shares its file with {', '.join(shared)}. Replace the key instead.")
    if not mine:
        raise SecretError(f"Nothing is saved for {s['name']}.")
    for n in mine:
        store.remove(n)
    with contextlib.suppress(SecretError, OSError), Notes(mind_dir).change(s["id"]) as note:
        for k in ("check", "mark", "new"):
            note.pop(k, None)
        _log(note, "Deleted.")
    return {"service": s["id"], "name": s["name"], "files": mine}


# ─── the colour, set by Alice ────────────────────────────────────────

_LOOKS_LIKE_A_KEY = re.compile(
    r"(?:gh[a-z]_|github_pat_|sk-|xox|AKIA|eyJ|AIza)[A-Za-z0-9_-]{6,}|(?=[A-Za-z0-9_+=-]*\d)(?=[A-Za-z0-9_+=-]*[A-Za-z])[A-Za-z0-9_+=-]{24,}")


def _pieces(value: str) -> Iterator[str]:
    """Every part of a key long enough to give something of it away."""
    text = re.sub(r"-----[A-Z ]+-----|\s", "", value)
    if value.lstrip().startswith("{"):          # Google's file: only its key is one
        with contextlib.suppress(ValueError, TypeError, AttributeError):
            text = re.sub(r"-----[A-Z ]+-----|\s", "", json.loads(value).get("private_key", ""))
    text = re.sub(r"^(gh[a-z]_|github_pat_)", "", text)
    n = 6 if len(text) >= 16 else max(4, min(len(text), 5))
    for i in range(max(1, len(text) - n + 1)):
        if text[i:i + n]:
            yield text[i:i + n].lower()


def gives_away(store: SecretStore, name: str, s: dict | None, text: str) -> bool:
    low = re.sub(r"\s", "", text).lower()
    if _LOOKS_LIKE_A_KEY.search(text):
        return True
    known = [v for vs in secret_values(store, s).values() for v in vs] if s else []
    if not known:                               # a file of an unknown kind: all of it counts
        for n in files(s) if s else [name]:
            for data in (_read(store, n), *store.older(n, s["id"] if s else "").values()):
                known += (data or b"").decode("utf-8", "replace").split()
    return any(p in low for v in known for p in _pieces(v) if len(v) >= 4)


def mark(store: SecretStore, mind_dir: Path, name: str, colour: str, why: str, who: str = "") -> dict[str, Any]:
    """Set the colour. ``new_red``: it wasn't red before, so the owner has to hear of it."""
    if colour not in (GREEN, YELLOW, RED):
        raise SecretError("The colours are green, yellow and red.")
    cat = catalogue()
    s = next((x for x in cat["services"] if name == x["id"] or name in files(x)), None)
    if s is None and not any(n["name"] == name for n in store.names()):
        raise SecretError(f"There is no service or secret called {secret_store.checked_name(name)}. alice-secret list shows them.")
    why, who = " ".join(why.split()), " ".join(who.split())
    if not why:
        raise SecretError("Say why, in one plain sentence.")
    if colour == RED and not who:
        raise SecretError("Red means it got out, or somebody who shouldn't have it has read it. Who? Say so with --who. "
                          "If it only stood in our own logs or files and nobody else read them, it is yellow.")
    text = why if not who else f"{why.rstrip('.')}. Who has it: {who.rstrip('.')}."
    if len(text) > 300:
        raise SecretError("One plain sentence, please (at most 300 letters).")
    if gives_away(store, name, s, text):
        raise SecretError("There is a key or a part of one in that sentence. Say where it stood without it.")
    sid = s["id"] if s else name
    with Notes(mind_dir).change(sid) as note:
        new_red = colour == RED and (note.get("mark") or {}).get("colour") != RED
        _set_mark(note, colour, text)
        note.pop("new", None)
    return {"id": sid, "name": s["name"] if s else name, "colour": colour, "why": text, "new_red": new_red,
            "manage": (s or {}).get("manage")}


# ─── telling Alice ───────────────────────────────────────────────────


def surface(surface_dir: Path, name: str, text: str, *, reply: bool = False) -> bool:
    """A turn for Alice. False: she couldn't be told."""
    now = time.localtime()
    # An id of its own, or a second change on the same day would pass for a repeat.
    slug = f"secret-{name}-{secrets.token_hex(3)}"
    try:
        if not surface_dir.is_dir():
            return False
        path = surface_dir / f"{time.strftime('%Y-%m-%d-%H%M%S', now)}-{slug}.md"
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_text(f"---\ntype: secret\nsource: console\nsource-id: {slug}\nreply_expected: {str(reply).lower()}\n"
                       f"created: {time.strftime('%Y-%m-%dT%H:%M:%S%z', now)}\n---\n\n{text}\n", encoding="utf-8")
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def tell_red(mind_dir: Path, m: dict[str, Any]) -> bool:
    return surface(mind_dir / "inner/surface", m["id"],
                   f"The key for {m['name']} is red: {m['why']}\n\nSend the owner one message about it, now, in plain words: "
                   f"which key, why, and that he can replace it in the console under his picture, Secrets, where it stands first. "
                   f"One message, no reminder.", reply=True)
