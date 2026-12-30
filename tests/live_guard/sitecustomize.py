"""Keeps a test off this machine's running Alice, in its own process and in the Python ones it starts.

On 30 December 2026 a test let the turn runner write the real ``/state/worker/reload-requested``.
She restarted in the middle of a conversation, and eight workers were lost. So whatever is hers
can't be opened, called or connected to from a test, and a test that tries fails at its end, also
when the code swallows the error (``_no_live_state`` in the ``conftest.py`` at the top).

Python loads a module of this name by itself when it starts; the ``conftest.py`` at the top puts
this folder on ``PYTHONPATH``. A shell script a test runs is not watched inside: only its command is.
"""

import os
import re
import sys
from pathlib import Path

ROOT = str(Path(__file__).resolve().parents[2])
# Paths built into the code. It goes on as where there is no Alice; nobody is told.
QUIET = ("/home/alice/alice-mind", "/home/alice/.alice-secrets", "/home/alice/.claude", "/home/alice/.claude.json",
         "/state/calls", "/state/text")
# What she runs on: requests to restart, logs, locks, the lists of workers, what was sent.
STATE = ("/state/worker", "/state/daemon", "/run/service")
# On this machine, but hers: signal-cli, the status site, the model gateway, the smart home's broker.
PORTS = {8080, 8095, 4000, 1883}
COMMANDS = {"signal-cli", "notify", "s6-svc", "s6-rc"}
OPENS = {"open", "os.listdir", "os.scandir", "os.mkdir", "os.remove", "os.rename", "os.link", "os.symlink", "os.truncate",
         "os.utime", "os.chmod", "os.rmdir", "shutil.rmtree", "shutil.copyfile", "shutil.move", "sqlite3.connect"}
_IN_A_COMMAND = re.compile(r"(?<![\w.])(?:%s)(?:/[^\s'\";|&<>()]*)?" % "|".join(STATE))


def under(path: str, tops: tuple) -> bool:
    return any(path == top or path.startswith(top + "/") for top in tops)


def is_state(path: str) -> bool:
    """Hers, and not the working copy that is being tested, or its Python: they may lie in there too."""
    path = os.path.normpath(path)
    return under(path, STATE) and not under(path, (ROOT, sys.prefix, sys.base_prefix))


def record() -> Path:
    """Where this process of the test run, and what it starts, writes down what was tried."""
    return Path(os.environ["ALICE_TEST_HOME"]) / f"touched-{os.environ.get('PYTEST_XDIST_WORKER', 'main')}"


def refuse(what: str) -> None:
    try:
        with record().open("a") as f:
            f.write(what.replace("\n", " ")[:300] + "\n")
    except (OSError, KeyError):
        pass
    raise PermissionError(13, "a test on the live Alice", what[:300])


def keep_out(event: str, args: tuple) -> None:
    if event in OPENS:
        for given in args[:2]:
            if isinstance(given, (str, bytes, os.PathLike)):
                path = os.fsdecode(given)
                if under(path, QUIET):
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
        if words and os.path.basename(words[0]) in COMMANDS and "/tmp" not in words[0]:
            refuse(" ".join(words))
        for w in words:
            if any(is_state(p) for p in _IN_A_COMMAND.findall(w)):
                refuse(w)


if "ALICE_TEST_HOME" in os.environ:
    sys.addaudithook(keep_out)
