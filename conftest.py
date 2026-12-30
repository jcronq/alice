"""For every test in the repo, wherever its file is, and before any of our modules is loaded:
nothing of this machine's own Alice, and nobody outside.

Her mind, settings, sessions and keys are found from the home folder, so tests get an
empty one. Their child processes (consoles, browsers, Claude Code, gh) inherit it, and a
proxy that isn't there. Paths that are built into the code can't be opened: it goes on as
where there is no Alice. What a test itself asks is watched in ``tests/conftest.py``.
"""

import atexit
import importlib.util
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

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
    # The console restarts services in her container, by its name.
    os.environ["ALICE_CONSOLE_CONTAINER_RUNTIME"] = "alice-test-no-containers"

# What is hers can't be opened, called or connected to, from here or from a child process,
# and the paths of her state in our code point into the empty home.
_GUARD = str(Path(__file__).resolve().parent / "tests" / "live_guard")
if _GUARD not in os.environ.get("PYTHONPATH", "").split(os.pathsep):
    os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, [_GUARD, os.environ.get("PYTHONPATH")]))
if getattr(sys.modules.get("sitecustomize"), "ROOT", None) is None:       # else this Python loaded it as it started
    _spec = importlib.util.spec_from_file_location("sitecustomize", _GUARD + "/sitecustomize.py")
    sys.modules["sitecustomize"] = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(sys.modules["sitecustomize"])


@pytest.fixture(autouse=True)
def _no_live_state():
    """A test that tries to touch the running Alice fails, though the attempt was refused and
    the code took it calmly (``tests/live_guard/sitecustomize.py``)."""
    guard = sys.modules["sitecustomize"]
    # What the code takes for her state, and what was tried: empty for each test.
    shutil.rmtree(guard.own(), ignore_errors=True)
    tried = guard.record()
    yield
    if tried.exists():
        what = sorted(set(tried.read_text().splitlines()))
        tried.unlink()
        pytest.fail(f"the test touched the live Alice: {what}", pytrace=False)
