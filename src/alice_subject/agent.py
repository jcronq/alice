"""The agent at work: one request after the other, in one session of her own. Requests first; only then what she wants herself."""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from claude_agent_sdk import ClaudeAgentOptions, HookMatcher

from core import session
from core.events import EventEmitter
from core.kernel import KernelResult, KernelSpec
from core.note_fields import checked_ring, innermost, rings
from kernels.anthropic.kernel import AnthropicKernel, SessionNotFoundError

from . import prompts, tools
from .box import Box, claude
from .looked import Looked
from .people import Records
from .repo import Repo, RepoError
from .settings import Kind, Subject
from .store import FAILED, WORKING, Requests, about, asked

log = logging.getLogger(__name__)

#: How often a request is begun before it counts as failed, and how long she waits in between.
TRIES, WAIT_S = 3, 300.0
#: Between two turns of her own, at least.
OWN_EVERY_S = 1800.0


@dataclass(frozen=True)
class Current:
    """The request she is at."""

    id: str
    kind: Kind
    asked_by: str
    way: str
    agent: str
    ring: str
    owner: bool


class BoxedKernel(AnthropicKernel):
    """The same harness, started through the box."""

    program = ""

    def _build_options(self, spec: KernelSpec, **kw: Any) -> ClaudeAgentOptions:
        # Without a list of allowed ones: those would run without the gate being asked.
        return dataclasses.replace(super()._build_options(spec, **kw), cli_path=self.program, allowed_tools=[], setting_sources=[])


Turn = Callable[[str, KernelSpec, bool], Any]


class SubjectAgent:
    def __init__(self, subject: Subject, requests: Requests, records: Records, events: EventEmitter, *, model: str, name: str,
                 repo: Optional[Repo] = None, turn: Optional[Turn] = None, clock: Callable[[], float] = time.time) -> None:
        self.subject, self.requests, self.records, self.events = subject, requests, records, events
        self.box = Box(subject)
        self.repo = repo or Repo(subject, self.box)
        self.looked = Looked(subject.kept / "looked.jsonl")
        self.current: Optional[Current] = None
        self._model, self._name, self._clock = subject.model or model, name, clock
        self._run_turn = turn or self._kernel_turn
        self._session = subject.kept / "session.json"
        self._own = subject.kept / "own-turns.json"
        self._more = asyncio.Event()
        self._not_before: dict[str, float] = {}

    # -- requests -----------------------------------------------------------

    def wake(self) -> None:
        self._more.set()

    def refused(self, now: Current) -> str:
        """Asked again before anything counts: somebody may have been removed meanwhile."""
        return self.records.refusal(now.asked_by, now.way, now.kind.needs, self.subject.may_at_all, now.agent)

    def finish(self, state: int, answer: str) -> None:
        if self.current is not None:
            self.requests.move(self.current.id, state, answer)
            self.events.emit("subject_request_over", request=self.current.id, state=state)

    def _is_open(self, task_id: str) -> bool:
        return any(t.id == task_id for t in self.requests.open())

    def next(self) -> Any:
        """The owner's first, then whoever has waited longest."""
        now = self._clock()
        waiting = [t for t in self.requests.open() if self._not_before.get(t.id, 0) <= now]
        return min(waiting, key=lambda t: not self.records.is_owner(about(t)["asked_by"], about(t)["way"]), default=None)

    def _ring(self, who: Any) -> str:
        """How far out the answer goes: to whoever asked, and to those who read along."""
        theirs, others = self.records.ring(who["asked_by"], who["way"]), who.get("out_to") or ""
        if not others or not theirs:
            return theirs
        others = checked_ring(others) or rings()[-1].name
        return others if innermost(theirs, others) == theirs else theirs

    async def do(self, task: Any) -> None:
        who = about(task)
        kind = self.subject.kinds.get(who["kind"])
        tries = int(who.get("tries", 0)) + 1
        if kind is None:
            self.requests.move(task.id, FAILED, "that can't be asked here any more")
            return
        now = Current(task.id, kind, who["asked_by"], who["way"], who["agent"], self._ring(who),
                      self.records.is_owner(who["asked_by"], who["way"]))
        if why := self.refused(now):
            self.requests.move(task.id, FAILED, why)
            return
        if tries > TRIES:
            self.requests.move(task.id, FAILED, "it broke off several times. What had been put up until then is still there")
            return
        self.requests.move(task.id, WORKING, "being worked on", tries=tries)
        self.current = now
        try:
            await self.repo.refresh()
            last = await self.turn(prompts.request(self.subject, kind, task.id, asked(task), owner=now.owner, ring=now.ring,
                                                   again=tries > 1, looked=self.looked.text(15)), changes=bool(kind.changes))
            if self._is_open(task.id):
                last = await self.turn(prompts.NOT_FINISHED, changes=bool(kind.changes))
            if self._is_open(task.id):
                self.requests.move(task.id, FAILED, "it ended without a result")
            await self.clear_if_long(last)
        except asyncio.CancelledError:
            raise                               # a restart: it goes on afterwards
        except Exception as exc:  # noqa: BLE001 — whatever it was, whoever asked hears of it in the end
            log.exception("subject agent %s: a request broke off", self.subject.name)
            self.events.emit("subject_request_broke_off", request=task.id, error=type(exc).__name__, tries=tries)
            self._not_before[task.id] = self._clock() + WAIT_S
            if isinstance(exc, RepoError) and tries >= TRIES:
                self.requests.move(task.id, FAILED, "the repository can't be reached")
        finally:
            self.current = None

    # -- turns ----------------------------------------------------------------

    async def turn(self, prompt: str, *, changes: bool) -> KernelResult:
        """One turn in her session. ``changes``: the repository can be written in it."""
        kept = session.read(self._session)
        spec = KernelSpec(
            model=self._model, cwd=self.box.root, resume=kept.session_id if kept else None,
            max_seconds=self.subject.max_minutes * 60, append_system_prompt=prompts.system(self.subject, self._name),
            mcp_servers=tools.build(self), permission_mode="bypassPermissions",
            hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[tools.gate])]})
        try:
            result = await self._run_turn(prompt, spec, changes)
        except SessionNotFoundError:
            session.clear(self._session)
            result = await self._run_turn(prompt, dataclasses.replace(spec, resume=None), changes)
        if result.session_id:
            session.write(self._session, result.session_id)
        await self._save_vault()
        if result.error == "timeout":
            raise TimeoutError("the turn took too long")
        return result

    async def _kernel_turn(self, prompt: str, spec: KernelSpec, changes: bool) -> KernelResult:
        kernel = BoxedKernel(self.events, correlation_id=self.current.id if self.current else "own")
        kernel.program = self.box.launcher([claude()], changes=changes)
        return await kernel.run(prompt, spec)

    async def _save_vault(self) -> None:
        """Each turn is a commit in her vault, so that it can be undone. In the box: git reads settings from there."""
        try:
            vault = self.subject.vault
            if not (vault / ".git").exists():
                await self.box.run("git", "init", "--quiet", cwd=vault)
            await self.box.run("git", "add", "--all", cwd=vault)
            await self.box.run("git", "commit", "--quiet", "--message", f"{dt.datetime.now():%Y-%m-%d %H:%M}", cwd=vault)
        except OSError:
            log.exception("subject agent %s: her vault couldn't be saved", self.subject.name)

    async def clear_if_long(self, result: Optional[KernelResult]) -> None:
        """A long conversation is read again at every step and is most of the cost. What matters is in her vault."""
        last = result.usage.iterations[-1] if result and result.usage and result.usage.iterations else {}
        size = sum(int(last.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        if size <= self.subject.session_tokens:
            return
        await self.turn(prompts.CLOSE, changes=False)
        session.clear(self._session)
        self.events.emit("subject_session_cleared", tokens=size)

    # -- on her own ---------------------------------------------------------

    def own_turn_due(self) -> bool:
        if not self.subject.own_turns_per_day:
            return False
        today = [t for t in self._own_turns() if dt.date.fromtimestamp(t) == dt.date.fromtimestamp(self._clock())]
        return len(today) < self.subject.own_turns_per_day and (not today or self._clock() - today[-1] >= OWN_EVERY_S)

    def _own_turns(self) -> list[float]:
        try:
            return list(json.loads(self._own.read_text()))
        except (OSError, ValueError):
            return []

    async def own_turn(self) -> Optional[KernelResult]:
        """Broken off as soon as somebody wants something."""
        self._own.write_text(json.dumps([*self._own_turns()[-50:], self._clock()]))
        self._more.clear()
        work = asyncio.create_task(self.turn(prompts.own(self.looked.text()), changes=False))
        asks = asyncio.create_task(self._more.wait())
        try:
            await asyncio.wait({work, asks}, return_when=asyncio.FIRST_COMPLETED)
            if work.done():
                return work.result()
            self.events.emit("subject_own_turn_broken_off")
            return None
        finally:
            for one in (work, asks):
                one.cancel()
            await asyncio.gather(work, asks, return_exceptions=True)

    async def step(self) -> bool:
        """The next thing there is to do. False if there was nothing."""
        if (task := self.next()) is not None:
            await self.do(task)
            return True
        if self.own_turn_due():
            try:
                await self.clear_if_long(await self.own_turn())
            except Exception:  # noqa: BLE001 — nobody waits for it
                log.exception("subject agent %s: a turn of her own broke off", self.subject.name)
            return True
        return False

    async def run(self) -> None:
        while True:
            self._more.clear()
            if not await self.step():
                try:
                    await asyncio.wait_for(self._more.wait(), 30)
                except asyncio.TimeoutError:
                    pass

