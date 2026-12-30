"""The service: every subject agent that is switched on. A process of its own, so that a restart of the household's
Alice doesn't touch them, nor the other way round.

    python -m alice_subject             run (the s6 service does this)
    python -m alice_subject check       try everything but the model, and say what is missing
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import pathlib
import signal
import socket
import sys
from typing import Optional

import uvicorn

from core.config import model as model_config
from core.config import personae
from core.config.auth import ensure_auth_env
from core.events import EventLogger

from . import people, server, settings, ticket
from .agent import SubjectAgent
from .box import Box, BoxError, claude
from .repo import Repo
from .settings import Settings, SettingsError, Subject
from .store import Requests

log = logging.getLogger("alice_subject")
LOOK_S = 30.0


def out_of_reach(mind: pathlib.Path, subject: Subject, others: Settings) -> list[pathlib.Path]:
    """Places the box is tried against before each start."""
    home = pathlib.Path.home()
    return [mind, subject.kept, *(o.folder for o in others.subjects.values() if o.name != subject.name), pathlib.Path("/proc"),
            *(home / n for n in (".claude", ".alice-secrets", ".ssh", ".config/gh", ".config/alice")), pathlib.Path("/state/worker")]


def model_for(mind: pathlib.Path) -> str:
    """The household's model, and its login put where Claude Code finds it."""
    spec = model_config.load(mind).speaking
    if spec.harness != "claude-code":
        raise BoxError(f"subject agents run on Claude Code only so far, and this household runs on {spec.harness}")
    ensure_auth_env(mode_hint=spec.backend, aws_region=spec.region, aws_profile=spec.profile, base_url=spec.base_url)
    if not any(os.environ.get(n) for n in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")):
        raise BoxError("there is no login for the model that could be passed on (CLAUDE_CODE_OAUTH_TOKEN or an API key)")
    try:
        config = json.loads((mind / "config" / "alice.config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        config = {}
    found = spec.model or (config.get("speaking") or {}).get("model") or ""
    if not found:
        raise BoxError("no model is named in model.yml")
    return found


def listen(path: pathlib.Path) -> socket.socket:
    with contextlib.suppress(FileNotFoundError):
        path.unlink()
    sock = socket.socket(socket.AF_UNIX)
    sock.bind(str(path))
    path.chmod(0o600)
    return sock


async def serve(subject: Subject, all_of_them: Settings, mind: pathlib.Path) -> None:
    """One agent, until it is cancelled."""
    box = Box(subject)
    box.make()
    events = EventLogger(subject.kept / "log.jsonl")
    await box.test(out_of_reach(mind, subject, all_of_them))
    requests, records = Requests(subject.kept / "requests"), people.Records(mind)
    agent = SubjectAgent(subject, requests, records, events, model=model_for(mind), name=personae.load(mind).agent.name)
    requests.on_new = agent.wake
    app = server.app(subject, requests, records, ticket.Checker(ticket.key(subject.kept), subject.name), events=events)
    web = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="off"))
    web.capture_signals = contextlib.nullcontext  # type: ignore[method-assign]  — stopping is decided here
    sock = listen(subject.socket)
    events.emit("subject_agent_started", agent=subject.name, waiting=len(requests.open()))
    line = asyncio.create_task(web.serve(sockets=[sock]))
    work = asyncio.create_task(agent.run())
    try:
        done, _ = await asyncio.wait({line, work}, return_when=asyncio.FIRST_COMPLETED)
        for one in done:
            one.result()
        raise RuntimeError("it stopped by itself")
    finally:
        web.should_exit = True
        work.cancel()
        await asyncio.gather(work, line, return_exceptions=True)
        with contextlib.suppress(FileNotFoundError):
            subject.socket.unlink()
        events.emit("subject_agent_stopped", agent=subject.name)


class Service:
    """Looks every half minute at what is switched on. What was changed is started again; a request that is cut off goes on afterwards."""

    def __init__(self, mind: pathlib.Path) -> None:
        self._mind = mind
        self._running: dict[str, tuple[Subject, asyncio.Task]] = {}
        self._said = ""
        self._broken: dict[str, str] = {}

    def _wanted(self) -> Optional[Settings]:
        try:
            wanted = settings.load(self._mind)
            self._said = ""
            return wanted
        except SettingsError as exc:
            if str(exc) != self._said:
                log.error("subject agents: %s. What is running stays as it is", exc)
                self._said = str(exc)
            return None

    async def look(self) -> None:
        wanted = self._wanted()
        if wanted is None:
            return
        for name, (subject, task) in list(self._running.items()):
            if task.done():
                # It is tried again each time, and said once.
                if not task.cancelled() and (exc := task.exception()) is not None and self._broken.get(name) != str(exc):
                    self._broken[name] = str(exc)
                    log.error("subject agent %s doesn't run: %s", name, exc)
                del self._running[name]
            elif wanted.subjects.get(name) != subject:
                await self._stop(name)
        for name, subject in wanted.subjects.items():
            if name not in self._running:
                self._running[name] = (subject, asyncio.create_task(serve(subject, wanted, self._mind), name=name))

    async def _stop(self, name: str) -> None:
        _, task = self._running.pop(name)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def run(self) -> None:
        stop = asyncio.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            asyncio.get_running_loop().add_signal_handler(sig, stop.set)
        while not stop.is_set():
            await self.look()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), LOOK_S)
        for name in list(self._running):
            await self._stop(name)


async def check(mind: pathlib.Path) -> int:
    """Everything a first start needs, tried. No request goes to a model."""
    bad = 0
    try:
        found = settings.read(mind)
    except SettingsError as exc:
        print(f"✗ {exc}")
        return 1
    print("switched on" if settings.load(mind).on else "switched off (speaking.subject_agents)")
    if not found.subjects:
        print(f"✗ no agents in {mind / 'config' / settings.FILE}")
        return 1
    for subject in found.subjects.values():
        box = Box(subject)
        box.make()

        async def _repo() -> str:
            await Repo(subject, box).refresh()
            return subject.repo or "none"

        async def _box() -> str:
            await box.test(out_of_reach(mind, subject, found))
            code, said = await box.run(claude(), "--version", seconds=30, name="version")
            if code != 0:
                raise BoxError(f"Claude Code doesn't start in it: {said[-300:]}")
            return f"holds, {said.strip()}"

        async def _model() -> str:
            return subject.model or model_for(mind)

        for what, step in (("box", _box), ("repository", _repo), ("model", _model)):
            try:
                print(f"✓ {subject.name}: {what}: {await step()}")
            except Exception as exc:  # noqa: BLE001 — that is what is asked for
                bad += 1
                print(f"✗ {subject.name}: {what}: {exc}")
    return 1 if bad else 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="alice_subject", description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("command", nargs="?", choices=("run", "check"), default="run")
    parser.add_argument("--mind", type=pathlib.Path, default=pathlib.Path(os.environ.get("ALICE_MIND_DIR", "/home/alice/alice-mind")))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    if args.command == "check":
        return asyncio.run(check(args.mind))
    asyncio.run(Service(args.mind).run())
    return 0


if __name__ == "__main__":
    sys.exit(main())
