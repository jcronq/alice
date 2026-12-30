"""``alice-secret apply``, ``scan``, ``fields`` and ``mark``: work with a service's key
without anybody seeing it. They print paths, names and line numbers, never a value.
``bin/alice-secret`` comes here through ``secret_store.main``. Standard library only."""
from __future__ import annotations

import gzip
import os
import re
import secrets as _random
import stat
import sys
import time
from pathlib import Path
from typing import Any, Iterator

from . import secret_lines, secret_services as services
from .secret_checks import REFUSED
from .secret_lines import Unclear
from .secret_store import Masker, SecretError, SecretStore, _forms


def _where() -> dict[str, str]:
    home = Path.home()
    env = Path(os.environ.get("ALICE_CONFIG") or home / ".config/alice/alice.env")
    return {"home": str(home), "alice_env": str(env), "config": str(env.parent),
            "repo": os.environ.get("ALICE_REPO") or str(Path(__file__).resolve().parents[3])}


def _write(path: Path, text: str, mode: int | None = None) -> None:
    """In one step, with the rights the file had."""
    path = path.resolve()
    if mode is None:
        mode = stat.S_IMODE(path.stat().st_mode)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{_random.token_hex(6)}")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            os.fchmod(f.fileno(), mode)
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


# ─── apply ───────────────────────────────────────────────────────────


def _place(p: dict, value: str, login: str | None, at: dict[str, str]) -> tuple[list[tuple[Path, str, int | None]], list[str], str]:
    """``(files to write with their new text and rights, what must be restarted, a word on it)``."""
    path = Path(p["file"].format(**at))
    if not path.is_file():
        return [], [], "not there"
    text = path.open(encoding="utf-8", newline="").read()
    if p["kind"] == "yaml":
        user = secret_lines.find(text, p["user"]) if p.get("user") else []
        if login and user and user[0].value and user[0].value.lower() != login.lower():
            raise Unclear("it is signed in as somebody else than this key belongs to; use gh auth login")
        new, found = text, 0
        for want in p["path"]:
            if secret_lines.find(new, want):
                new, found = secret_lines.put(new, want, value), found + 1
        if not found:
            return [], [], "no key in it (the login may be kept elsewhere)"
        return ([(path, new, None)] if new != text else []), [], ""
    if p["kind"] == "env":
        new = text
        if not any((secret_lines.env_get(text, n) or "") for n in p["names"]):
            return [], [], "doesn't use it"
        for n in p["names"]:
            new = secret_lines.env_put(new, n, value)
        return ([(path, new, None)] if new != text else []), [p["restart"]], ""
    if p["kind"] == "compose":
        env_file = Path(p["env_file"].format(**at))
        new, took = secret_lines.compose_out(text, p["names"], str(env_file))
        users = sorted({x.path[1] for x in secret_lines.leaves(new)
                        if x.path[:1] == ("services",) and x.path[2:3] == ("env_file",) and x.value == str(env_file)})
        if not users:
            return [], [], "has no key in it"
        old = env_file.read_text(encoding="utf-8") if env_file.is_file() else ""
        names = sorted({n for t in took.values() for n in t}) or [n for n in p["names"] if secret_lines.env_get(old, n)]
        env = old
        for n in names:
            env = secret_lines.env_put(env, n, value, add=True)
        out: list[tuple[Path, str, int | None]] = []
        # The env file first: there is no moment in which a service would find nothing.
        if env != old or (env_file.is_file() and stat.S_IMODE(env_file.stat().st_mode) != 0o600):
            out.append((env_file, env, 0o600))
        if new != text:
            out.append((path, new, None))
        return out, [p["restart"].format(service=u) for u in users], ""
    return [], [], ""


def _lines_with(text: str, forms: list[bytes]) -> list[int]:
    return [i for i, line in enumerate(text.splitlines(), 1) if any(f in line.encode() for f in forms)]


def apply(store: SecretStore, mind_dir: Path, sid: str, *, dry: bool, anyway: bool = False) -> int:
    s = services.service(sid)
    if not dry and not os.access(store.root, os.W_OK):
        raise SecretError("Do this on the host. In the container the paths are different and some of the files can't be changed.")
    got = services.secret_values(store, s)
    if not got.get("current"):
        raise SecretError(f"Nothing is saved for {s['name']}, or the file is laid out differently.")
    if len(got["current"]) > 1 and any(p["kind"] != "reads" for p in s.get("places", [])):
        raise SecretError(f"{s['name']} has more than one key; that can't be put anywhere by this command.")
    value = got["current"][0]
    note = services.Notes(mind_dir).all().get(sid, {})
    check = services._valid_check(store, s, note) or {}
    if check.get("state") == REFUSED and not anyway:
        raise SecretError(f"{s['name']} refuses this key, so it isn't put anywhere. Save a new one first, or say --anyway.")
    old = [f for k in ("previous", "leaked") for v in got.get(k, []) if v != value for f in _forms(v.encode())]
    at, restarts, trouble, wrote = _where(), [], 0, 0
    print(f"{s['name']}{': what would be changed' if dry else ''}")
    for p in s.get("places", []):
        if p["kind"] == "reads":
            print(f"  nothing to do  {p['what']}")
            continue
        path = Path(p["file"].format(**at))
        try:
            todo, restart, word = _place(p, value, check.get("login"), at)
            for f, text, mode in todo:
                if not dry:
                    _write(f, text, mode)
                wrote += 1
                print(f"  {'would change' if dry else 'changed'}  {f}{' (0600)' if mode == 0o600 else ''}")
            restarts += restart if todo else []
            if not todo:
                print(f"  {word or 'already right'}  {path}")
            after = next((t for f, t, _m in todo if f == path), None)
            if after is None and path.is_file():
                after = path.read_text(encoding="utf-8")
            if after and old and (lines := _lines_with(after, old)):
                trouble += 1
                print(f"  LOOK: an old key still stands in {path}, line {', '.join(map(str, lines))}")
        except Unclear as e:
            trouble += 1
            print(f"  NOT DONE  {path}: {e}")
        except (OSError, UnicodeDecodeError) as e:
            trouble += 1
            print(f"  NOT DONE  {path}: {type(e).__name__}")
    for r in dict.fromkeys(restarts):
        print(f"  needs a restart  {r}")
    print("Nothing was changed. Without --dry-run it is." if dry and wrote else "Nothing had to be changed." if not wrote and not trouble
          else "Nothing was restarted." if restarts else "")
    return 1 if trouble else 0


# ─── scan ────────────────────────────────────────────────────────────


def _files(folders: list[Path], skip: Path) -> Iterator[Path]:
    for top in folders:
        if not top.is_dir():
            yield top
            continue
        for d, subs, names in os.walk(top, onerror=lambda e: print(f"can't look into {e.filename}", file=sys.stderr)):
            subs[:] = sorted(x for x in subs if (Path(d) / x).resolve() != skip and not (Path(d) / x).is_symlink())
            for n in sorted(names):
                yield Path(d) / n


def _has(path: Path, forms: dict[str, re.Pattern], longest: int) -> list[str]:
    left, tail = dict(forms), b""
    with (gzip.open if path.suffix == ".gz" else open)(path, "rb") as f:
        while left and (block := f.read(1 << 20)):
            buf = tail + block
            left = {k: r for k, r in left.items() if not r.search(buf)}
            tail = buf[-longest:]
    return [k for k in forms if k not in left]


def scan(store: SecretStore, name: str, folders: list[str]) -> int:
    """Where the current key and the ones before it stand. 0: nowhere, 1: found."""
    s = services.service(name)
    got = services.secret_values(store, s)
    if not got:
        raise SecretError(f"Nothing is saved for {s['name']}, or the file is laid out differently.")
    seen: set[str] = set()
    forms: dict[str, re.Pattern] = {}
    longest = 1
    for version, vals in got.items():
        mine: list[bytes] = []
        for v in vals:
            if v in seen:
                continue
            seen.add(v)
            if len(v) < 6:
                print(f"the {version} one is too short to look for: it would be found everywhere", file=sys.stderr)
                continue
            mine += [f for f in _forms(v.encode()) if len(f) >= 6]
        if mine:
            forms[version] = re.compile(b"|".join(map(re.escape, sorted(mine, key=len, reverse=True))))
            longest = max(longest, *map(len, mine))
    if not forms:
        raise SecretError("There is nothing to look for.")
    tops = [Path(f).expanduser() for f in folders]
    for t in tops:
        if not t.exists():
            raise SecretError(f"{t} isn't there.")
    hits = unread = 0
    for path in _files(tops, store.root.resolve()):
        try:
            if path.is_symlink() or not stat.S_ISREG(path.stat().st_mode):
                continue
            which = _has(path, forms, longest)
        except (OSError, EOFError, ValueError):
            unread += 1
            continue
        if which:
            hits += 1
            shown = os.fsencode(path)
            for vals in got.values():
                for v in vals:
                    shown = Masker(v.encode()).feed(shown, last=True) if len(v) >= 6 else shown
            print(f"{'+'.join(which):<17} {os.fsdecode(shown)}")
    print(f"{hits} file{'s' * (hits != 1)} with a key of {s['name']} in it."
          + (f" {unread} couldn't be read." if unread else "")
          + " Inside git's history and in archives other than .gz nobody looked.", file=sys.stderr)
    if hits:
        print(f"Does one of them not belong there? Then: alice-secret mark {name} yellow --why \"...\" (or red, see alice-secret mark --help)", file=sys.stderr)
    return 1 if hits else 0


# ─── fields, mark, list ──────────────────────────────────────────────


def field_names(store: SecretStore, name: str) -> int:
    """The names in a service's YAML files, for repairing the catalogue."""
    s = services.service(name)
    for n in services.files(s):
        if (store.root / n).is_file():
            mine = [f for f in s["fields"] if services.file_of(s, f) == n]
            if not any("path" in f for f in mine):
                print(f"{n}: the file is the value, it has no names in it")
                continue
            try:
                got = secret_lines.names(store.read(n).decode("utf-8"))
            except (Unclear, UnicodeDecodeError):
                raise SecretError(f"{n} isn't a simple YAML file, so its names can't be shown.") from None
            # A name is a short word. Anything else may be a value in the wrong place.
            shown = [x if re.fullmatch(r"(?:(?:[a-z_][a-z_-]{0,23}|\[\])\.?){1,5}", x, re.I) else "(something that isn't a simple name)" for x in got]
            print(f"{n}: {', '.join(shown)}")
            print(f"  the catalogue looks for: {'; '.join(' or '.join(f['path']) for f in mine if 'path' in f)}")
    return 0


def mark(store: SecretStore, mind_dir: Path, name: str, colour: str, why: str, who: str) -> int:
    m = services.mark(store, mind_dir, name, colour, why, who)
    print(f"{m['name']}: {services.WORD[colour]}. {m['why']}")
    if m["new_red"]:
        told = services.tell_red(mind_dir, m)
        print("The owner gets a message." if told else "THE OWNER COULD NOT BE TOLD: send him one message about it yourself.")
        if m["manage"]:
            print(f"The old key must also be deleted at the service: {m['manage']}")
        if not told:
            return 1
    return 0


def listing(store: SecretStore, mind_dir: Path) -> int:
    v = services.view(store, mind_dir)
    of = {n: s for s in v["services"] for n in s["files"]}
    extra = {n["name"]: n for n in v["secrets"] + v["managed"]}
    for f in store.names():
        n, s = f["name"], of.get(f["name"])
        day = time.strftime("%Y-%m-%d %H:%M", time.localtime(f["saved"]))
        line, m = f"{n:<40} {day}  {f['bytes']:>6} bytes", (s or extra.get(n, {})).get("mark")
        if s:
            line += f"  {s['id']}"
        if m:
            at = f" ({time.strftime('%Y-%m-%d', time.localtime(m['at']))})" if m.get("at") else ""
            line += f"  {m['colour'].upper()}, {m['word']}{at}: {m['why']}"
        if s and s["check"]:
            line += f"  [{s['check']['state']} {time.strftime('%Y-%m-%d', time.localtime(s['check']['at']))}]"
        print(line)
    return 0


def main(a: Any, store: SecretStore) -> int:
    mind_dir = services.mind()
    if a.cmd == "list":
        return listing(store, mind_dir)
    if a.cmd == "apply":
        return apply(store, mind_dir, a.name, dry=a.dry_run, anyway=a.anyway)
    if a.cmd == "scan":
        return scan(store, a.name, a.folder)
    if a.cmd == "fields":
        return field_names(store, a.name)
    return mark(store, mind_dir, a.name, a.colour, a.why, a.who)
