"""One shadow turn: Speaking's session just before a message, the same message,
pi's answer, one record. Runs in a process of its own, which can write nowhere
but in the shadow's directory (:mod:`.confine`)."""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import shutil
import sys
import tempfile
import time
from dataclasses import asdict
from typing import Any, Optional

from alice_speaking.tools.search_notes import build as build_search_notes
from alice_speaking.turn_runner import BUILTIN_TOOLS, thinking_for_voice_mode
from core.events import CapturingEmitter
from core.kernel import KernelSpec
from kernels.session_import import session_dir

from . import history as history_module
from .confine import confine
from .events import Turn
from .harness import ShadowPiKernel, alice_server
from .home import Home, Setup
from .policy import Policy

#: The first long read of a big session takes many minutes, and the model sends
#: nothing meanwhile. Speaking's own limits for pi (600 s of silence) and pi's
#: (300 s) would end it.
MAX_SECONDS = 5400
STALL_SECONDS = 3600

class NoTurn(RuntimeError):
    """The turn can't be shadowed. The text never quotes the session."""


def locate(turn: Turn, sessions: pathlib.Path) -> history_module.Place:
    path = sessions / f"{turn.session_id}.jsonl"
    if not turn.session_id or not path.is_file():
        raise NoTurn("Speaking's session file is not there")
    place = history_module.find_turn(
        path, marker=turn.marker, after=turn.started, before=turn.ended or time.time()
    )
    if place is None:
        raise NoTurn("the prompt is not in Speaking's session")
    return place


async def run(
    turn: Turn, home: Home, setup: Setup, *, newest: Optional[int] = None, variant: str = ""
) -> dict[str, Any]:
    """The turn's record. Raises :class:`NoTurn` when there is nothing to run."""
    began = time.time()
    place = locate(turn, home.sessions)
    speaking = history_module.speaking_turn(place)
    past = history_module.history_before(place, newest=newest)
    session = history_module.write_pi_session(past, str(setup.cwd))
    prepared = time.time()

    alice_tools = [f"mcp__alice__{d['name']}" for d in setup.tools]
    allowed = [*BUILTIN_TOOLS, *alice_tools]
    policy = Policy(
        cwd=str(setup.cwd),
        speaking=speaking.calls,
        sender=(setup.owner, setup.owner_name, *setup.addresses),
        lookups={"mcp__alice__search_notes": _search_notes(setup)},
    )
    events = CapturingEmitter()
    kernel = _Kernel(events, policy=policy)
    spec = KernelSpec(
        model=setup.model,
        allowed_tools=allowed,
        mcp_servers={"alice": alice_server(setup.tools)},
        cwd=setup.cwd,
        resume=session.session_id if session else None,
        max_seconds=MAX_SECONDS,
        stall_seconds=STALL_SECONDS,
        tool_stall_seconds=720,
        closeout_on_timeout=False,
        thinking=thinking_for_voice_mode(turn.voice_mode),
        append_system_prompt=setup.system_prompt,
        env={"SHADOW_PI_LIMITS": str(home.limits)},
    )
    error, text = "", ""
    try:
        result = await kernel.run(place.prompt, spec)
        text, error = result.text or "", result.error or ""
    except Exception as exc:  # noqa: BLE001 — a failed run is data
        error = f"{type(exc).__name__}: {exc}"[:500]
    finally:
        for left in session_dir().glob("*.jsonl"):
            left.unlink(missing_ok=True)

    prints = history_module.fingerprints(past)
    before = _last_prints(home, turn.session_id) if not newest else []
    if not newest:
        home.prints.write_text(json.dumps({"session": turn.session_id, "prints": prints}))
    tap = kernel.tap
    requests = [asdict(r) for r in tap.requests] if tap else []
    return {
        "turn_id": turn.turn_id,
        "variant": variant,
        "outcome": "error" if error else "ran",
        "error": error,
        "channel": turn.channel,
        "voice_mode": turn.voice_mode,
        "at": turn.started,
        "ran_at": began,
        "waited_s": round(began - turn.ended, 1) if turn.ended else None,
        "session_id": turn.session_id,
        "versions": setup.versions,
        "prompt": place.prompt,
        "history": {
            "tokens_estimated": past.tokens,
            "messages": past.messages,
            "cut_tokens": past.cut_tokens,
            "cut_messages": past.cut_messages,
            "left_out": past.left_out,
            "same_as_last": history_module.same_beginning(before, prints) if before else None,
            "last_had": len(before) or None,
            "needed_from_cut": history_module.needed_from_cut(past, place.prompt, speaking),
        },
        "speaking": {
            "text": speaking.text,
            "calls": [
                {"name": c.name, "args": c.args, "result": r, "is_error": e}
                for c, r, e in speaking.calls
            ],
            "joined_messages": speaking.joined,
            "seconds": round(turn.ended - turn.started, 1) if turn.ended else None,
            "error": turn.error,
        },
        "pi": {
            "text": text,
            "texts": tap.texts if tap else [],
            "calls": tap.tool_calls if tap else [],
            "answers": policy.rows(),
            "how": policy.counts(),
            "offered": sorted(policy.offered),
            "requests": requests,
            "retries": tap.retries if tap else 0,
            "compactions": tap.compactions if tap else 0,
            "events": sorted({e["event"] for e in events.events}),
            "prepare_s": round(prepared - began, 1),
            "seconds": round(time.time() - prepared, 1),
        },
    }


class _Kernel(ShadowPiKernel):
    """Tells the policy which tools this run declares."""

    def _build_argv(self, spec: KernelSpec, **kw: Any) -> list[str]:
        argv = super()._build_argv(spec, **kw)
        self._policy.offered = frozenset(argv[argv.index("--tools") + 1].split(","))
        return argv


def _search_notes(setup: Setup) -> Any:
    from types import SimpleNamespace

    cfg = SimpleNamespace(speaking={"cue_runner": setup.cue_runner}, mind_dir=setup.mind)
    [found] = build_search_notes(cfg, may_see_notes=lambda: True)  # type: ignore[arg-type]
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
    turn = Turn(**job["turn"])
    confine(write=[str(home.base)])
    tmp = tempfile.mkdtemp(dir=home.run)
    os.environ["TMPDIR"] = tempfile.tempdir = tmp
    try:
        record = asyncio.run(
            run(turn, home, setup, newest=job.get("newest"), variant=job.get("variant", ""))
        )
    except Exception as exc:  # noqa: BLE001
        reason = str(exc) if isinstance(exc, NoTurn) else type(exc).__name__
        record = {
            "turn_id": turn.turn_id,
            "variant": job.get("variant", ""),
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
