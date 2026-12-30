#!/usr/bin/env python3
"""Which test files can a change affect? For ``bin/test``; standard library only.

Every tracked (or new, unignored) file is a node. A file points at another when it

* imports it (Python, also inside functions, relative, and as a dotted name in a
  string: ``import_module("backend.main")``, ``"alice_speaking.daemon.x"``), or
* names it: a path or a file name in a string (Python) or anywhere in the text
  (JavaScript, HTML, shell, YAML …). The name of a folder stands for all in it.

A test file is affected when a changed file can be reached from it. Names are
matched generously: one that fits several files means all of them. So the answer
may be too large, and is meant to be. What it can't see is a name put together
while running; ``ALWAYS`` and ``EVERYTHING`` below are for what goes past it, and
``tests/test_affected_tests.py`` holds examples.
"""

from __future__ import annotations

import ast
import multiprocessing
import re
import subprocess
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# A change here can alter any test: run them all.
EVERYTHING = {
    "pyproject.toml", "uv.lock", "apps/alice-console/requirements-web.txt", ".python-version",
    "conftest.py", "tests/conftest.py", "bin/test", "scripts/affected_tests.py",
    "scripts/long_tests_first.py",
}
# Run on every change: they look at the whole tree, or are the quickest sign
# that nothing starts any more.
ALWAYS = {
    "tests/test_affected_tests.py",
    "tests/test_no_hardcoded_personae_literals.py",
    "tests/test_no_real_phone_numbers.py",
    "tests/test_daemon.py",
}
# These copy the whole tree and try the scripts at its top on it. None of the parts in
# OWN_PARTS runs in them (a recording showed it), so of those only a file that they
# name by its full path matters, and another test they import. The changelog they write
# themselves; test_alice_release.py reads the real one, and is chosen like any other.
WHOLE_TREE = {
    "tests/test_alice_update.py", "tests/test_autopush_created_date.py",
    "tests/test_install_scripts.py", "tests/test_replace_hooks.py",
}
RELEASE = "tests/test_alice_release.py"      # copies the tree as well
OWN_PARTS = ("src/", "apps/", "web_components/", "tests/", "docs/")
# Where a top-level module name may live.
IMPORT_ROOTS = ("src", "apps/alice-console", "apps/alice-console/scripts", "apps/alice-hostinfo",
                "apps/alice-llm-proxy", "", "tests", "scripts", "bin")
# Changing one matters to a test that names it.
PROSE = {".md", ".txt", ".jsonl", ".example"}
# What these name isn't run by whoever reads them.
DATA = {".yml", ".yaml", ".json", ".toml", ".service", ".j2", ".css"}
BINARY = {".png", ".wav", ".m4a", ".bmp", ".ico", ".gif", ".jpg", ".pdf", ".onnx", ".ttf", ".woff2", ".lock"}
TOKEN = re.compile(r"[A-Za-z0-9_.@-]+(?:/[A-Za-z0-9_.@-]+)*")
DOTTED = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+")
COMMENT = re.compile(r"^[ \t]*(?://|#(?!!)|\*|/\*)[^\n]*$|<!--.*?-->", re.M | re.S)
SHELL_IMPORT = re.compile(r"(?:-m|from|import)\s+([A-Za-z_][\w.]*)")


def is_test(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return name.startswith("test_") and name.endswith(".py")


class Graph:
    def __init__(self, root: Path, files: list[str], gone: list[str] = ()):
        self.root = root
        self.files = sorted(set(files) | set(gone))
        self.known = set(self.files)
        self.by_suffix: dict[str, set[str]] = defaultdict(set)
        self.folders: dict[str, set[str]] = defaultdict(set)
        self.stems: dict[str, set[str]] = defaultdict(set)
        for f in self.files:
            parts = f.split("/")
            self.stems[parts[-1].rsplit(".", 1)[0]].add(f)
            for i in range(len(parts)):
                self.by_suffix["/".join(parts[i:])].add(f)
            for end in range(2, len(parts)):      # "src" or "tests" alone says nothing
                for i in range(end):
                    self.folders["/".join(parts[i:end])].add(f)
        # Files it uses, and packages it only passes through (see _import).
        self.edges: dict[str, set[str]] = {}
        self.passed: dict[str, set[str]] = {}
        with multiprocessing.get_context("fork").Pool(8) as pool:      # a third of the time
            for f, edges, passed in pool.imap_unordered(self._one, self.files, chunksize=20):
                self.edges[f], self.passed[f] = edges, passed
        self._data_beside_modules()
        for f in self.files:
            self.edges[f].discard(f)

    # ─── one file ────────────────────────────────────────────────────────

    def _one(self, f: str) -> tuple[str, set[str], set[str]]:
        self.edges[f], self.passed[f] = set(), set()
        self._read(f)
        return f, self.edges[f], self.passed[f]

    def _read(self, f: str) -> None:
        path = self.root / f
        ext = path.suffix
        if f in ("bin/test", "scripts/affected_tests.py"):       # they name tests, and use none
            return
        if ext in PROSE | DATA | BINARY or path.name == "Dockerfile" or not path.is_file() or path.is_symlink():
            return
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return
        if ext == ".py" or text.startswith("#!/usr/bin/env python3"):
            try:
                return self._python(f, ast.parse(text))
            except SyntaxError:
                pass
        self._text(f, COMMENT.sub("", text))

    def _python(self, f: str, tree: ast.AST) -> None:
        skip = set()        # docstrings, parts of a path, imports for the type checker
        paths, strings = [], []
        nodes = []
        todo: list[ast.AST] = [tree]
        while todo:
            node = todo.pop()
            nodes.append(node)
            if isinstance(node, ast.If) and "TYPE_CHECKING" in ast.dump(node.test):
                todo += node.orelse
            else:
                todo += ast.iter_child_nodes(node)
        for node in nodes:
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
                skip.add(id(node.value))
            elif isinstance(node, ast.Import):
                for a in node.names:
                    self._import(f, a.name)
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level:
                    top = "/".join(f.split("/")[:-node.level])
                    self._from(f, "/".join([top, *base.split(".")]).strip("/"), node.names)
                else:
                    for found in self._places(f, base):
                        self._from(f, found, node.names)
            elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) and id(node) not in skip:
                parts, at = [], node            # ROOT / "apps" / "console" / "main.py"
                while isinstance(at, ast.BinOp) and isinstance(at.op, ast.Div):
                    skip.add(id(at))
                    if isinstance(at.right, ast.Constant) and isinstance(at.right.value, str):
                        parts.insert(0, at.right.value)
                        skip.add(id(at.right))
                    elif parts:                 # / name / "x": what is left of it is its own path
                        paths.append("/".join(parts))
                        parts = []
                    at = at.left
                paths.append("/".join(parts))
            elif isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")) in (
                    "join", "joinpath", "Path", "PurePath", "with_name"):
                words = [a.value for a in node.args if isinstance(a, ast.Constant) and isinstance(a.value, str)]
                paths.append("/".join(words))
        strings = [n.value for n in nodes
                   if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in skip]
        for path in paths:
            if path.strip("/."):
                self._name(f, path.strip("/"))
        for text in strings:
            # Outside tests, a text with spaces is a message or a prompt: it mentions.
            if is_test(f) or not re.search(r"\s", text):
                self._text(f, text)
            if (is_test(f) or "/scripts/" in f) and re.fullmatch(r"(?!__)\w+[_-][\w-]+", text):
                self.edges[f] |= self.stems.get(text, set())     # "verify_reply", for f"{name}.py"

    def _text(self, f: str, text: str) -> None:
        for m in SHELL_IMPORT.finditer(text):
            self._import(f, m.group(1), whole=True)
        for m in DOTTED.finditer(text):                          # a test may patch a.module.name
            self._import(f, m.group(0), whole=not is_test(f))
        for m in TOKEN.finditer(text):
            tok = m.group(0).strip(".").removeprefix("/")
            if "/" in tok or "." in tok:
                self._name(f, tok)

    def _data_beside_modules(self) -> None:
        """A template or prompt that nobody names is opened by a name put together while
        running: it belongs to the modules in its folder, or in the nearest above."""
        named = set().union(*(self.edges[f] for f in self.files if not is_test(f)))
        modules = defaultdict(set)
        for f in self.files:
            if f.endswith(".py") and not is_test(f):
                modules[f.rpartition("/")[0]].add(f)
        for f in self.files:
            if f.startswith("src/") and Path(f).suffix in PROSE | DATA | BINARY and f not in named:
                folder = f.rpartition("/")[0]
                while folder and folder not in modules:
                    folder = folder.rpartition("/")[0]
                for m in modules.get(folder, ()):
                    self.edges[m].add(f)

    # ─── names to files ──────────────────────────────────────────────────

    def _name(self, f: str, tok: str) -> None:
        while tok.startswith(("../", "./")):
            tok = tok.split("/", 1)[1]
        while tok:                              # "/static/app.js", "$ROOT/bin/task"
            hits = self.by_suffix.get(tok) or self.folders.get(tok)
            if hits:
                self.edges[f] |= self._nearest(f, hits) if "/" not in tok else hits
                return
            tok = tok.partition("/")[2]
            if "/" not in tok and "." not in tok:               # /api/push/test isn't bin/test
                return

    @staticmethod
    def _nearest(f: str, hits: set[str]) -> set[str]:
        """A bare "main.py" that several folders have: from a test, all of them; from
        elsewhere, the closest ones in the same part of the tree, or one at the top."""
        if is_test(f) or len(hits) == 1:
            return hits
        here = f.split("/")[:-1]

        def shared(g: str) -> int:
            n = 0
            for a, b in zip(here, g.split("/")):
                if a != b:
                    break
                n += 1
            return n
        best = max(map(shared, hits))
        if best < min(2, len(here)):
            return {g for g in hits if "/" not in g}
        return {g for g in hits if shared(g) == best}

    def _module_file(self, path: str) -> str | None:
        return next((p for p in (f"{path}.py", f"{path}/__init__.py") if p in self.known), None)

    def _places(self, f: str, name: str) -> list[str]:
        """Where the module ``a.b`` may be: "src/a/b" …"""
        here = f.rsplit("/", 1)[0] if "/" in f else ""
        parts = name.split(".")
        out = []
        for root in dict.fromkeys((here, *IMPORT_ROOTS)):
            top = f"{root}/{parts[0]}" if root else parts[0]
            if self._module_file(top) or (top in self.folders and "/" in top) or top in ("tests", "web_components"):
                out.append("/".join([top, *parts[1:]]))
        return out

    def _import(self, f: str, name: str, whole: bool = False) -> None:
        """``import a.b.c``: c, or the last of them that is a module. The packages on
        the way are only passed: Python runs their ``__init__``, but what that imports
        for others' convenience (all of ``alice_speaking``, say) just has to load,
        and the tests in ALWAYS show that it does."""
        for path in self._places(f, name):
            parts = path.split("/")
            for i in range(len(parts), 0, -1):
                hit = self._module_file("/".join(parts[:i]))
                if hit:
                    self.edges[f].add(hit)
                    if whole and (main := hit.replace("__init__", "__main__")) in self.known:
                        self.edges[f].add(main)            # python -m package
                    self._pass(f, parts[: i - 1])
                    break
                if whole:
                    break

    def _from(self, f: str, base: str, names: list[ast.alias]) -> None:
        subs = {a.name: self._module_file(f"{base}/{a.name}") for a in names}
        self.edges[f] |= {hit for hit in subs.values() if hit}
        own = self._module_file(base)
        if own and all(subs.values()):
            self.passed[f].add(own)
        elif own:
            self.edges[f].add(own)
        self._pass(f, base.split("/")[:-1])

    def _pass(self, f: str, parts: list[str]) -> None:
        for i in range(1, len(parts) + 1):
            init = "/".join([*parts[:i], "__init__.py"])
            if init in self.known:
                self.passed[f].add(init)

    # ─── the question ────────────────────────────────────────────────────

    def reached_from(self, start: str) -> set[str]:
        seen, passed, todo = {start}, set(), [start]
        while todo:
            f = todo.pop()
            passed |= self.passed[f]
            for g in self.edges[f] - seen:
                seen.add(g)
                todo.append(g)
        return seen | passed

    def tests(self) -> list[str]:
        return [f for f in self.files if is_test(f) and (self.root / f).is_file()
                and f.startswith(("tests/", "web_components/", "apps/"))]

    def affected(self, changed: list[str]) -> tuple[list[str], str]:
        """(test files, why it is all of them or "")."""
        tests = self.tests()
        for f in changed:
            if f in EVERYTHING or f.endswith("/conftest.py"):
                return tests, f"{f} can alter any test"
        reach = {t: self.reached_from(t) for t in tests}
        want = set(changed)
        for f in changed:
            told = f.startswith("docs/") or "/" not in f and Path(f).suffix in PROSE
            if not told and not any(f in r for r in reach.values()):
                return tests, f"no test is known to use {f}"
        own = all(f.startswith(OWN_PARTS) or "/" not in f and Path(f).suffix in PROSE for f in changed)
        out = []
        for t in tests:
            if t in WHOLE_TREE:
                text = (self.root / t).read_text(encoding="utf-8")
                chosen = not own or t in want or any("/" in f and f in text or is_test(f) and f in self.edges[t] for f in want)
            else:
                chosen = t in ALWAYS or bool(reach[t] & want) or not own and t == RELEASE
            if chosen:
                out.append(t)
        return out, ""


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout


def files_in(root: Path) -> list[str]:
    return git(root, "ls-files", "-co", "--exclude-standard", "-z").strip("\0").split("\0")
