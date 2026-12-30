"""Keeps a test off this machine's running Alice, in its own process and in the Python ones it starts.

On 30 December 2026 a test let the turn runner write the real ``/state/worker/reload-requested``.
She restarted in the middle of a conversation, and eight workers were lost. Others had been
writing her sign of life and her lists of workers for months. So:

* **Moved.** Paths of her state that are built into our code point into the tests' own home folder,
  from the moment a module is loaded (:class:`Mover`): constants, and defaults of functions and classes.
* **Refused.** What is hers all the same can't be opened, called or connected to (:func:`keep_out`),
  and a test that tries fails at its end, also when the code swallows the error (``_no_live_state`` in
  the ``conftest.py`` at the top).

Python loads a module of this name by itself when it starts; the ``conftest.py`` at the top puts
this folder on ``PYTHONPATH``. A shell script a test runs is not watched inside: only its command is.
"""

import functools
import importlib.machinery
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = str(Path(__file__).resolve().parents[2])
# Reading there is refused, and the code goes on as where there is no Alice; nobody is told. A test that writes there fails.
MIND = "/home/alice/alice-mind"
QUIET = (MIND, "/home/alice/.alice-secrets", "/home/alice/.claude", "/home/alice/.claude.json",
         "/state/calls", "/state/text")
# What she runs on: requests to restart, logs, locks, the lists of workers, what was sent.
STATE = ("/state/worker", "/state/daemon", "/run/service")
# On this machine, but hers: signal-cli, the status site, the model gateway, the smart home's broker.
PORTS = {8080, 8095, 4000, 1883}
COMMANDS = {"signal-cli", "notify", "s6-svc", "s6-rc"}
OPENS = {"open", "os.listdir", "os.scandir", "os.mkdir", "os.remove", "os.rename", "os.link", "os.symlink", "os.truncate",
         "os.utime", "os.chmod", "os.rmdir", "shutil.rmtree", "shutil.copyfile", "shutil.move", "sqlite3.connect"}
_WRITES = os.O_WRONLY | os.O_RDWR | os.O_CREAT
# Asked now: later the process may have shut itself in.
_TMP = os.path.realpath(tempfile.gettempdir())
_READS = {"os.listdir", "os.scandir"}
_IN_A_COMMAND = re.compile(r"(?<![\w.])(?:%s)/[^\s'\";|&<>()]+" % "|".join(STATE))
_RUNS = re.compile(r"(?:^|[;&|(\n]\s*|\bexec\s+)(?:signal-cli|s6-svc)\s")


def under(path: str, tops: tuple) -> bool:
    return any(path == top or path.startswith(top + "/") for top in tops)


def is_state(path: str) -> bool:
    """Hers, and not the working copy that is being tested, or its Python: they may lie in there too."""
    path = os.path.normpath(path)
    return under(path, STATE) and not under(path, (ROOT, sys.prefix, sys.base_prefix))


def moved(value: object) -> object:
    """The same, with paths of her state in the tests' own folder."""
    if isinstance(value, (str, Path)):
        path = os.fspath(value)
        if not re.search(r"\s", path) and (path.startswith("/state/") and is_state(path) or under(path, (MIND + "/inner",))):
            return type(value)(f"{own()}{path}")
    elif type(value) in (tuple, list, set, frozenset):
        new = type(value)(moved(v) for v in value)
        return new if new != value else value
    elif type(value) is dict:
        new = {k: moved(v) for k, v in value.items()}
        return new if new != value else value
    return value


def move(thing: object, name: str) -> None:
    """All such paths that a module or class ``thing`` holds. ``name``: of the module."""
    for key, value in list(vars(thing).items()):
        if key.startswith("__"):
            if key != "__init__":
                continue
        value = getattr(value, "__func__", value)                 # a static or class method
        if getattr(value, "__module__", None) == name and isinstance(value, type):
            move(value, name)
        elif hasattr(value, "__defaults__"):
            if value.__defaults__:
                value.__defaults__ = moved(value.__defaults__)
            if value.__kwdefaults__:
                value.__kwdefaults__ = moved(value.__kwdefaults__)
        elif (new := moved(value)) is not value:
            setattr(thing, key, new)


class Mover:
    """Loads our modules as always, and then moves the paths in them."""

    @staticmethod
    def find_spec(name: str, path: object = None, target: object = None) -> object:
        spec = importlib.machinery.PathFinder.find_spec(name, path, target)
        if spec is None or not isinstance(spec.loader, importlib.machinery.SourceFileLoader):
            return None
        at = os.path.realpath(spec.origin or "")
        if not at.startswith((ROOT + "/src/", ROOT + "/apps/", ROOT + "/web_components/")):
            return None
        load = spec.loader.exec_module

        @functools.wraps(load)
        def exec_module(module: object) -> None:
            load(module)
            move(module, name)

        spec.loader.exec_module = exec_module
        return spec


def own() -> Path:
    """The folder of this process of the test run, and of what it starts: several share one home."""
    return Path(os.environ["ALICE_TEST_HOME"], "live", os.environ.get("PYTEST_XDIST_WORKER", "main"))


def record() -> Path:
    """Where is written down what was tried."""
    return own() / "touched"


def refuse(what: str) -> None:
    try:
        own().mkdir(parents=True, exist_ok=True)
        with record().open("a") as f:
            f.write(what.replace("\n", " ")[:300] + "\n")
    except (OSError, KeyError):
        pass
    raise PermissionError(13, "a test on the live Alice", what[:300])


def there(program: str, env: object) -> bool:
    """Is it a real one? A test may have put its own in place of it, or a name that doesn't exist."""
    at = shutil.which(program, path=(env if env is not None else os.environ).get("PATH", os.defpath))
    return at is not None and not under(os.path.realpath(at), (_TMP,))


def keep_out(event: str, args: tuple) -> None:
    if event in OPENS:
        for given in args[:2]:
            if isinstance(given, (str, bytes, os.PathLike)):
                path = os.fsdecode(given)
                if under(path, QUIET):
                    if event not in _READS and (event != "open" or (args[2] or 0) & _WRITES):
                        refuse(path)
                    raise PermissionError(13, "a test on the live Alice", path)
                if path.startswith("/") and is_state(path):
                    refuse(path)
    elif event == "socket.connect":
        to = args[1]
        if isinstance(to, tuple) and len(to) > 1 and to[1] in PORTS and str(to[0]) in ("127.0.0.1", "::1", "localhost", "0.0.0.0"):
            refuse(f"{to[0]}:{to[1]}")
    elif event == "subprocess.Popen":
        given = args[1] if isinstance(args[1], (list, tuple)) else [args[1]]
        words = [os.fsdecode(w) for w in given if isinstance(w, (str, bytes, os.PathLike))]
        if not words or not there(words[0], args[3]):
            return
        if os.path.basename(words[0]) in COMMANDS:
            refuse(" ".join(words))
        for w in words:
            if any(is_state(p) for p in _IN_A_COMMAND.findall(w)) or "\n" not in w and _RUNS.search(w):
                refuse(w)


if "ALICE_TEST_HOME" in os.environ:
    sys.addaudithook(keep_out)
    sys.meta_path.insert(0, Mover)
