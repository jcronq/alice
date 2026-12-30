"""bin/test: which tests a change can affect, and when an earlier result counts."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import affected_tests as at  # noqa: E402


def write(root: Path, files: dict[str, str]) -> at.Graph:
    for name, text in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return at.Graph(root, sorted(files))


@pytest.mark.parametrize("how", [
    "import pkg.a", "from pkg import a", "from pkg.a import thing",
    "def test():\n    from pkg import a", "import importlib\nm = importlib.import_module('pkg.a')",
    "def test(monkeypatch):\n    monkeypatch.setattr('pkg.a.thing', 1)",
    "import subprocess, sys\nsubprocess.run([sys.executable, '-c', 'from pkg.a import thing'])",
    "import subprocess\nsubprocess.run('python -m pkg.a', shell=True)",
    "A = ROOT / 'src' / 'pkg' / 'a.py'", "A = 'src/pkg/a.py'", "A = SRC / 'a.py'", "A = os.path.join(SRC, 'a.py')",
    "import pkg.b", "from pkg import b",      # b imports a
])
def test_ways_to_use_a_module(tmp_path, how):
    g = write(tmp_path, {"src/pkg/__init__.py": "", "src/pkg/a.py": "thing = 1", "src/pkg/b.py": "from . import a",
                         "tests/test_it.py": how, "tests/test_other.py": "import json"})
    assert g.affected(["src/pkg/a.py"]) == (["tests/test_it.py"], "")


def test_through_a_shell_script_a_page_and_its_script(tmp_path):
    g = write(tmp_path, {
        "bin/tool": "#!/bin/sh\nexec python -m pkg.cli\n", "src/pkg/cli.py": "PAGE = HERE / 'static' / 'index.html'",
        "src/pkg/static/index.html": '<script src="/static/app.js"></script>',
        "src/pkg/static/app.js": "import './deep.js'", "src/pkg/static/deep.js": "",
        "tests/test_tool.py": "TOOL = ROOT / 'bin' / 'tool'",
    })
    assert g.affected(["src/pkg/static/deep.js"])[0] == ["tests/test_tool.py"]


def test_what_a_package_imports_for_convenience_is_not_what_a_test_of_a_part_uses(tmp_path):
    g = write(tmp_path, {
        "src/pkg/__init__.py": "from .big import Big", "src/pkg/big.py": "Big = 1", "src/pkg/part.py": "",
        "tests/test_part.py": "from pkg.part import x", "tests/test_big.py": "from pkg import Big",
    })
    assert g.affected(["src/pkg/big.py"])[0] == ["tests/test_big.py"]
    assert g.affected(["src/pkg/__init__.py"])[0] == ["tests/test_big.py", "tests/test_part.py"]


def test_when_it_cannot_tell_everything_runs(tmp_path):
    files = {"src/a.py": "", "src/lost.py": "", "tests/test_a.py": "import a", "tests/test_b.py": "", "docs/x.md": ""}
    g = write(tmp_path, files)
    everything = ["tests/test_a.py", "tests/test_b.py"]
    assert g.affected(["src/lost.py"]) == (everything, "no test is known to use src/lost.py")
    assert g.affected(["src/lost.py", "src/a.py"])[0] == everything
    assert g.affected(["uv.lock"])[0] == g.affected(["tests/conftest.py"])[0] == everything
    assert g.affected(["docs/x.md"]) == ([], "")
    (tmp_path / "src/prompt.md").write_text("")
    g = at.Graph(tmp_path, [*files, "src/prompt.md"])
    assert g.affected(["src/prompt.md"])[0] == ["tests/test_a.py"]       # beside a.py: a.py may open it
    # Deleted: whoever still names it.
    gone = at.Graph(tmp_path, [f for f in files if f != "src/a.py"], gone=["src/a.py"])
    (tmp_path / "src/a.py").unlink()
    assert gone.affected(["src/a.py"])[0] == ["tests/test_a.py"]


def test_tests_of_the_whole_tree_run_unless_only_its_own_parts_changed(tmp_path):
    g = write(tmp_path, {"src/a.py": "", "sandbox/run": "", "tests/test_a.py": "import a; b = 'sandbox/run'",
                         "tests/test_alice_update.py": ""})
    assert g.affected(["src/a.py"])[0] == ["tests/test_a.py"]
    assert g.affected(["sandbox/run"])[0] == ["tests/test_a.py", "tests/test_alice_update.py"]


@pytest.fixture(scope="module")
def repo() -> at.Graph:
    return at.Graph(ROOT, at.files_in(ROOT))


def test_the_fixed_lists_name_files_that_exist():
    files = set(at.files_in(ROOT))
    assert at.ALWAYS | at.WHOLE_TREE <= files
    assert at.EVERYTHING - files <= {".python-version"}


@pytest.mark.parametrize("changed, test", [
    ("web_components/alice_chat/src/turn-machine.js", "tests/test_alice_console_voice_playwright.py"),
    ("apps/alice-console/backend/calls/turn_driver.mjs", "tests/test_alice_console_calls.py"),
    ("apps/alice-console/frontend/nav.js", "tests/test_alice_console_reactions_playwright.py"),
    ("apps/alice-console/scripts/verify_reply.py", "tests/test_alice_console_voice_playwright.py"),
    ("src/status_site/cli.py", "tests/test_bug_fix_dispatcher.py"),
    ("src/alice_speaking/calls.py", "tests/test_signal_calls.py"),
])
def test_in_this_repo(repo, changed, test):
    assert test in repo.affected([changed])[0]


# ─── bin/test ────────────────────────────────────────────────────────────────


@pytest.fixture
def cmd(tmp_path, monkeypatch):
    """bin/test on a small repository of its own; pytest is only counted."""
    loader = SourceFileLoader("bin_test", str(ROOT / "bin" / "test"))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("bin_test", loader))
    loader.exec_module(mod)
    work = tmp_path / "repo"
    write(work, {"src/a.py": "", "src/b.py": "", "tests/test_a.py": "import a", "tests/test_b.py": "import b",
                 ".gitignore": "__pycache__/\n*.local\n"})

    def git(*args):
        subprocess.run(["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                       check=True, capture_output=True)
    git("init", "-q", "-b", "master")
    git("add", "-A")
    git("commit", "-qm", "one")
    git("update-ref", "refs/remotes/origin/master", "HEAD")
    mod.git, mod.work, mod.ran, mod.code = git, work, [], 0

    def ran(files, env):
        mod.ran.append(files)
        return mod.code, "2 passed"
    monkeypatch.setattr(mod, "ROOT", work)
    monkeypatch.setattr(mod, "pytest", ran)
    monkeypatch.setattr(mod, "versions", lambda env: "v1")
    monkeypatch.setattr(mod, "install_browser", lambda env: None)
    monkeypatch.setattr(os, "nice", lambda n: 0)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(sys, "argv", ["test"])
    return mod


BOTH = ["tests/test_a.py", "tests/test_b.py"]


def test_a_change_runs_its_tests_and_says_what_it_left_out(cmd, capsys):
    (cmd.work / "src/a.py").write_text("x = 1")          # not committed
    assert cmd.main() == 0
    assert cmd.ran == [["tests/test_a.py"]]
    assert "1 of 2 test files" in (said := capsys.readouterr().out) and "Left out" in said
    cmd.git("commit", "-qam", "two")                     # committed
    cmd.main()
    (cmd.work / "src/new.py").write_text("")             # a new file nobody uses
    cmd.main()
    assert cmd.ran[1:] == [["tests/test_a.py"], BOTH]


def test_nothing_changed_or_no_master_runs_everything(cmd, monkeypatch):
    cmd.main()
    cmd.git("update-ref", "-d", "refs/remotes/origin/master")
    (cmd.work / "src/a.py").write_text("x = 1")
    cmd.main()
    assert cmd.ran == [BOTH, BOTH]


def test_a_tree_that_passed_is_not_tested_twice(cmd, monkeypatch, capsys):
    (cmd.work / "src/a.py").write_text("x = 1")
    cmd.git("commit", "-qam", "two")
    monkeypatch.setattr(sys, "argv", ["test", "--all"])
    assert cmd.main() == cmd.main() == 0
    monkeypatch.setattr(sys, "argv", ["test"])           # fewer files than have passed
    assert cmd.main() == 0
    assert cmd.ran == [BOTH] and "passed them on" in capsys.readouterr().out


@pytest.mark.parametrize("what", ["failed", "fewer", "uncommitted", "ignored", "versions", "old", "edited meanwhile"])
def test_what_does_not_count_as_passed(cmd, monkeypatch, what):
    (cmd.work / "src/a.py").write_text("x = 1")
    cmd.git("commit", "-qam", "two")
    if what == "failed":
        cmd.code = 1
    if what == "edited meanwhile":
        plain = cmd.pytest
        monkeypatch.setattr(cmd, "pytest", lambda f, e: ((cmd.work / "src/a.py").write_text("x = 2"), plain(f, e))[1])
    assert cmd.main() == cmd.code
    if what == "fewer":
        monkeypatch.setattr(sys, "argv", ["test", "--all"])
    elif what == "uncommitted":
        (cmd.work / "src/a.py").write_text("x = 3")
    elif what == "ignored":
        (cmd.work / "config.local").write_text("")
    elif what == "versions":
        monkeypatch.setattr(cmd, "versions", lambda env: "v2")
    elif what == "old":
        for f in cmd.cache_dir().glob("*.json"):
            f.write_text(json.dumps([r | {"at": time.time() - 2 * cmd.REMEMBER_S} for r in json.loads(f.read_text())]))
    elif what == "edited meanwhile":
        cmd.git("checkout", "-q", "src/a.py")
    cmd.main()
    assert len(cmd.ran) == 2


def test_the_tests_get_only_what_is_named_of_the_environment(cmd, monkeypatch):
    monkeypatch.setenv("SOME_SETTING", "1")
    assert set(cmd.environment()) <= {*cmd.PASSED_ON, "ALICE_CONSOLE_VOICE", "PLAYWRIGHT_BROWSERS_PATH"}


def test_the_versions_are_those_of_ci():
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    assert (ROOT / "bin/test").read_text().split('PLAYWRIGHT = "')[1].split('"')[0] in ci


def test_long_tests_begin_first(monkeypatch, tmp_path):
    monkeypatch.setenv("ALICE_TEST_KNOWN", str(tmp_path / "known"))
    monkeypatch.setenv("ALICE_TEST_TOOK", str(tmp_path / "took"))
    import long_tests_first

    names = ["a", "b", "c", "d", "e"]                    # two processes: two tests, and three
    assert long_tests_first.order(names, {"d": 60.0, "b": 90.0, "gone": 99.0}, 2) == [1, 0, 3, 2, 4]
    assert long_tests_first.order(names, {}, 3) == [0, 1, 2, 3, 4]
    everything_long = long_tests_first.order(names, dict.fromkeys(names, 60.0), 2)
    assert sorted(everything_long) == [0, 1, 2, 3, 4]
    assert long_tests_first.order(names, {"a": 60.0}, 8) and long_tests_first.order([], {}, 8) == []
