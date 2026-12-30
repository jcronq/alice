"""The two boxes of a turn for a home admin who isn't the owner, one in the other.

The outer one holds the harness. It keeps its own paths, so that the shared session goes on and the prompt cache with it, but of the home
folder it can open only what it needs: this session's folder, her instructions and her skills. The inner one holds whatever a turn runs or
opens: a work folder, the files that were sent, the notes this person may see, her public code, the system's programs, and two ports: the
hatch and the way to the web. No key, sign-in, transcript, setting or state of the daemon is in it.

Folders of a person, ``<state>/home-admin/<person>/``:

* ``box/`` what the inner box shows: ``work``, ``home``, ``tmp`` and ``jobs/<handle>`` to write in, ``sent``, ``notes``, ``out`` to read.
  Nothing in there can be put in the place of one of these folders, as ``box`` itself can't be written.
* ``kept/`` what only the daemon and the harness see: ``run/<turn>`` with the limits and the turn's token, ``seen``, ``tmp``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import pathlib
import re
import shutil
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional, Sequence
from urllib.parse import urlsplit

from alice_subject.box import _LAUNCH, _SYSTEM, BoxError, claude

HERE = pathlib.Path(__file__).resolve().parent
_SRC = HERE.parents[1]
FILE_BYTES = 2 << 30
#: Of the environment, by the beginning of the name: what the harness needs, and nothing that is a key to something else.
KEEP = ("ANTHROPIC_", "CLAUDE_", "CLAUDECODE", "DISABLE_", "ENABLE_", "MAX_", "BASH_DEFAULT_", "BASH_MAX_", "MCP_T", "SHELL", "USER", "LOGNAME", "HOME",
        "LANG", "LC_", "TZ", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALICE_SPEAKING_TURN", "ALICE_FORK")
KEEP_PI = ("ALICE_TOOL_BRIDGE_", "ALICE_PI_STEER", "PI_OFFLINE", "SHELL", "USER", "LOGNAME", "LANG", "LC_", "TZ", "ALICE_SPEAKING_TURN", "ALICE_FORK")
#: A turn's folder in ``run`` that nobody has taken away: the daemon was killed.
_OLD_S = 2 * 86400.0


def claude_home() -> pathlib.Path:
    return pathlib.Path(os.environ.get("CLAUDE_CONFIG_DIR") or pathlib.Path.home() / ".claude")


def project_folder(cwd: os.PathLike | str) -> pathlib.Path:
    """Where Claude Code keeps the sessions of this working folder."""
    return claude_home() / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", os.path.realpath(cwd))


@dataclass
class Place:
    """The folders of one person."""

    base: pathlib.Path

    def __post_init__(self) -> None:
        self.box, self.kept = self.base / "box", self.base / "kept"
        self.work, self.home, self.tmp, self.jobs = (self.box / n for n in ("work", "home", "tmp", "jobs"))
        self.sent, self.notes, self.out = (self.box / n for n in ("sent", "notes", "out"))
        self.seen, self.run, self.harness_tmp = (self.kept / n for n in ("seen", "run", "tmp"))

    def make(self) -> None:
        for folder in (self.work, self.home, self.tmp, self.jobs, self.sent, self.notes, self.out, self.seen, self.run, self.harness_tmp):
            folder.mkdir(parents=True, exist_ok=True)
        for folder in (self.base, self.box, self.kept):
            folder.chmod(0o700)

    def tidy(self) -> None:
        """What a daemon that was killed has left. The limits of a turn hold its token, good for nothing by then."""
        for old in self.run.iterdir() if self.run.is_dir() else ():
            with contextlib.suppress(OSError):
                if time.time() - old.stat().st_mtime > _OLD_S:
                    shutil.rmtree(old, ignore_errors=True)


@dataclass
class Turn:
    """The boxes of one turn, or of one job. ``env``: beside the usual, for the commands (the hatch's token, the way to the web)."""

    place: Place
    name: str
    ports: Sequence[int] = ()
    env: dict[str, str] = field(default_factory=dict)
    #: To read, beside what everybody has: her public code, her skills.
    read: Sequence[str] = ()
    #: The handle, for a job: it writes in a folder of its own and only reads the person's.
    job: str = ""

    def __post_init__(self) -> None:
        self.folder = self.place.run / re.sub(r"[^A-Za-z0-9_-]", "", self.name)
        self.shell = self.folder / "bash"
        self.work = self.place.jobs / self.job if self.job else self.place.work

    # -- the inner box ---------------------------------------------------------

    def _inner(self) -> dict[str, Any]:
        p = self.place
        write = [self.work, p.home, p.tmp] if self.job else [p.work, p.home, p.tmp, p.jobs]
        read = [*_SYSTEM, *map(str, (p.work, p.jobs, p.sent, p.notes, p.out)), str(HERE / "client"), str(HERE / "box_files.py"), *self.read]
        return {
            "cwd": str(self.work), "write": [str(x) for x in write], "read": read, "ports": sorted(self.ports), "file_bytes": FILE_BYTES,
            "env": {
                "PATH": f"{HERE / 'client'}:/usr/local/bin:/usr/bin:/bin", "HOME": str(p.home), "TMPDIR": str(p.tmp), "TERM": "dumb",
                "LANG": os.environ.get("LANG") or "C.UTF-8", "TZ": os.environ.get("TZ") or "", "PWD": str(self.work), "SHELL": "/bin/bash",
                "WORK": str(self.work), "SENT": str(p.sent), "NOTES": str(p.notes), "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1",
                "PYTHONDONTWRITEBYTECODE": "1", "NODE_USE_ENV_PROXY": "1", "NO_UPDATE_NOTIFIER": "1", **self.env,
            },
        }

    def make(self) -> str:
        """The shell of this turn: a program that takes the place of bash and locks itself in."""
        self.place.make()
        self.work.mkdir(exist_ok=True)
        self.folder.mkdir(mode=0o700, exist_ok=True)
        limits, source = self.folder / "shell.json", HERE / "box_shell.py"
        _private(limits, json.dumps(self._inner()))
        _private(self.shell, f"#!{sys.executable} -IB\nimport sys\nsys.argv[1:1] = [{str(limits)!r}]\nsource = {str(source)!r}\n"
                 "exec(compile(open(source).read(), source, 'exec'), {'__name__': '__main__', '__file__': source})\n", 0o700)
        if len(f"#!{sys.executable} -IB") > 250 or not os.access(self.shell, os.X_OK):
            raise BoxError("the shell can't be made here")           # the harness would take the real one instead
        return str(self.shell)

    def over(self) -> None:
        shutil.rmtree(self.folder, ignore_errors=True)

    async def run(self, *command: str, stdin: bytes = b"", seconds: float = 60.0, most: int = 64 << 20) -> tuple[int, bytes, str]:
        """A program in the inner box: exit code, what it wrote, and its errors."""
        proc = await asyncio.create_subprocess_exec(
            str(self.shell), "--", *command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            cwd="/", env={"LANG": "C.UTF-8"})
        try:
            out, err = await asyncio.wait_for(proc.communicate(stdin), seconds)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            with contextlib.suppress(ProcessLookupError):
                proc.kill()                                          # the guard sees it, and ends the rest
            await proc.wait()
            raise
        return proc.returncode or 0, out[:most], err.decode("utf-8", "replace")[-2000:]

    # -- the outer box ------------------------------------------------------------

    def _outer(self, command: Sequence[str], *, read: Iterable[str], write: Iterable[str], ports: Iterable[int], keep: Sequence[str],
               env: dict[str, str]) -> dict[str, Any]:
        # A lock inside another can only be tighter, so whatever a command may do, the harness may too.
        inner = self._inner()
        return {
            "command": list(command), "keep": list(keep), "ports": sorted({*ports, *inner["ports"]}),
            "write": [*inner["write"], str(self.place.harness_tmp), *write],
            "read": [*inner["read"], *map(str, (self.folder, self.place.seen, HERE, _SRC / "alice_subject", _SRC / "eval" / "pi_shadow")),
                     command[0], sys.executable, os.path.realpath(sys.executable), sys.base_prefix, sys.prefix, *read],
            "env": {"PATH": "/usr/local/bin:/usr/bin:/bin", "TERM": "dumb", "TMPDIR": str(self.place.harness_tmp), **env},
        }

    def harness(self, command: Sequence[str], **limits: Any) -> str:
        """A program that is the harness, in the outer box."""
        file, script = self.folder / "harness.json", self.folder / "harness"
        _private(file, json.dumps(self._outer(command, **limits)))
        _private(script, f'#!/bin/sh\nALICE_SUBJECT_BOX="{file}" exec "{sys.executable}" -IB "{_LAUNCH}" "$@"\n', 0o700)
        return str(script)

    def claude(self, cwd: pathlib.Path) -> str:
        conf, sessions = claude_home(), project_folder(cwd)
        for folder in (sessions, conf / "session-env"):
            folder.mkdir(parents=True, exist_ok=True)
        instructions = [str(f) for d in (pathlib.Path(cwd).resolve(), *pathlib.Path(cwd).resolve().parents)
                        for f in (d / "CLAUDE.md", d / "CLAUDE.local.md", d / ".claude" / "CLAUDE.md", d / ".claude" / "rules") if f.exists()]
        # Not there: the sign-in (it comes by environment), the settings with their hooks, and what other folders' sessions said.
        return self.harness(
            [claude()], write=[str(sessions), str(conf / "session-env")], ports=_model_ports(), keep=KEEP,
            read=[str(cwd), *instructions, *(str(conf / n) for n in ("CLAUDE.md", "skills", "rules", "output-styles")), str(_config_file(conf))],
            env={"CLAUDE_CODE_SHELL": str(self.shell), "CLAUDE_CODE_TMPDIR": str(self.place.harness_tmp), "DISABLE_AUTOUPDATER": "1",
                 "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"})


def _config_file(conf: pathlib.Path) -> pathlib.Path:
    return conf / ".claude.json" if os.environ.get("CLAUDE_CONFIG_DIR") else pathlib.Path.home() / ".claude.json"


def _model_ports() -> set[int]:
    if base := os.environ.get("ANTHROPIC_BASE_URL"):
        url = urlsplit(base)
        return {url.port or (443 if url.scheme == "https" else 80)}
    return {443}


def _private(path: pathlib.Path, text: str, mode: int = 0o600) -> None:
    path.unlink(missing_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "w", encoding="utf-8") as fh:
        fh.write(text)


__all__ = ["BoxError", "KEEP", "KEEP_PI", "Place", "Turn", "claude_home", "project_folder"]
