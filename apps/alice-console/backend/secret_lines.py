"""Changing one value in a YAML or env file and leaving every other byte alone.

A YAML library would drop comments or choke on compose's own tags, and the host's
plain Python has none. This understands what our files are made of, block mappings
of simple values, and says no to the rest (:class:`Unclear`) instead of guessing.
Errors name places, never values.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

_KEY = re.compile(r"""(?P<key>"[^"\\]*"|'[^']*'|[^\s#'"\[\]{},&*!|>%@`:-][^\s:]*(?::[^\s:]+)*)[ \t]*:(?=\s|$)[ \t]*(?P<rest>.*)$""")
_NUMBER = re.compile(r"[-+]?(0[xob][\da-f_]+|[\d_.,]+(e[-+]?\d+)?|\.inf|\.nan)", re.I)
_PLAIN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./+=@-]*")
_WORDS = {"true", "false", "null", "yes", "no", "on", "off", "y", "n"}


class Unclear(Exception):
    """The file isn't laid out in a way this can change safely."""


@dataclass
class Leaf:
    path: tuple[str, ...]       # "[]" for an item of a list
    line: int                   # index of the line
    indent: int
    value: str | None           # None: there is something here that isn't a simple value
    span: tuple[int, int]       # where the value stands in its line, quotes included
    style: str                  # "", "'" or '"'


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _blank(line: str) -> bool:
    s = line.strip()
    return not s or s.startswith("#") or s in ("---", "...")


def _scalar(rest: str) -> tuple[str | None, int, str]:
    """``(value, length in the line, style)`` of what stands after the colon."""
    if rest[:1] == '"':
        m = re.match(r'"(?:[^"\\]|\\.)*"', rest)
        try:
            v = json.loads(m.group(0)) if m else None
        except ValueError:
            v = None
        return v, len(m.group(0)) if m else 0, '"'
    if rest[:1] == "'":
        m = re.match(r"'(?:[^']|'')*'", rest)
        return (m.group(0)[1:-1].replace("''", "'"), len(m.group(0)), "'") if m else (None, 0, "'")
    if rest[:1] in "[{|>*&!%@`" and rest:
        return None, 0, ""
    bare = re.split(r"\s+#", rest, maxsplit=1)[0].rstrip() if not rest.startswith("#") else ""
    return bare, len(bare), ""


def leaves(text: str) -> list[Leaf]:
    """Every simple value with its path. A mapping's own line isn't among them."""
    lines, out = text.splitlines(), []
    stack: list[tuple[int, str]] = []
    skip: int | None = None                 # inside something deeper than this indent that isn't ours
    for i, line in enumerate(lines):
        if _blank(line):
            continue
        if "\t" in line[:len(line) - len(line.lstrip())]:
            raise Unclear("tabs at the beginning of a line")
        ind, body, base = _indent(line), line.strip(" "), 0
        if skip is not None:
            if ind > skip:
                continue
            skip = None
        while stack and stack[-1][0] >= ind + (body.startswith("-") and stack[-1][1] != "[]"):
            stack.pop()
        base = ind
        while body.startswith("- ") or body == "-":
            while stack and stack[-1][0] >= base and stack[-1][1] == "[]":
                stack.pop()
            stack.append((base, "[]"))
            rest = body[1:].lstrip(" ")
            base += len(body) - len(rest)
            body = rest
        path = tuple(k for _, k in stack)
        m = _KEY.match(body)
        if not m:
            if path and path[-1] == "[]":
                v, n, style = _scalar(body)
                out.append(Leaf(path, i, ind, v, (base, base + n), style))
                skip = ind if v is None else None
                continue
            raise Unclear(f"line {i + 1} isn't a name with a value")
        key = m["key"].strip("\"'") if m["key"][0] in "\"'" else m["key"]
        rest = m["rest"]
        tag = re.match(r"([&!][^\s]*\s*)+(?=#|$)", rest)     # "environment: !override", then the mapping
        v, n, style = ("", 0, "") if tag else _scalar(rest)
        at = base + m.start("rest")
        nxt = next((x for x in lines[i + 1:] if not _blank(x)), "")
        deeper = _indent(nxt) > base or (_indent(nxt) == base and nxt.lstrip().startswith("- ") and not n)
        if deeper and not n and v == "":    # a mapping or list begins
            stack.append((base, key))
            continue
        if deeper:                          # goes on below: a block or folded value
            v, skip = None, base
        out.append(Leaf((*path, key), i, base, v, (at, at + n), style))
    return out


def names(text: str) -> list[str]:
    """The names in it, as ``a.b``; no values."""
    return list(dict.fromkeys(".".join(x.path) for x in leaves(text)))


def _match(path: tuple[str, ...], want: list[str]) -> bool:
    return len(path) == len(want) and all(w in ("*", p) for w, p in zip(want, path))


def split(path: str, text: str = "") -> list[str]:
    """``github.com.oauth_token`` as names: a name may have a dot in it if the file does."""
    top = [k for k in ("github.com",) if path.startswith(k + ".")]
    return [top[0], *path[len(top[0]) + 1:].split(".")] if top else path.split(".")


def find(text: str, path: str) -> list[Leaf]:
    want = split(path)
    return [x for x in leaves(text) if _match(x.path, want)]


def quoted(value: str, style: str = "") -> str:
    """``value`` as YAML, bare only where nobody can read it as something else."""
    if any(ord(c) < 32 or c in "\x7f\x85\u2028\u2029" for c in value):
        raise Unclear("the value has a line break or a control character in it")
    if not style and _PLAIN.fullmatch(value) and not _NUMBER.fullmatch(value) and value.lower() not in _WORDS \
            and not re.match(r"\d{4}-\d", value):
        return value
    if style == "'":
        return "'" + value.replace("'", "''") + "'"
    return json.dumps(value, ensure_ascii=False)


def put(text: str, path: str, value: str) -> str:
    """The text with ``value`` at every place ``path`` names (``*`` is any name)."""
    found = find(text, path)
    if not found:
        raise Unclear(f"there is no {path}")
    if len({x.path for x in found}) != len(found):
        raise Unclear(f"{path} is there twice")
    lines = text.splitlines(keepends=True)
    for x in found:
        if x.value is None:
            raise Unclear(f"{path} isn't a simple value")
        a, b = x.span
        line, new = lines[x.line], quoted(value, x.style)
        gap = " " if a and line[a - 1] == ":" else ""
        lines[x.line] = line[:a] + gap + new + line[b:]
    out = "".join(lines)
    if any(x.value != value for x in find(out, path)):      # what was written has to read back
        raise Unclear(f"{path} couldn't be changed")
    return out


def fresh(values: dict[str, str]) -> str:
    """A new file: ``{"a.b": value}`` as nested mappings."""
    tree: dict = {}
    for path, value in values.items():
        at = tree
        *front, last = split(path)
        for k in front:
            at = at.setdefault(k, {})
        at[last] = value

    def write(d: dict, ind: int) -> str:
        return "".join(f"{' ' * ind}{k}:\n{write(v, ind + 2)}" if isinstance(v, dict) else f"{' ' * ind}{k}: {quoted(v)}\n"
                       for k, v in d.items())
    return write(tree, 0)


# ─── env files ───────────────────────────────────────────────────────


def env_quoted(value: str) -> str:
    """For a file that a shell or compose reads: neither may take anything in it for its own."""
    if re.fullmatch(r"[A-Za-z0-9_./+=:@%,-]+", value):
        return value
    if "'" in value or any(ord(c) < 32 for c in value):
        raise Unclear("the value has a character in it that an env file can't hold")
    return f"'{value}'"


def _env_line(name: str) -> re.Pattern:
    return re.compile(rf"^(\s*(?:export\s+)?{re.escape(name)}=)(.*?)(\r?\n?)$")


def env_get(text: str, name: str) -> str | None:
    out = None
    for line in text.splitlines():
        if m := _env_line(name).match(line):
            v = m[2].strip()
            out = v[1:-1] if len(v) > 1 and v[0] == v[-1] and v[0] in "\"'" else v
    return out


def env_put(text: str, name: str, value: str, *, add: bool = False) -> str:
    """The text with ``name`` set wherever it has a value now; ``add``: also where it isn't there."""
    new, done, lines = env_quoted(value), False, text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        if (m := _env_line(name).match(line)) and m[2].strip().strip("\"'"):
            lines[i], done = m[1] + new + m[3], True
    if add and not done:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines.append(f"{name}={new}\n")
    return "".join(lines)


# ─── compose ─────────────────────────────────────────────────────────


def _is_literal(value: str | None) -> bool:
    return bool(value) and not value.startswith("$")


def compose_out(text: str, names_: list[str], env_file: str) -> tuple[str, dict[str, dict[str, str]]]:
    """Take ``names_`` out of each service's ``environment`` and let the service read
    ``env_file`` instead: ``(new text, {service: {name: the value that stood there}})``.
    A reference like ``${GH_TOKEN}`` stays."""
    took: dict[str, dict[str, str]] = {}
    while True:
        lines, hit = text.splitlines(keepends=True), None
        for x in leaves(text):
            if len(x.path) != 4 or x.path[0] != "services" or x.path[2] != "environment":
                continue
            name, value = (x.path[3], x.value) if x.path[3] != "[]" else ((x.value or "").partition("=")[::2])
            if name in names_ and value is None:
                raise Unclear(f"{name} at line {x.line + 1} isn't a simple value")
            if name in names_ and _is_literal(value):
                hit = (x, name, value)
                break
        if hit is None:
            break
        x, name, value = hit
        service = x.path[1]
        took.setdefault(service, {})[name] = value
        alone = sum(y.path[:3] == x.path[:3] for y in leaves(text)) == 1
        del lines[x.line]
        if alone:
            head = next(i for i in range(x.line - 1, -1, -1) if re.match(r"\s*environment\s*:", lines[i]))
            del lines[head]
        text = "".join(lines)
    for service in took:
        text = _with_env_file(text, service, env_file)
    return text, took


def _with_env_file(text: str, service: str, env_file: str) -> str:
    lines, item = text.splitlines(keepends=True), quoted(env_file)
    got = [x for x in leaves(text) if x.path[:3] == ("services", service, "env_file")]
    if any(x.value == env_file for x in got):
        return text
    if any(not x.value for x in got):
        raise Unclear(f"env_file of {service} isn't a simple list")
    if got and got[0].path[3:] == ():        # env_file: one
        x = got[0]
        pad, old = " " * (x.indent + 2), lines[x.line][x.span[0]:x.span[1]]
        lines[x.line] = f"{' ' * x.indent}env_file:\n{pad}- {old}\n{pad}- {item}\n"
    elif got:                               # the last one wins, so ours goes to the end
        last = got[-1]
        first = next(x for x in got if x.path[3] == "[]")
        if not lines[last.line].endswith("\n"):
            lines[last.line] += "\n"
        lines.insert(last.line + 1, f"{' ' * first.indent}- {item}\n")
    else:
        head = next((i for i, line in enumerate(lines) if _service_line(lines, i, service)), None)
        if head is None:
            raise Unclear(f"the service {service} isn't where it should be")
        nxt = next((x for x in lines[head + 1:] if not _blank(x)), "")
        ind = _indent(nxt) if _indent(nxt) > _indent(lines[head]) else _indent(lines[head]) + 2
        lines.insert(head + 1, f"{' ' * ind}env_file:\n{' ' * ind}  - {item}\n")
    out = "".join(lines)
    if not any(x.path[:3] == ("services", service, "env_file") and x.value == env_file for x in leaves(out)):
        raise Unclear(f"env_file of {service} couldn't be changed")
    return out


def _service_line(lines: list[str], i: int, service: str) -> bool:
    """Is line ``i`` the head of ``services: <service>:``?"""
    if not re.match(rf"\s+[\"']?{re.escape(service)}[\"']?\s*:", lines[i]):
        return False
    ind = _indent(lines[i])
    above = next((x for x in reversed(lines[:i]) if not _blank(x) and _indent(x) < ind), "")
    return bool(re.match(r"services\s*:", above))
