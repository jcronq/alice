"""Steer Speaking's in-process background workers mid-flight.

``steer_worker(handle, message)`` drops a message into the worker's
per-handle inbox (:mod:`alice_speaking.internal.bg_inbox`); the daemon
injects it into the running sub-kernel after the worker's next tool
call. ``list_workers()`` lists running workers (handle, description,
age). Both close over daemon callbacks — the tools hold no state.
"""

from __future__ import annotations

import json
from typing import Any, Awaitable, Callable

from claude_agent_sdk import SdkMcpTool, tool

from core.config.personae import Personae, placeholder as placeholder_personae


SteerCallable = Callable[[str, str], Awaitable[dict[str, Any]]]
ListCallable = Callable[[], list[dict[str, Any]]]


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _err(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": f"error: {text}"}], "isError": True}


def _fmt_age(seconds: int) -> str:
    if seconds < 90:
        return f"{seconds}s"
    if seconds < 5400:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"


def build(
    *,
    steer: SteerCallable,
    lister: ListCallable,
    personae: Personae | None = None,
) -> list[SdkMcpTool[Any]]:
    p = personae or placeholder_personae()
    user = p.user.name

    @tool(
        name="steer_worker",
        description=(
            "Send a mid-flight correction to a running background worker "
            "(a bg-<hex> handle from an Agent/Task dispatch). The message "
            "is injected into the worker's context after its next tool "
            f"call, framed as steering from you on behalf of {user}. "
            f"Prefer this over kill + redispatch when {user} refines, "
            "narrows, or corrects the task — the worker keeps its work so "
            "far. Kill only when it's fundamentally on the wrong track. "
            "Errors if the handle is unknown or the worker already finished."
        ),
        input_schema={"handle": str, "message": str},
    )
    async def steer_worker(args: dict) -> dict:
        handle = str(args.get("handle") or "").strip()
        message = str(args.get("message") or "")
        if not handle:
            return _err("handle is required (see list_workers)")
        if not message.strip():
            return _err("message must be a non-empty string")
        res = await steer(handle, message)
        if not res.get("ok"):
            return _err(str(res.get("error") or "steer failed"))
        return _ok(
            f"ok — queued for {handle} (msg {res.get('message_id')}); "
            "it lands after the worker's next tool call."
        )

    @tool(
        name="list_workers",
        description=(
            "List running background workers you can steer: handle, "
            "description, age, and pending (not-yet-delivered) steer count."
        ),
        input_schema={},
    )
    async def list_workers(args: dict) -> dict:
        rows = lister()
        if not rows:
            return _ok("no background workers running")
        lines = [
            f"- {r['handle']} ({_fmt_age(int(r.get('age_seconds') or 0))})"
            f"{'' if r.get('steerable') else ' [NOT steerable]'}"
            f"{' pending=' + str(r['pending_steers']) if r.get('pending_steers') else ''}"
            f" — {r.get('description') or ''}"
            for r in rows
        ]
        return _ok("\n".join(lines) + "\n\n" + json.dumps(rows))

    return [steer_worker, list_workers]
