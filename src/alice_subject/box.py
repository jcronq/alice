"""What a subject agent can reach. Her whole harness runs in it, with everything it starts (:mod:`.box_launch`).

She writes in her own folder and nowhere else. She reads that, the copy of the subject's repository, and the system's
programs; the vault at home, other agents, keys, sessions and settings aren't there for her. Whether she can write in
the repository depends on who asked for what, so it is decided anew for each turn.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import shutil
import sys
from typing import Any, Iterable, Optional, Sequence
from urllib.parse import urlsplit

from .settings import Subject

_LAUNCH = pathlib.Path(__file__).with_name("box_launch.py")
_ETC = ("alternatives", "bash.bashrc", "ca-certificates", "ca-certificates.conf", "debian_version", "fonts", "gai.conf", "group", "host.conf", "hosts", "ld.so.cache",
        "ld.so.conf", "ld.so.conf.d", "localtime", "mime.types", "nsswitch.conf", "os-release", "passwd", "protocols",
        "resolv.conf", "services", "ssl", "timezone")
_SYSTEM = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/opt", *(f"/etc/{n}" for n in _ETC),
           # Not /proc as a whole: the command lines of the others are in it, with what they say to whom.
           *(f"/proc/{n}" for n in ("cpuinfo", "filesystems", "loadavg", "meminfo", "stat", "uptime", "version", "sys")),
           "/sys/devices/system/cpu", "/sys/fs/cgroup", "/dev/urandom", "/dev/random", "/dev/zero")
_FROM_HOME = ("uv", "uvx")
#: What the model's side needs from outside, by the beginning of the name. Nothing else of the environment gets in.
_KEEP = ("ANTHROPIC_", "CLAUDE_AGENT_SDK_", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_SDK_",
         "LANG", "LC_", "TZ", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY")


class BoxError(RuntimeError):
    """The box can't be built. Nothing may be started without it."""


def claude() -> str:
    """The program itself, wherever it is installed."""
    import claude_agent_sdk

    bundled = pathlib.Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
    found = str(bundled) if bundled.is_file() else shutil.which("claude")
    if not found:
        raise BoxError("Claude Code isn't installed")
    return os.path.realpath(found)


class Box:
    def __init__(self, subject: Subject) -> None:
        self.subject = subject
        self.root = subject.box
        self.repo = self.root / "repo"
        #: Copy of the repository on the server. Only code outside the box writes there.
        self.mirror = subject.kept / "mirror.git"
        self._run_dir = subject.kept / "run"
        #: Programs from somebody's home folder, which itself stays closed.
        self._bin = subject.kept / "bin"

    @property
    def config_dir(self) -> pathlib.Path:
        """Her sessions, in place of ``~/.claude``."""
        return self.root / "session"

    def make(self) -> None:
        for folder in (self.subject.vault, self.repo, self.root / "home", self.root / "tmp", self.root / "scratch",
                       self.config_dir, self._run_dir, self._bin):
            folder.mkdir(parents=True, exist_ok=True)
        for name in _FROM_HOME:
            link = self._bin / name
            link.unlink(missing_ok=True)
            if found := shutil.which(name):
                link.symlink_to(os.path.realpath(found))
        for folder in (self.subject.folder, self.root, self.subject.kept):
            folder.chmod(0o700)

    def _limits(self, command: Sequence[str], changes: bool) -> dict[str, Any]:
        write = [self.subject.vault, self.root / "home", self.root / "tmp", self.root / "scratch", self.config_dir]
        ports = set(self.subject.ports)
        if base := os.environ.get("ANTHROPIC_BASE_URL"):
            url = urlsplit(base)
            ports.add(url.port or (443 if url.scheme == "https" else 80))
        path = [str(self._bin), str(pathlib.Path(sys.executable).parent), "/usr/local/bin", "/usr/bin", "/bin"]
        return {
            "command": list(command),
            "write": [str(p) for p in (*write, *([self.repo] if changes else []))],
            "read": [*_SYSTEM, command[0], sys.base_prefix, sys.prefix, str(self.root), str(self.mirror), str(self._bin),
                     *(os.path.realpath(p) for p in self._bin.glob("*"))],
            "ports": sorted(ports),
            "keep": list(_KEEP),
            "env": {
                "PATH": ":".join(path), "HOME": str(self.root / "home"), "TMPDIR": str(self.root / "tmp"),
                "CLAUDE_CONFIG_DIR": str(self.config_dir), "CLAUDE_CODE_TMPDIR": str(self.root / "tmp"),
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1", "TERM": "dumb",
                "GIT_AUTHOR_NAME": f"agent for {self.subject.name}", "GIT_AUTHOR_EMAIL": "agent@localhost",
                "GIT_COMMITTER_NAME": f"agent for {self.subject.name}", "GIT_COMMITTER_EMAIL": "agent@localhost",
                # /etc/gitconfig can't be read in here, and git gives up over that where there is one.
                "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1",
            },
        }

    def launcher(self, command: Sequence[str], *, changes: bool = False, name: str = "harness") -> str:
        """A program that is ``command`` in the box. ``changes``: the repository can be written."""
        limits, script = self._run_dir / f"{name}.json", self._run_dir / name
        limits.write_text(json.dumps(self._limits(command, changes)), encoding="utf-8")
        script.write_text(f'#!/bin/sh\nALICE_SUBJECT_BOX="{limits}" exec "{sys.executable}" -IB "{_LAUNCH}" "$@"\n', encoding="utf-8")
        script.chmod(0o700)
        return str(script)

    async def run(self, *command: str, cwd: Optional[pathlib.Path] = None, changes: bool = True, seconds: float = 300,
                  name: str = "command") -> tuple[int, str]:
        """One command in the box: for everything that touches files she can write. Its exit code and what it said."""
        found = shutil.which(command[0])
        if not found:
            raise BoxError(f"{command[0]} isn't installed")
        proc = await asyncio.create_subprocess_exec(
            self.launcher([os.path.realpath(found) if command[0] != "git" else found], changes=changes, name=name), *command[1:],
            cwd=str(cwd or self.root), stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), seconds)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return -1, "it took too long"
        return proc.returncode or 0, out.decode("utf-8", "replace")

    async def test(self, never: Iterable[pathlib.Path]) -> None:
        """Tries it. Raises :class:`BoxError` unless the kernel really holds her in."""
        checks = ["import os,socket,sys", f"open({str(self.root / 'scratch' / 'try')!r},'w').write('x')", "bad=[]"]
        for path in never:
            checks.append(f"\ntry: (os.listdir if os.path.isdir({str(path)!r}) else open)({str(path)!r}); bad.append({str(path)!r})\nexcept OSError: pass")
        checks.append("\ntry: socket.socket(socket.AF_UNIX); bad.append('unix sockets')\nexcept OSError: pass")
        checks.append("\ntry:\n s=socket.socket(); s.settimeout(2); s.connect(('127.0.0.1',9)); bad.append('any port')"
                      "\nexcept PermissionError: pass\nexcept OSError: bad.append('any port')")
        checks.append("\nprint('OUT:'+','.join(bad))")
        code, said = await self.run("python3", "-I", "-c", "\n".join(checks), name="test")
        if code != 0 or "OUT:" not in said:
            raise BoxError(f"the box can't be built here: {said.strip()[-300:]}")
        if left := said.split("OUT:")[1].strip():
            raise BoxError(f"the box leaks: {left}")
