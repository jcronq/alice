"""The shadow's shell, for both arms: commands that look really run, in
:mod:`.shell_box`, and nothing else does.

The model is told the truth: what may not run or be written says "Not available."
even where the command throws its errors away. Two things are ours: ``ps``
(processes as they are, but of their arguments only what can't be a secret), and
``status-chat``, by which Speaking answers in the console's chat, is made up like
her other messages.

Files are as they are now, not as they were in Speaking's turn;
:func:`named_files` finds those a command names, for the record.
"""

from __future__ import annotations

import asyncio
import glob
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Any, Collection, Mapping, Optional, Sequence

from . import confine, seccomp
from .withheld import without_keys

#: Nothing here can reach the network or start others by a name of its own. That
#: is for the honest answer; what holds even a hostile program is the box.
PROGRAMS = (
    "ls cat head tail grep rg fdfind find git wc sort uniq cut tr sed awk jq stat file date du diff cmp comm join "
    "basename dirname realpath readlink tac nl paste column fold fmt expand xargs seq expr printf echo test true false "
    "md5sum sha1sum sha256sum cksum strings xxd od hexdump base64 gzip zstd xz tree id whoami hostname uname uptime "
    "free nproc sleep timeout numfmt tsort shuf split pwd arch"
).split()
SECONDS = 30
AT_ONCE = 4
UNAVAILABLE = "Not available."
CHAT_SENT = "posted to chat"
_PATH = "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
_SCRIPT = pathlib.Path(__file__).with_name("shell_box.py")

# Functions for what is a script or needs a word more. The last line runs the
# command; where it has gone is told on descriptor 3.
_PRELUDE = r"""
egrep() { grep -E "$@"; }
fgrep() { grep -F "$@"; }
rg() { command rg -j4 "$@"; }
which() { type -P "$@"; }
timeout() { command timeout --foreground "$@"; }
status-chat() { echo 'CHAT_SENT'; }
PS_FUNCTION
trap 'pwd -P >&3' EXIT
eval "$1"
"""


@dataclass
class Ran:
    """What became of a command."""

    text: str = ""  # what it wrote
    cut: bool = False  # not all of it
    code: int = 0
    why: str = ""  # it was ended: "time", "memory", "output"
    #: Programs that did not run, files that were not written.
    unavailable: list[str] = field(default_factory=list)
    cwd: str = ""  # where it ended
    seconds: float = SECONDS  # it had

    @property
    def ending(self) -> str:
        return {"time": f"Command timed out after {self.seconds:g} seconds", "memory": "Command ended: out of memory",
                "output": "Command ended: too much output"}.get(self.why, "")


def _zone() -> str:
    """The clock the daemon shows. Only a zone's name can get through."""
    name = os.environ.get("TZ", "")
    known = re.fullmatch(r"[A-Za-z_]+(?:/[A-Za-z0-9_+-]+)*", name) and os.path.isfile(f"/usr/share/zoneinfo/{name}")
    return name if known else "UTC"


class Shell:
    def __init__(self, places: Sequence[str], *, bins: Sequence[str] = (), programs: Collection[str] = PROGRAMS) -> None:
        """``places``: where files may be read (what :func:`.policy.readable`
        withholds is withheld in them, too). ``bins``: where Speaking has more
        programs; they are found, and not available."""
        self._places = list(places)
        self._bins = list(bins)
        found = (shutil.which(p, path=_PATH) for p in programs)
        self._programs = sorted({os.path.realpath(p) for p in found if p})
        self._env = {
            "PATH": ":".join([_PATH, *self._bins]), "HOME": str(pathlib.Path.home()), "LANG": "C.UTF-8", "TZ": _zone(),
            "TERM": "dumb", "PAGER": "cat", "GIT_PAGER": "cat", "GIT_OPTIONAL_LOCKS": "0",
            # git gives up at a configuration it may not read, and the box lets it read neither.
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "MALLOC_ARENA_MAX": "2",
        }
        self._turns = asyncio.Semaphore(AT_ONCE)

    @staticmethod
    def available() -> bool:
        return confine.available() and seccomp.available() and os.path.exists("/usr/bin/bash")

    def _prelude(self, command: str) -> str:
        ps = ""
        if re.search(r"\bps\b", command):
            ps = f"ps() {{ printf '%s\\n' {shlex.quote(processes())}; }}"
        chat = "".join(f"{b}/status-chat() {{ status-chat; }}\n" for b in self._bins if re.fullmatch(r"[\w/.-]+", b))
        return chat + _PRELUDE.replace("CHAT_SENT", CHAT_SENT).replace("PS_FUNCTION", ps)

    async def run(self, command: str, cwd: str, seconds: Optional[float] = None) -> Optional[Ran]:
        """None: it could not be run safely, so it was not."""
        if not self.available() or "\0" in command:
            return None
        request = {
            "places": self._places, "programs": self._programs, "cwd": cwd, "env": self._env, "command": command,
            "prelude": self._prelude(command), "seconds": min(seconds or SECONDS, SECONDS),
        }
        async with self._turns:
            box = await asyncio.create_subprocess_exec(
                sys.executable, "-IB", str(_SCRIPT), env={}, cwd="/",
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            assert box.stdin and box.stdout
            try:
                box.stdin.write(json.dumps(request).encode() + b"\n")
                # It stays open: when it closes, also because we are gone, the box ends all.
                out = await asyncio.wait_for(box.stdout.read(), SECONDS + 20)
                answer = json.loads(out)
            except (OSError, ValueError, TimeoutError):
                return None
            finally:
                box.stdin.close()
                await box.wait()
        ran = _told(answer, self._programs)
        ran.seconds = request["seconds"]
        return ran


def _told(answer: Mapping[str, Any], programs: Collection[str]) -> Ran:
    cut = answer["cut"]
    text = without_keys(f"{answer['head']}\n[…]\n{answer['tail']}" if cut else answer["head"])

    def ours(line: str) -> bool:
        """bash's words for a program the box did not start."""
        said = re.fullmatch(r"bash: line \d+: (/\S+): Permission denied", line)
        return bool(said and os.path.basename(said[1]) in answer["refused"] and os.path.realpath(said[1]) not in programs)

    lines = [x for x in text.split("\n") if not ours(x)]
    text = "\n".join(lines).rstrip("\n")
    unwritten = [f"writing {name}" for name in answer["unwritten"]]
    unavailable = [*answer["refused"], *unwritten]
    said = [f"{name}: {UNAVAILABLE}" for name in unavailable]
    where = answer["notes"].strip("\n").split("\n")[-1]
    return Ran("\n".join([*([text] if text else []), *said]), cut, int(answer["code"]), answer["why"], unavailable, where)


# -- processes -----------------------------------------------------------------

_COLUMNS = "user=,pid=,ppid=,pcpu=,pmem=,vsz=,rss=,stat=,start=,time="
_TITLE = "USER         PID    PPID %CPU %MEM    VSZ   RSS STAT  STARTED     TIME COMMAND"


def shown(args: Sequence[str]) -> str:
    """A command line without anything that could be a key or somebody's words:
    the program, paths that exist, modules and the names of options."""
    out = [args[0].split(" ")[0][:120]] if args else []
    for before, arg in zip(args, args[1:]):
        name = arg.split("=")[0]
        if re.fullmatch(r"--[a-z][a-z-]{1,40}", name):
            out.append(name if name == arg else f"{name}=…")
        elif re.fullmatch(r"-[A-Za-z]", arg) or (before == "-m" and re.fullmatch(r"[a-z_][a-z_.]{1,60}", arg)):
            out.append(arg)
        elif arg.startswith("/") and len(arg) < 200 and os.path.exists(arg):
            out.append(arg)
        elif out[-1] != "…":
            out.append("…")
    return " ".join(out)


def processes() -> str:
    done = subprocess.run(["/usr/bin/ps", "-eo", _COLUMNS], capture_output=True, text=True, env={"LANG": "C.UTF-8"})
    lines = [_TITLE]
    for row in done.stdout.splitlines():
        pid = row.split()[1]
        try:
            raw = pathlib.Path(f"/proc/{pid}/cmdline").read_bytes()
            name = pathlib.Path(f"/proc/{pid}/comm").read_text().strip()
        except OSError:
            continue
        lines.append(f"{row} {shown(raw.decode('utf-8', 'replace').rstrip(chr(0)).split(chr(0))) if raw else f'[{name}]'}")
    return "\n".join(lines)


# -- files -----------------------------------------------------------------------


def named_files(command: str, cwd: str, limit: int = 200) -> list[str]:
    """Files a command names. Not those it finds by itself, as ``grep -r`` does."""
    try:
        words = shlex.split(command, comments=False)
    except ValueError:
        words = command.split()
    words = [os.path.expanduser(w.strip(";|&()<>\"'`")) for w in words]
    bases = [cwd, *(os.path.join(cwd, d) for w, d in zip(words, words[1:]) if w in ("cd", "-C"))]
    out: dict[str, None] = {}
    for word in words[:limit]:
        if not word or word.startswith("-") or len(word) > 1000 or "\0" in word:
            continue
        for base in bases:
            path = os.path.join(base, word)
            found = glob.glob(path)[:limit] if re.search(r"[*?\[]", word) and "**" not in word else [path]
            out.update((os.path.realpath(f), None) for f in found if os.path.isfile(f))
    return list(out)[:limit]
