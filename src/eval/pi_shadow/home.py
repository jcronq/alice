"""The shadow's own directory, and what it takes over from Speaking.

Everything private stays in here: mode 0700, on the state volume, which is in
no git repository, not in the mind's backup and not in the vault.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import pathlib
import socket
import subprocess
import sys
from dataclasses import asdict, dataclass
from typing import Any, Iterator, Optional

from alice_speaking.domain.principals import load as load_principals
from alice_speaking.signal_group import owner_principal_id
from core.config.personae import load as load_personae

from .events import TurnReader
from .harness import install_search, pi_limits, write_json
from .shell import Shell
from .withheld import within

BASE = pathlib.Path(os.environ.get("ALICE_SHADOW_DIR") or "/state/shadow")
EVENT_LOG = pathlib.Path("/state/worker/speaking.log")
SOCKET = "/state/alice.sock"
PI_VERSION = "1.11.0"
#: What llama-server gives each request (see :func:`write_registry`).
CONTEXT_WINDOW = 1_048_576


class SetupError(RuntimeError):
    """The shadow can't start. The text says what is missing."""


class Home:
    def __init__(self, base: pathlib.Path = BASE, sessions: Optional[pathlib.Path] = None) -> None:
        self.base = base
        self.run = base / "run"  # one turn's files, removed after it
        self.turns = base / "turns"
        self.bin = base / "bin"  # what pi searches with
        self.condensed = base / "condensed"  # one directory each time (:mod:`.condense`)
        self.agent = base / "pi-agent"  # pi's own config directory
        self.pi = base / f"pi-{PI_VERSION}"
        self.limits = base / "pi-limits.json"
        self.setup = base / "setup.json"
        self.state = base / "state.json"
        self.prints = base / "last-history.json"
        self.log = base / "runner.log"
        self.lock = base / "lock"
        self.batch = base / "batch.json"  # only while a batch runs (:mod:`.batch`)
        # Claude Code's name for the directory Speaking runs in.
        self.sessions = sessions or (
            pathlib.Path.home() / ".claude" / "projects" / "-state-worker-alice-skills-speaking"
        )

    def make(self) -> None:
        for path in (self.base, self.run, self.turns, self.condensed, self.agent):
            path.mkdir(parents=True, exist_ok=True)
            path.chmod(0o700)

    def append(self, record: dict[str, Any]) -> None:
        day = datetime.date.today().isoformat()  # so the last record is in the last file
        fd = os.open(self.turns / f"{day}.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8", errors="replace") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")

    def records(self) -> Iterator[dict[str, Any]]:
        for path in sorted(self.turns.glob("*.jsonl")):
            with path.open(encoding="utf-8") as fh:
                for line in fh:
                    yield json.loads(line)

    def environment(self) -> dict[str, str]:
        """For the runner's children: nothing of the container's but the basics,
        so no key or token can get into a shadow run."""
        keep = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "TZ") if k in os.environ}
        return {
            **keep,
            "PATH": f"{self.bin}:{keep.get('PATH', '/usr/bin:/bin')}",
            "PYTHONPATH": str(pathlib.Path(__file__).resolve().parents[2]),
            "PYTHONDONTWRITEBYTECODE": "1",
            "ALICE_PI_BIN": str(self.base / "pi"),
            "ALICE_PI_SESSION_DIR": str(self.run / "sessions"),
            "ALICE_PI_MCP_CONFIG": str(self.base / "no-mcp-servers.json"),
            "ALICE_PI_MODELS_JSON": str(self.agent / "models.json"),
            "PI_AGENT_DIR": str(self.agent),
            "PI_CODING_AGENT_DIR": str(self.agent),
        }


@dataclass
class Setup:
    """Speaking's tools and system prompt, as she had them when the shadow was
    started. Kept until the next start: a changed system prompt would make the
    model read the whole session again."""

    model: str
    model_url: str
    cwd: pathlib.Path
    mind: pathlib.Path
    tools: list[dict[str, Any]]
    system_prompt: str
    cue_runner: dict[str, Any]
    owner: str
    owner_name: str
    addresses: list[str]
    versions: dict[str, Any]

    def save(self, home: Home) -> None:
        write_json(home.setup, {**asdict(self), "cwd": str(self.cwd), "mind": str(self.mind)})

    @classmethod
    def load(cls, home: Home) -> "Setup":
        data = json.loads(home.setup.read_text())
        return cls(**{**data, "cwd": pathlib.Path(data["cwd"]), "mind": pathlib.Path(data["mind"])})

    def reader(self) -> TurnReader:
        return TurnReader(owner=self.owner, name=self.owner_name, addresses=self.addresses)


def ask_speaking(path: str = SOCKET) -> dict[str, Any]:
    """The daemon's read-only answer to ``{"type": "context"}``."""
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(10)
        sock.connect(path)
        sock.sendall(b'{"type": "context", "include_text": true}\n')
        with sock.makefile("rb") as lines:
            for line in lines:
                event = json.loads(line)
                if event["type"] == "context_snapshot":
                    return event["data"]
                if event["type"] in ("error", "done"):
                    break
    raise SetupError("the speaking daemon did not say what tools it has")


def prepare(home: Home) -> Setup:
    """Everything a run needs, written to ``home``. Changes nothing outside."""
    home.make()
    cli = home.pi / "node_modules/@earendil-works/pi-coding-agent/dist/cli.js"
    if not cli.is_file():
        raise SetupError(
            f"pi {PI_VERSION} is missing: npm install --ignore-scripts --prefix {home.pi} "
            f"@earendil-works/pi-coding-agent@{PI_VERSION}"
        )
    try:
        speaking = ask_speaking()
    except OSError as exc:
        raise SetupError(f"the speaking daemon can't be reached ({type(exc).__name__})") from exc
    mind = pathlib.Path(speaking["mind_dir"])
    personae = load_personae(mind)
    book = load_principals(yaml_path=mind / "config" / "principals.yaml")
    owner_id = owner_principal_id(book, personae.user.name)
    owner = book.lookup_by_id(owner_id) if owner_id else None
    if owner is None:
        raise SetupError("the address book doesn't have the person the persona names as user")
    model, url = write_registry(home, mind)
    config = json.loads((mind / "config" / "alice.config.json").read_text())
    tools = [d for s in speaking["mcp_servers"].values() for d in s["tools"]]
    prompt = speaking["system_prompt"]["text"]
    setup = Setup(
        model=model,
        model_url=url,
        cwd=pathlib.Path(speaking["skills_cwd"]),
        mind=mind,
        tools=tools,
        system_prompt=prompt,
        cue_runner=config.get("speaking", {}).get("cue_runner") or {},
        owner=owner.id,
        owner_name=owner.display_name,
        addresses=[c.address for c in owner.channels if c.transport == "signal"],
        versions={
            "pi": PI_VERSION,
            "alice": _commit(),
            "speaking_model": speaking["model"],
            "pi_model": model,
            "system_prompt": hashlib.sha256(prompt.encode()).hexdigest()[:12],
            "tools": hashlib.sha256(json.dumps(tools, sort_keys=True).encode()).hexdigest()[:12],
        },
    )
    setup.save(home)
    port = int(url.split("://", 1)[1].split("/", 1)[0].rsplit(":", 1)[1])
    node = _which("node")
    write_json(
        home.limits,
        pi_limits(
            command=[node, str(cli)],
            write=[str(home.run), str(home.agent)],
            read=readable_places(home, setup),
            ports=[port],
            search=install_search(home.bin, node),
        ),
    )
    launcher = home.base / "pi"
    script = pathlib.Path(__file__).with_name("launch_pi.py")
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" -IB "{script}" "$@"\n')
    launcher.chmod(0o700)
    return setup


def write_registry(home: Home, mind: pathlib.Path) -> tuple[str, str]:
    """pi's model list for the shadow: the model thinking uses, by the same
    way, with the window the server really has and a name of its own in the
    proxy's list. The file thinking uses stays as it is."""
    known = json.loads((mind / "config" / "pi-models.json").read_text())["providers"]["llm-proxy"]
    model = {**known["models"][0], "contextWindow": CONTEXT_WINDOW}
    provider = {**known, "headers": {"x-alice-client": "pi-shadow", "x-alice-store": "off"}, "models": [model]}
    write_json(home.agent / "models.json", {"providers": {"llm-proxy": provider}})
    write_json(home.agent / "settings.json", {"httpIdleTimeoutMs": "disabled"})
    return f"llm-proxy/{model['id']}", known["baseUrl"]


def readable_places(home: Home, setup: Setup) -> list[str]:
    """What pi may open, for the kernel's lock. Not in it: keys, the config
    with passwords, and the logs that have Speaking's real answers."""
    user = pathlib.Path.home()
    state = setup.cwd.parents[1]
    return [
        *("/usr", "/lib", "/lib64", "/bin", "/etc", "/opt", "/proc/self", "/proc/meminfo"),
        *(str(p) for p in (home.pi, home.agent, home.run, pathlib.Path(__file__).parents[2])),
        *(str(user / n) for n in ("alice-tools", "work", ".gitconfig")),
        *_all_but(user / "alice", ".env", "data", "sandbox"),
        *_all_but(user / "alice" / "sandbox", ".env"),
        str(user / ".local/share/signal-cli/attachments"),
        *_all_but(setup.mind, "config", ".git", "inner"),
        *_all_but(setup.mind / "inner", "state", "status"),
        *_all_but(state, "speaking.log", "signal-reactions"),
    ]


def shell_for(home: Home, setup: Setup) -> Shell:
    """The same places, without the shadow's own directory (the proxy's key, and
    this very turn), Speaking's sessions (her real answer) and the login helpers
    in git's configuration."""
    user = pathlib.Path.home()
    never = [str(home.base), str(home.sessions), str(user / ".gitconfig"), str(user / ".claude")]
    places = [p for p in readable_places(home, setup) if not within(p, [*never, "/proc"])]
    return Shell(places, bins=[str(user / "alice" / "bin"), str(user / "alice-tools" / "bin")])


def _all_but(directory: pathlib.Path, *names: str) -> list[str]:
    if not directory.is_dir():
        return []
    return [str(p) for p in directory.iterdir() if not p.name.startswith(names)]


def _which(name: str) -> str:
    import shutil

    found = shutil.which(name)
    if not found:
        raise SetupError(f"{name} is not installed")
    return str(pathlib.Path(found).resolve())


def _commit() -> Optional[str]:
    here = pathlib.Path(__file__).parent
    done = subprocess.run(
        ["git", "-C", str(here), "describe", "--always", "--dirty"], capture_output=True, text=True
    )
    return done.stdout.strip() or None
