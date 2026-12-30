"""For every test in the repo, wherever its file is, and before any of our modules is loaded:
nothing of this machine's own Alice, and nobody outside.

Her mind, settings, sessions and keys are found from the home folder, so tests get an
empty one. Their child processes (consoles, browsers, Claude Code, gh) inherit it, and a
proxy that isn't there. Paths that are built into the code can't be opened: it goes on as
where there is no Alice. What a test itself asks is watched in ``tests/conftest.py``.
"""

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

_MARK = "ALICE_TEST_HOME"
if _MARK not in os.environ:                    # else one of pytest-xdist's processes: its parent did it
    _real = Path.home()
    # What is only downloaded once, and holds nothing of anybody's.
    for _name, _at in (("UV_CACHE_DIR", ".cache/uv"), ("UV_PYTHON_INSTALL_DIR", ".local/share/uv/python"),
                       ("PLAYWRIGHT_BROWSERS_PATH", ".cache/ms-playwright")):
        os.environ.setdefault(_name, str(_real / _at))
    os.environ["HOME"] = os.environ[_MARK] = tempfile.mkdtemp(prefix="alice-test-home-")
    atexit.register(shutil.rmtree, os.environ["HOME"], ignore_errors=True)
    for _name in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "CLAUDE_CONFIG_DIR"):
        os.environ.pop(_name, None)
    for _name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        os.environ[_name] = os.environ[_name.lower()] = "http://127.0.0.1:4"       # nobody listens there
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = "localhost,127.0.0.1,127.0.0.2,::1,testserver,.test"
    # Her face, a little screen in the house, whose address is built in.
    os.environ["ALICE_FACE_URL"] = ""

_HERS = ("/home/alice/alice-mind", "/home/alice/.alice-secrets", "/home/alice/.claude", "/state/calls", "/state/text")
_OPENS = {"open", "os.listdir", "os.scandir", "os.mkdir", "os.remove", "os.rename", "sqlite3.connect"}


def _keep_out(event: str, args: tuple) -> None:
    if event in _OPENS and args and isinstance(args[0], (str, bytes, os.PathLike)):
        path = os.fsdecode(args[0])
        if path.startswith(_HERS):
            raise PermissionError(13, "a test on the live Alice", path)


sys.addaudithook(_keep_out)
