"""``call_person`` and ``end_call``: Alice on the phone.

Only there when calls are switched on. The rules (who, when, how often) are in
:mod:`alice_speaking.calls`; the console checks the list of people again.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from claude_agent_sdk import SdkMcpTool, tool

PlaceCall = Callable[[str, str, bool], Awaitable[tuple[bool, str]]]
HangUp = Callable[[], Awaitable[bool]]


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def build(*, place_call: PlaceCall, hang_up: HangUp) -> list[SdkMcpTool[Any]]:
    @tool(
        name="call_person",
        description=(
            "Call someone on Signal and talk with them. Their phone rings, so only "
            "do it when one of the people you may call has asked for the call, or in "
            "an emergency. Never because you think it would be nice or quicker. It "
            "rings once, for up to a minute, and you are told if nobody answers. "
            "Once they pick up they hear `opening`; what they say then reaches you "
            "as messages in their console chat, so finish this turn right after "
            "calling."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "person": {"type": "string", "description": "Their name or address book id"},
                "opening": {
                    "type": "string",
                    "description": (
                        "The first thing they hear: who you are and why you call, in one or "
                        "two plain spoken sentences. Nothing private: others may hear it."
                    ),
                },
                "urgent": {
                    "type": "boolean",
                    "description": (
                        "Call even at night: they asked just now to be called right now. "
                        "Has no effect unless somebody is talking to you. Default false."
                    ),
                },
            },
            "required": ["person", "opening"],
        },
    )
    async def call_person(args: dict) -> dict:
        opening = str(args.get("opening") or "").strip()
        if not opening:
            return _ok("Not called: say what they should hear first (`opening`).")
        ok, detail = await place_call(
            str(args.get("person") or ""), opening, args.get("urgent") is True
        )
        if not ok:
            return _ok(f"Not called: {detail}.")
        return _ok(f"{detail}'s phone is ringing. Finish this turn now, so you can hear them.")

    @tool(
        name="end_call",
        description=(
            "Hang up the phone call you are on. Say goodbye first: what you have "
            "written is spoken to the end before the line is cut. If they say "
            "something more before that, you stay on the line and it reaches you."
        ),
        input_schema={"type": "object", "properties": {}},
    )
    async def end_call(args: dict) -> dict:
        if await hang_up():
            return _ok("Hanging up as soon as you have finished speaking.")
        return _ok("There is no call to end.")

    return [call_person, end_call]


__all__ = ["HangUp", "PlaceCall", "build"]
