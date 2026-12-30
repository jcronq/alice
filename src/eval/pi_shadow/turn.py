"""One shadow turn: Speaking's session just before a message, the same message,
pi's answer, one record. Runs in a process of its own, which can write nowhere
but in the shadow's directory (:mod:`.confine`). :mod:`.condense` runs in the
same way.

What the owner wrote while Speaking's turn ran goes to pi in its running turn as
well, by the way pi has for it, after as many of pi's replies as it was of hers.
When pi is done sooner, it gets the message right after its answer, in the same
session. ``follow_ups`` in the record says which it was."""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import shutil
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Optional, Sequence

from alice_speaking.retrieval.readers import for_owner
from alice_speaking.tools.search_notes import build as build_search_notes
from alice_speaking.turn_runner import BUILTIN_TOOLS, thinking_for_voice_mode
from core.events import CapturingEmitter
from core.kernel import KernelSpec
from prompts import load as load_prompt
from kernels.pi.steer import PiSteerInbox
from kernels.session_import import session_dir
from kernels.session_import.source import Source, file_fingerprint

from . import claude
from . import history as history_module
from .confine import confine
from .events import FOLLOW_UP, Compaction, Job, Turn
from .harness import Condensed, Looped, ShadowPiKernel, Tap, alice_server
from .home import Home, Setup, SetupError, shell_for
from .loops import OUTCOME as LOOP
from .policy import RULES, ClaudePolicy, Policy
from .shell import Shell
from .starts import SUMMARY, NoStart, as_if_condensed, session_from

#: The first long read of a big session takes many minutes, and the model sends
#: nothing meanwhile. Speaking's own limits for pi (600 s of silence) and pi's
#: (300 s) would end it.
MAX_SECONDS = 5400
STALL_SECONDS = 3600

class NoTurn(RuntimeError):
    """The turn can't be shadowed. The text never quotes the session."""


def locate(turn: Job, marker: str, sessions: pathlib.Path) -> history_module.Place:
    path = sessions / f"{turn.session_id}.jsonl"
    if not turn.session_id or not path.is_file():
        raise NoTurn("Speaking's session file is not there")
    if marker == FOLLOW_UP:
        place = history_module.find_follow_up(path, at=turn.started)
    else:
        place = history_module.find_turn(
            path, marker=marker, after=turn.started, before=turn.ended or time.time()
        )
    if place is None:
        raise NoTurn("the prompt is not in Speaking's session")
    return place


@dataclass
class Asked:
    """What pi did with one prompt."""

    text: str
    error: str
    tap: Optional[Tap]
    events: list[str]
    seconds: float

    #: How each follow-up reached pi: "joined" its running turn, or came
    #: "after" its answer.
    follow_ups: list[str] = field(default_factory=list)

    @property
    def requests(self) -> list[dict[str, Any]]:
        return [asdict(r) for r in self.tap.requests] if self.tap else []

    def add(self, more: "Asked") -> None:
        """What pi did with a second prompt in the same session."""
        self.text, self.error = more.text or self.text, more.error
        self.events = sorted({*self.events, *more.events})
        self.seconds = round(self.seconds + more.seconds, 1)
        if self.tap and more.tap:
            self.tap.requests += more.tap.requests
            self.tap.texts += more.tap.texts
            self.tap.tool_calls += more.tap.tool_calls
            self.tap.retries += more.tap.retries
            self.tap.compactions += more.tap.compactions


async def ask(
    prompt: str,
    setup: Setup,
    home: Home,
    policy: Policy,
    *,
    session: Optional[Source],
    voice_mode: Optional[str] = None,
    only_condense: bool = False,
    env: Optional[dict[str, str]] = None,
    follow_ups: Sequence[tuple[int, str]] = (),
) -> Asked:
    """pi with Speaking's tools and system prompt, in ``session``. The
    ``follow_ups`` come in after so many of its replies."""
    policy.stand_ins_ready = False  # each pi reports its own
    events = CapturingEmitter()
    kernel = _Kernel(events, policy=policy, only_condense=only_condense)
    spec = KernelSpec(
        model=setup.model,
        allowed_tools=[*BUILTIN_TOOLS, *(f"mcp__alice__{d['name']}" for d in setup.tools)],
        mcp_servers={"alice": alice_server(setup.tools)},
        cwd=setup.cwd,
        resume=session.session_id if session else None,
        max_seconds=MAX_SECONDS,
        stall_seconds=STALL_SECONDS,
        tool_stall_seconds=720,
        closeout_on_timeout=False,
        thinking=thinking_for_voice_mode(voice_mode),
        append_system_prompt=setup.system_prompt,
        env={"SHADOW_PI_LIMITS": str(home.limits), **(env or {})},
    )
    how: dict[str, str] = {}
    if follow_ups:
        kernel.attach_steer(inbox := PiSteerInbox(home.run / "steer").open())
        waiting = list(enumerate(follow_ups))

        def delivered(entry_id: str) -> None:
            stops = [r.stop for r in kernel.tap.requests if r.stop] if kernel.tap else []
            how[entry_id] = "joined" if stops and stops[-1] == "toolUse" else "after"

        def on_request(number: int) -> None:
            # While pi writes this reply: it hands the message over when the
            # tools of that reply are done.
            while waiting and waiting[0][1][0] <= number:
                n, (_, said) = waiting.pop(0)
                inbox.push(str(n), said)

        inbox._on_delivered = delivered
        kernel.on_request = on_request
        spec = replace(spec, env={**(spec.env or {}), "ALICE_PI_STEER_POLL_MS": "20"})
    began = time.time()
    error, text = "", ""
    try:
        result = await kernel.run(prompt, spec)
        text, error = result.text or "", result.error or ""
    except (Condensed, Looped):
        pass
    except Exception as exc:  # noqa: BLE001 — a failed run is data
        error = f"{type(exc).__name__}: {exc}"[:500]
    seen = sorted({e["event"] for e in events.events})
    asked = Asked(text, error, kernel.tap, seen, round(time.time() - began, 1))
    if follow_ups:
        inbox.close()
        asked.follow_ups = [how.get(str(n), "") for n in range(len(follow_ups))]
        late = [said for (_, said), h in zip(follow_ups, asked.follow_ups) if not h]
        if late and not error and not policy.guard.over and (own := _pi_session()) is not None:
            more = await ask("\n\n".join(late), setup, home, policy, session=own, voice_mode=voice_mode)
            asked.add(more)
            asked.follow_ups = [h or ("" if more.error else "after") for h in asked.follow_ups]
    return asked


def _pi_session() -> Optional[Source]:
    """The one this run has written."""
    for path in session_dir().glob("*_*.jsonl"):
        return Source("pi", path.stem.split("_", 1)[1], path, file_fingerprint(path))
    return None


def remove_sessions() -> None:
    for left in session_dir().glob("*.jsonl"):
        left.unlink(missing_ok=True)


def policy_for(
    setup: Setup, speaking: Any = (), *, closed: bool = False, as_of: float = 0.0, kind: type[Policy] = Policy,
    home: Optional[Home] = None,
) -> Policy:
    more: dict[str, Any] = {"work_in": [str(setup.mind)]} if kind is ClaudePolicy else {}
    return kind(
        **more,
        shell=shell_for(home, setup) if home and Shell.available() else None,
        cwd=str(setup.cwd),
        speaking=speaking,
        sender=(setup.owner, setup.owner_name, *setup.addresses),
        lookups={"mcp__alice__search_notes": _search_notes(setup)},
        closed=closed,
        as_of=as_of,
    )


async def run_claude(
    turn: Turn, home: Home, setup: Setup, *, newest: Optional[int] = None, variant: str = claude.VARIANT
) -> dict[str, Any]:
    """The same turn for Claude Code with pi's model (:mod:`.claude`)."""
    began = time.time()
    place = locate(turn, turn.marker, home.sessions)
    speaking = history_module.speaking_turn(place)
    past = history_module.history_before(place, newest=newest)
    policy = policy_for(setup, speaking.calls, as_of=turn.started, kind=ClaudePolicy, home=home)
    assert isinstance(policy, ClaudePolicy)
    try:
        answer = await claude.ask(
            place.prompt, setup, home, policy, past=past, version=history_module.claude_code_version(place),
            voice_mode=turn.voice_mode, follow_ups=speaking.follow_ups,
        )
    finally:
        shutil.rmtree(claude.config_dir(home), ignore_errors=True)  # the session is in there
    error, how = answer.pop("error"), answer.pop("follow_ups")
    return {**_record(turn, setup, place, speaking, past, how, error, began, variant, policy), "claude_code": answer}


async def run(
    turn: Turn, home: Home, setup: Setup, *, newest: Optional[int] = None, variant: str = ""
) -> dict[str, Any]:
    """The turn's record. Raises :class:`NoTurn` when there is nothing to run."""
    began = time.time()
    place = locate(turn, turn.marker, home.sessions)
    speaking = history_module.speaking_turn(place)
    past = history_module.history_before(place, newest=newest)
    prompt = place.prompt
    summary: dict[str, Any] = {}
    if turn.start == SUMMARY:
        summary = await _summary_now(past, home, setup)
        prompt = as_if_condensed(setup.mind, turn.started, prompt, summary.pop("text"))
        session = None
    elif turn.start:
        session, prompt = session_from(home, turn.start, past, prompt, str(setup.cwd))
    else:
        session = history_module.write_pi_session(past, str(setup.cwd))
    prepared = time.time()

    policy = policy_for(setup, speaking.calls, as_of=turn.started, home=home)
    try:
        asked = await ask(
            prompt, setup, home, policy, session=session, voice_mode=turn.voice_mode,
            follow_ups=speaking.follow_ups,
        )
    finally:
        remove_sessions()

    prints = history_module.fingerprints(past)
    as_it_was = not newest and not turn.start
    before = _last_prints(home, turn.session_id) if as_it_was else []
    if as_it_was:
        home.prints.write_text(json.dumps({"session": turn.session_id, "prints": prints}))
    tap = asked.tap
    record = _record(turn, setup, place, speaking, past, asked.follow_ups, asked.error, began, variant, policy)
    record["history"] |= {
        "same_as_last": history_module.same_beginning(before, prints) if before else None,
        "last_had": len(before) or None,
    }
    return {
        **record,
        "summary": summary,
        "prompt": prompt,
        "pi": {
            "text": asked.text,
            "texts": tap.texts if tap else [],
            "calls": tap.tool_calls if tap else [],
            "answers": policy.rows(),
            "how": policy.counts(),
            "loop": policy.guard.row(),
            "offered": sorted(policy.offered),
            "requests": asked.requests,
            "retries": tap.retries if tap else 0,
            "compactions": tap.compactions if tap else 0,
            "events": asked.events,
            "prepare_s": round(prepared - began, 1),
            "seconds": asked.seconds,
        },
    }


def _record(
    turn: Turn,
    setup: Setup,
    place: history_module.Place,
    speaking: history_module.SpeakingTurn,
    past: history_module.History,
    follow_ups: Sequence[str],
    error: str,
    began: float,
    variant: str,
    policy: Policy,
) -> dict[str, Any]:
    """What is the same whoever answered."""
    return {
        "turn_id": turn.turn_id,
        "variant": variant,
        "outcome": LOOP if policy.guard.over else "error" if error else "ran",
        "rules": RULES,
        "error": error,
        "channel": turn.channel,
        "voice_mode": turn.voice_mode,
        "at": turn.started,
        "ran_at": began,
        "waited_s": round(began - turn.ended, 1) if turn.ended else None,
        "session_id": turn.session_id,
        "versions": setup.versions,
        "start": turn.start,
        # A follow-up in a turn that was not his has a turn of its own.
        "alone": turn.marker == FOLLOW_UP,
        "follow_ups": [
            {"messages": history_module.follow_up_count(said), "after_reply": n, "how": how}
            for (n, said), how in zip(speaking.follow_ups, follow_ups)
        ],
        "prompt": place.prompt,
        "history": {
            "tokens_estimated": past.tokens,
            "messages": past.messages,
            "cut_tokens": past.cut_tokens,
            "cut_messages": past.cut_messages,
            "left_out": past.left_out,
            "needed_from_cut": history_module.needed_from_cut(past, place.prompt, speaking),
        },
        "speaking": {
            "text": speaking.text,
            "calls": [
                {"name": c.name, "args": c.args, "result": r, "is_error": e}
                for c, r, e in speaking.calls
            ],
            "joined_messages": sum(history_module.follow_up_count(t) for _, t in speaking.follow_ups),
            "seconds": round(turn.ended - turn.started, 1) if turn.ended else None,
            "usage": history_module.speaking_usage(place),
            "error": turn.error,
        },
    }


async def _summary_now(
    past: history_module.History, home: Home, setup: Setup
) -> dict[str, Any]:
    """pi condenses the session on Speaking's prompt, as if it were time."""
    session = history_module.write_pi_session(past, str(setup.cwd))
    try:
        asked = await ask(
            load_prompt("speaking.compact"), setup, home, policy_for(setup, home=home), session=session
        )
    finally:
        remove_sessions()
    if not asked.text.strip():
        raise NoStart("pi wrote no summary")
    text = asked.text.strip()
    return {"text": text, "words": len(text.split()), "seconds": asked.seconds, "requests": asked.requests}


class _Kernel(ShadowPiKernel):
    """Tells the policy which tools this run declares."""

    def _build_argv(self, spec: KernelSpec, **kw: Any) -> list[str]:
        argv = super()._build_argv(spec, **kw)
        self._policy.offered = frozenset(argv[argv.index("--tools") + 1].split(","))
        return argv


def _search_notes(setup: Setup) -> Any:
    from types import SimpleNamespace

    cfg = SimpleNamespace(speaking={"cue_runner": setup.cue_runner}, mind_dir=setup.mind)
    [found] = build_search_notes(cfg, may_see_notes=lambda: True, sight=lambda: for_owner(setup.owner))  # type: ignore[arg-type]
    return found.handler


def _last_prints(home: Home, session_id: str) -> list[str]:
    try:
        last = json.loads(home.prints.read_text())
    except (OSError, ValueError):
        return []
    return last["prints"] if last.get("session") == session_id else []


def main(job_path: str) -> int:
    """The runner's child: ``job`` in, ``result`` out, both in the home."""
    job = json.loads(pathlib.Path(job_path).read_text())
    home = Home(pathlib.Path(job["home"]), pathlib.Path(job["sessions"]))
    setup = Setup.load(home)
    # Which of the two it is shows in the fields.
    turn: Job = (Turn if "marker" in job["turn"] else Compaction)(**job["turn"])
    variant = job.get("variant") or turn.variant
    # If memory gets short, a shadow turn goes before anything of the live system.
    pathlib.Path("/proc/self/oom_score_adj").write_text("1000")
    confine(write=[str(home.base)])
    tmp = tempfile.mkdtemp(dir=home.run)
    os.environ["TMPDIR"] = tempfile.tempdir = tmp
    try:
        if isinstance(turn, Compaction):
            from . import condense

            record = asyncio.run(condense.run(turn, home, setup))
        else:
            go = run_claude if job.get("harness") == claude.VARIANT else run
            record = asyncio.run(go(turn, home, setup, newest=job.get("newest"), variant=variant))
    except Exception as exc:  # noqa: BLE001
        reason = str(exc) if isinstance(exc, (NoTurn, NoStart, SetupError)) else type(exc).__name__
        record = {
            "turn_id": turn.turn_id,
            "variant": variant,
            "outcome": "not_run",
            "error": reason,
            "at": turn.started,
            "ran_at": time.time(),
            "channel": turn.channel,
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    home.append(record)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
