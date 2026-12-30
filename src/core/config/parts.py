#!/usr/bin/env python3
"""Alice's two background parts, thinking and memory: are they on, how are they, on or off.

One place for all who need it: the loops in ``sandbox/s6``, the console, ``bin/alice-parts``, the
checks that must not call a part "failed" that is meant to be off, and ``bin/alice-migrate``. It is
run and loaded by its path too, also on the owner's own computer, so: the standard library only,
and nothing from this package. PyYAML is used if it is there.

* ``thinking``: ``thinking.enabled`` in the mind's ``config/model.yml``. Not there: **off**.
* ``memory``: ``memory_worker.enabled`` in ``config/alice.config.json``. Not there: on.

Changing a setting changes that one line and leaves the rest of the file, comments too, as it is.
Both loops look at their setting once a minute, so nothing has to be restarted.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from json.decoder import scanstring
from pathlib import Path
from typing import Any, Optional

try:
    import yaml
except ImportError:  # the owner's computer may not have it
    yaml = None

MODEL_YML, CONFIG_JSON = "config/model.yml", "config/alice.config.json"
PARTS = ("thinking", "memory")
#: Switched on so long ago, and still no run: something is wrong.
STARTING_S = 15 * 60
#: No run for so long, though it is on. A run of thinking may take 20 minutes, one of memory 25.
SILENT_S = {"thinking": 45 * 60, "memory": 90 * 60}


class SettingsError(ValueError):
    """The settings file can't be read or changed. The text is for the owner."""


# ---- one setting in a YAML file, by its text ---------------------------------

_KEY = r"""(?:"{0}"|'{0}'|{0})\s*:(?=\s|$)"""


def _comment_off(text: str) -> str:
    return re.split(r"(?:^|\s)#", text, maxsplit=1)[0].strip()


def _is_content(line: str) -> bool:
    return bool(_comment_off(line)) and line.strip() not in ("---", "...")


def _block(lines: list[str], section: str) -> Optional[tuple[int, int, str]]:
    """The line of a top-level section, the line after its last, and what stands behind its colon."""
    for start, line in enumerate(lines):
        if m := re.match(_KEY.format(re.escape(section)) + r"(.*)$", line.rstrip("\r\n")):
            end = start + 1
            while end < len(lines) and (not _is_content(lines[end]) or lines[end][:1].isspace()):
                end += 1
            return start, end, _comment_off(m.group(1))
    return None


def _child(lines: list[str], start: int, end: int, key: str) -> tuple[str, Optional[int]]:
    """How far the children of a block are indented, and the line of ``key`` among them."""
    indent = next((re.match(r"\s*", ln).group() for ln in lines[start + 1:end] if _is_content(ln)), "")
    if not indent:
        return "  ", None
    pattern = re.compile(re.escape(indent) + _KEY.format(re.escape(key)))
    return indent, next((n for n in range(start + 1, end) if pattern.match(lines[n])), None)


def yaml_get(text: str, section: str, key: str) -> Any:
    """The value, or ``None`` if it isn't there. ``SettingsError`` if the file makes no sense."""
    if yaml is not None:
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise SettingsError("the file isn't valid YAML") from exc
        if data is None:
            return None
        if not isinstance(data, dict):
            raise SettingsError("the file isn't a list of settings")
        block = data.get(section)
        if block is not None and not isinstance(block, dict):
            raise SettingsError(f"{section!r} isn't a block of settings")
        return (block or {}).get(key)
    return _plain_get(text, section, key)


def _plain_get(text: str, section: str, key: str) -> Any:
    """The same without PyYAML, for what people write in this file."""
    lines = text.splitlines(keepends=True)
    if (found := _block(lines, section)) is None:
        return None
    start, end, rest = found
    body = "".join([rest + "\n", *(_comment_off(ln) + "\n" for ln in lines[start + 1:end])])
    raw = None
    if rest.startswith("{"):
        if m := re.search(r"[{,]\s*" + _KEY.format(re.escape(key)) + r"\s*([^,}\s]*)", body):
            raw = m.group(1)
    else:
        _indent, at = _child(lines, start, end, key)
        if at is not None:
            raw = _comment_off(lines[at].split(":", 1)[1])
    if raw is not None:
        return {"true": True, "yes": True, "on": True, "false": False, "no": False, "off": False}.get(raw.lower(), raw)
    if m := re.search(r"(?m)^(?:<<:\s*)?\*([\w-]+)\s*$", body):           # taken over from another section
        for line in lines:
            if a := re.match(r"([\w-]+)\s*:\s*&" + re.escape(m.group(1)) + r"\s*(?:#.*)?$", line.rstrip()):
                return _plain_get(text, a.group(1), key)
        raise SettingsError(f"can't tell what {section!r} takes over from elsewhere in the file")
    return None


def yaml_set(text: str, section: str, key: str, value: bool) -> str:
    word, lines = str(value).lower(), text.splitlines(keepends=True)
    nl = "\r\n" if "\r\n" in text else "\n"
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += nl
    found = _block(lines, section)
    if found is None:
        lines += [f"{section}:{nl}", f"  {key}: {word}{nl}"]
    else:
        start, end, rest = found
        if rest.startswith("{"):
            body = "".join(lines[start:end])
            there = re.compile(r"([{,]\s*" + _KEY.format(re.escape(key)) + r"\s*)[^,}\s]*")
            if there.search(body):
                body = there.sub(rf"\g<1>{word}", body, count=1)
            else:
                body = re.sub(r"\{(\s*)(\}?)", lambda m: f"{{{key}: {word}" + ("}" if m[2] else f", {m[1]}"), body, count=1)
            lines[start:end] = [body]
        elif rest.startswith("*"):
            lines[start] = lines[start].replace(rest, "", 1).rstrip() + nl
            lines[start + 1:start + 1] = [f"  <<: {rest}{nl}", f"  {key}: {word}{nl}"]
        elif rest and not re.fullmatch(r"&[\w-]+", rest) and rest not in ("~", "null"):
            raise SettingsError(f"{section!r} isn't a block of settings")
        else:
            if rest in ("~", "null"):
                lines[start] = f"{section}:{nl}"
            indent, at = _child(lines, start, end, key)
            if at is None:
                lines.insert(start + 1, f"{indent}{key}: {word}{nl}")
            else:
                lines[at] = re.sub(r"(:\s*)[^\s#]*", rf"\g<1>{word}", lines[at], count=1) if _comment_off(
                    lines[at].split(":", 1)[1]) else re.sub(r":", f": {word}", lines[at], count=1)
    new = "".join(lines)
    _check_yaml(text, new, section, key, value)
    return new


def _check_yaml(old: str, new: str, section: str, key: str, value: bool) -> None:
    """The setting is what it should be, and nothing else has changed."""
    if yaml_get(new, section, key) is not value or _plain_get(new, section, key) is not value:
        raise SettingsError(f"{section}.{key} can't be changed in this file; please write it in by hand")
    if yaml is not None:
        before, after = yaml.safe_load(old) or {}, yaml.safe_load(new)
        for data in (before, after):
            block = {k: v for k, v in (data.pop(section, None) or {}).items() if k != key}
            data[section] = block
        for name, block in after.items():      # what takes this section over is told "on" too, and was on without it
            if value and isinstance(block, dict) and key in block and key not in (before.get(name) or {}):
                del block[key]
        if before != after:
            raise SettingsError(f"{section}.{key} is tied to other settings in this file; please change it by hand")


# ---- one setting in a JSON file, by its text ---------------------------------

_WS = re.compile(r"[ \t\r\n]*")


def _members(text: str, at: int) -> dict[str, tuple[int, int]]:
    """Where the values of the object that begins at ``at`` stand in the text."""
    out, decode = {}, json.JSONDecoder().raw_decode
    i = _WS.match(text, at + 1).end()
    while text[i] != "}":
        if text[i] == ",":
            i = _WS.match(text, i + 1).end()
        name, i = scanstring(text, i + 1, True)
        i = _WS.match(text, _WS.match(text, i).end() + 1).end()      # over the colon
        _value, end = decode(text, i)
        out[name] = (i, end)
        i = _WS.match(text, end).end()
    return out


def _json(text: str) -> dict:
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise SettingsError("the file isn't valid JSON") from exc
    if not isinstance(data, dict):
        raise SettingsError("the file isn't a list of settings")
    return data


def json_get(text: str, *path: str) -> Any:
    data: Any = _json(text)
    for name in path:
        if not isinstance(data, dict):
            return None
        data = data.get(name)
    return data


def json_set(text: str, path: tuple[str, ...], value: Any) -> str:
    want: Any = _json(text)
    at, start = _WS.match(text).end(), want
    for depth, name in enumerate(path):
        members = _members(text, at)
        last = depth == len(path) - 1
        if name not in members:
            for missing in reversed(path[depth + 1:]):
                value = {missing: value}
            start[name] = value
            gap = _WS.match(text, at + 1).group()
            unit = "  " if "\n" in gap else ""
            step = gap[gap.rfind("\n") + 1:] if "\n" in gap else ""
            shown = json.dumps(value, ensure_ascii=False, indent=2 if unit else None).replace("\n", "\n" + step)
            new = text[:at + 1] + (gap if members else gap or "") + f"{json.dumps(name)}: {shown}" + (
                "," + (gap or " ") if members else "") + text[at + 1 + len(gap) if members else at + 1:]
            break
        i, end = members[name]
        if last:
            start[name] = value
            new = text[:i] + json.dumps(value, ensure_ascii=False) + text[end:]
        elif not isinstance(start[name], dict):
            raise SettingsError(f"{name!r} isn't a block of settings")
        else:
            at, start = i, start[name]
    if _json(new) != want:
        raise SettingsError(f"{'.'.join(path)} can't be changed in this file; please write it in by hand")
    return new


# ---- the two parts -----------------------------------------------------------


def is_on(mind: Path, part: str) -> bool:
    """What the part itself goes by. Its settings file is broken: thinking counts as on, because then
    it does try to run, and fails; memory goes by its default."""
    if part == "thinking":
        try:
            return yaml_get((Path(mind) / MODEL_YML).read_text(encoding="utf-8"), "thinking", "enabled") not in (None, False)
        except FileNotFoundError:
            return False
        except (OSError, UnicodeDecodeError, SettingsError):
            return True
    if part == "memory":
        try:
            return json_get((Path(mind) / CONFIG_JSON).read_text(encoding="utf-8"), "memory_worker", "enabled") is not False
        except (OSError, UnicodeDecodeError, SettingsError):
            return True
    raise KeyError(part)


def write(path: Path, text: str) -> None:
    """Whole or not at all, through a link if it is one, with the rights the file had."""
    path = Path(os.path.realpath(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8", newline="")
        if path.exists():
            os.chmod(tmp, path.stat().st_mode & 0o777)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def read(path: Path) -> str:
    try:
        with open(path, encoding="utf-8", newline="") as fh:        # as it is, line ends too
            return fh.read()
    except UnicodeDecodeError as exc:
        raise SettingsError("the file isn't text") from exc


def as_before(mind: Path) -> None:
    """For a mind that comes from another computer: what ran there without a word goes on, as after an
    update (``migrations/0003``)."""
    model, config = Path(mind) / MODEL_YML, Path(mind) / CONFIG_JSON
    if model.exists() and yaml_get(read(model), "thinking", "enabled") is None:
        write(model, yaml_set(read(model), "thinking", "enabled", True))
    if config.exists():
        for key, value in (("enabled", True), ("tidying", "full")):
            if json_get(read(config), "memory_worker", key) is None:
                write(config, json_set(read(config), ("memory_worker", key), value))


def switch(mind: Path, part: str, on: bool) -> None:
    """Write it down. The part notices within a minute; a run that has begun is finished."""
    mind = Path(mind)
    if part == "thinking":
        path = mind / MODEL_YML
        if not path.exists():
            raise SettingsError(f"{path} isn't there: it says which model thinking uses")
        write(path, yaml_set(read(path), "thinking", "enabled", on))
    elif part == "memory":
        path = mind / CONFIG_JSON
        text = read(path) if path.exists() else "{\n}\n"
        write(path, json_set(text, ("memory_worker", "enabled"), on))
    else:
        raise KeyError(part)


# ---- how it is ---------------------------------------------------------------


def _last_events(log: Path, size: int = 512 * 1024) -> list[dict]:
    try:
        with open(log, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - size))
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and isinstance(event.get("ts"), (int, float)):
            out.append(event)
    return out


def state(mind: Path, state_dir: Path, part: str, *, now: Optional[float] = None) -> dict[str, Any]:
    """``{"on", "state", "last", "why"}``: ``off``, ``starting`` (on, and hasn't run yet), ``running``
    or ``failed``, when it last did something, and what is wrong, in a word of the program's."""
    now, mind = time.time() if now is None else now, Path(mind)
    on = is_on(mind, part)
    events = _last_events(Path(state_dir) / ("thinking.log" if part == "thinking" else "memory-worker.log"))
    last = events[-1]["ts"] if events else None
    out: dict[str, Any] = {"on": on, "state": "off", "last": last, "why": ""}
    if not on:
        return out
    if last is None or now - last > SILENT_S[part]:
        try:
            changed = (mind / (MODEL_YML if part == "thinking" else CONFIG_JSON)).stat().st_mtime
        except OSError:
            changed = 0.0
        young = now - changed < STARTING_S
        return {**out, "state": "starting" if young else "failed", "why": "" if young else "silent"}
    if part == "thinking":
        end = next((e for e in reversed(events) if e.get("event") in ("exception", "wake_end", "timeout")), None)
        # After an error the next run may have begun. It counts as well only once it is through.
        if end is not None and end["event"] == "exception":
            return {**out, "state": "failed", "why": str(end.get("type") or "error")[:60]}
    else:
        run = next((e for e in reversed(events) if e.get("event") == "memory_worker_heartbeat"), {})
        if run.get("stage_b_error") or run.get("stage_b_errors"):
            return {**out, "state": "failed", "why": str(run.get("stage_b_error") or "a note").split(":")[0][:60]}
    return {**out, "state": "running"}


# ---- by hand -----------------------------------------------------------------

SAYS = {"off": "off", "starting": "on, starting", "running": "on, running", "failed": "on, but not working"}


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="alice-parts", description="Switch Alice's thinking and memory on or off.")
    ap.add_argument("part", nargs="?", choices=PARTS)
    ap.add_argument("to", nargs="?", choices=("on", "off"))
    ap.add_argument("--mind", type=Path, default=os.environ.get("ALICE_MIND"), help=argparse.SUPPRESS)
    ap.add_argument("--state-dir", type=Path, default=Path.home() / ".local/state/alice/worker", help=argparse.SUPPRESS)
    ap.add_argument("--is-on", action="store_true", help=argparse.SUPPRESS)     # exit status 0: on, 3: off
    ap.add_argument("--as-before", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.mind is None:
        ap.error("where is Alice's mind? Set ALICE_MIND")
    if args.is_on:
        return 0 if is_on(args.mind, args.part) else 3
    try:
        if args.as_before:
            as_before(args.mind)
        elif args.to:
            switch(args.mind, args.part, args.to == "on")
            print({"thinking on": "Thinking is on. It begins within a few minutes, and uses your subscription also when you aren't talking to Alice.",
                   "thinking off": "Thinking is off. A thought that has begun is finished first.",
                   "memory on": "Memory is on. Notes that waited are filed within a few minutes.",
                   "memory off": "Memory is off. New notes aren't filed until you switch it on again; they are kept until then.",
                   }[f"{args.part} {args.to}"])
        else:
            for part in [args.part] if args.part else PARTS:
                print(f"{part}: {SAYS[state(args.mind, args.state_dir, part)['state']]}")
    except (SettingsError, OSError) as exc:
        print(f"alice-parts: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
