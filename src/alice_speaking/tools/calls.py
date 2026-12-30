"""``call_person``, ``end_call`` and ``learn_voice``: Alice on the phone.

Only there when calls are switched on. The rules (who, when, how often) are in
:mod:`alice_speaking.calls`; the console checks the list of people again.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from claude_agent_sdk import SdkMcpTool, tool

PlaceCall = Callable[..., Awaitable[tuple[bool, str]]]
HangUp = Callable[[], Awaitable[bool]]
LearnVoice = Callable[[bool], Awaitable[dict[str, Any]]]

_LEARNING = {
    "begins": (
        "They are being told right now, by the phone itself, that you'll learn their voice from what "
        "they say next. Don't repeat that; say one easy thing, a question for example, so that they talk. When "
        "it is done, or didn't work, they are told that in the same way; don't say so yourself."
    ),
    "listening": "You are at it already: {heard_s} of about 20 seconds heard. They will be told when it is done.",
    "stopped": "Stopped. Nothing was kept. Tell them so.",
}
_NOT_LEARNING = {
    "not_enrolled": (
        "their voice isn't enrolled in the console yet, and that comes first, because it shows that it is "
        "them. They can do it under Config, Voice"
    ),
    "unclear": (
        "the request wasn't clear enough to be sure of it. If that is what they want, ask them to say, in one "
        'sentence and on their own: "Please learn my voice."'
    ),
    "not_them": (
        "that didn't sound like the person whose phone this is, and you only learn their voice. Others "
        "can enroll in the console, under Config, Voice"
    ),
    "not_now": "that only works on a call, for somebody who has just asked for it",
}


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def build(*, place_call: PlaceCall, hang_up: HangUp, learn_voice: LearnVoice) -> list[SdkMcpTool[Any]]:
    @tool(
        name="call_person",
        description=(
            "Call someone on Signal and talk with them. Their phone rings, so only "
            "do it when one of the people you may call has asked for the call, or in "
            "an emergency. Never because you think it would be nice or quicker. It "
            "rings once, for up to a minute, and you are told if nobody answers. "
            "They pick up and say hello, then they hear `opening`; what they say after that reaches you "
            "as messages in their console chat, so finish this turn right after "
            "calling.\n"
            "To read them a page of the console, a published page or a review page for example, name it in "
            "`read_page`: it is made while their phone rings and stands ready. Say in `opening` what you'll read "
            "and that they only have to say \"go\"; then it starts, without you. They can stop it by speaking."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "person": {"type": "string", "description": "Their name or address book id"},
                "opening": {
                    "type": "string",
                    "description": (
                        "What you say to their hello: a short hi, who you are and why you call, in one or "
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
                "read_page": {
                    "type": "string",
                    "description": "Only if they want something read to them: words of the page's title, or its id",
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
            str(args.get("person") or ""), opening, args.get("urgent") is True,
            **({"read_page": page} if (page := str(args.get("read_page") or "").strip()) else {}),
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

    @tool(
        name="learn_voice",
        description=(
            "On a call from their own phone, learn how the person talking to you sounds over the "
            "phone, so that you recognise them better on calls. Only when they have just asked for it "
            'in so many words ("learn my voice"). Never because it would be '
            "useful, never for somebody else, and not if you aren't sure that they said it: ask then. "
            "It keeps a voiceprint, no sound, and lets nobody do more than before. `stop`: they have "
            "changed their mind while you are learning."
        ),
        input_schema={
            "type": "object",
            "properties": {"stop": {"type": "boolean", "description": "Stop learning; nothing is kept."}},
        },
    )
    async def learn_voice_(args: dict) -> dict:
        stop = args.get("stop") is True
        got = await learn_voice(stop)
        if got.get("ok") is True and got.get("state") in _LEARNING:
            return _ok(_LEARNING[got["state"]].format(heard_s=got.get("heard_s", 0)))
        if stop:
            return _ok("You aren't learning a voice at the moment, so there is nothing to stop. What was "
                       "learned before can be deleted in the console, under Config, Voice.")
        return _ok(f"Not learned: {_NOT_LEARNING.get(str(got.get('error')), 'the console did not answer')}.")

    return [call_person, end_call, learn_voice_]


__all__ = ["HangUp", "LearnVoice", "PlaceCall", "build"]
