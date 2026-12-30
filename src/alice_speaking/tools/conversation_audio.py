"""``conversation_audio``: books, music and sounds in a voice conversation.

Only there when ``speaking.calls.audio`` names somebody. The player is the console's
(``apps/alice-console/backend/playing``), and so are the rules: whose conversation, which files,
and that nothing starts or goes on unless they have just asked for it.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from claude_agent_sdk import SdkMcpTool, tool

Ask = Callable[..., Awaitable[dict[str, Any]]]

ACTIONS = ("find", "play", "pause", "resume", "stop", "seek", "again", "status", "text")
_WHY = {
    "off": "it isn't switched on for them",
    "not_theirs": "it only works for somebody it is switched on for, in a turn that is theirs and not in a group",
    "no_conversation": "they aren't in a voice conversation or on a call with you right now, and it can only play there",
    "nothing": "nothing has been chosen yet; use find and play",
    "not_found": "nothing like that is in the media folders. Try other words, or find with fewer",
    "not_asked": "it only starts or goes on when they have just said so themselves",
    "spoke_again": "they have said something else since, so it stays paused. Their newer message comes to you",
    "speaking": "they began to speak, so it stays paused",
    "echo": "their device doesn't cancel its echo, so you wouldn't hear them over it",
    "not_short": "only short sounds (up to 15 seconds each) from the sounds folders can be played in a row",
    "no_chapter": "there is no such chapter",
    "unreadable": "the file can't be read right now",
}


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def build(ask: Ask) -> list[SdkMcpTool[Any]]:
    @tool(
        name="conversation_audio",
        description=(
            "Play a book, music or a recording to the person you are in a voice conversation with. `action`: "
            "`find` (what there is; `what` empty lists it), `play` (`what`: words from the title or author, or an id from "
            "find; a book goes on where they were, `from_start` begins it anew), `pause`, `resume`, `stop` (puts it away; the place is kept), "
            "`seek` (`by_seconds`, `to_seconds` in the current part, or `chapter`), `status`, `text` (what was read out of a book: the last "
            "`minutes`, or where the words in `what` come up).\n"
            "Short sounds, to compare or judge them: `play` with `sounds`, one or up to 12 ids or names, played as they are, "
            'in that order, `gap_seconds` apart. `again` repeats them; when they say "again" that happens without you. You are silent '
            "while they play. What they say afterwards comes to you as a message that names the sounds.\n"
            "It pauses by itself when anybody speaks, and goes on only when they say so: resume only if they have just "
            'asked for it, never because you have finished talking. "Go on", "pause" and "go back a minute" '
            "work without you. Don't announce what they hear anyway.\n"
            "You know a book only as far as they have heard it, and `text` has just that. Never tell or hint at what comes later, "
            "also not from what you know of the book yourself: say that you two aren't there yet."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": list(ACTIONS)},
                "what": {"type": "string"},
                "sounds": {"type": "array", "items": {"type": "string"}},
                "gap_seconds": {
                    "type": "number",
                    "description": "Between the sounds. Default 0.6",
                },
                "kind": {"type": "string", "enum": ["books", "music", "sounds"]},
                "from_start": {"type": "boolean"},
                "by_seconds": {
                    "type": "number",
                    "description": "Forward, or back if negative",
                },
                "to_seconds": {"type": "number"},
                "chapter": {
                    "type": "string",
                    "description": 'Its number, a part of its name, or "next", "previous", "this" (from its beginning)',
                },
                "minutes": {"type": "number"},
            },
            "required": ["action"],
        },
    )
    async def conversation_audio(args: dict) -> dict:
        action = str(args.get("action") or "")
        if action not in ACTIONS:
            return _ok(f"`action` has to be one of {', '.join(ACTIONS)}.")
        chapter = args.get("chapter")
        if isinstance(chapter, str):
            chapter = {"next": 1, "previous": -1, "this": 0}.get(
                chapter.strip().lower(), chapter
            )
        elif chapter is not None:
            chapter = str(chapter)
        sounds = args.get("sounds")
        req = {
            "sounds": [str(s) for s in sounds]
            if isinstance(sounds, list) and sounds
            else None,
            "gap_s": args.get("gap_seconds"),
            "what": args.get("what"),
            "kind": args.get("kind"),
            "from_start": args.get("from_start"),
            "by_s": args.get("by_seconds"),
            "to_s": args.get("to_seconds"),
            "chapter": chapter,
            "minutes": args.get("minutes"),
        }
        if (
            action == "seek"
            and req["by_s"] is None
            and req["to_s"] is None
            and chapter in (None, "")
        ):
            return _ok("Say where: `by_seconds`, `to_seconds` or `chapter`.")
        got = await ask(do=action, **{k: v for k, v in req.items() if v is not None})
        now = str(got.get("now") or "")
        if got.get("ok") is not True:
            if got.get("error") == "which":
                return _ok(
                    "Several could be meant. Ask them, or play one by its id:\n"
                    + "\n".join(got.get("items") or [])
                )
            why = _WHY.get(str(got.get("error")), "the console didn't answer")
            return _ok(f"Not done: {why}. {now}".strip())
        if action == "find":
            items = got.get("items") or []
            more = f"\n…and {got['more']} more" if got.get("more") else ""
            return _ok(
                "\n".join(items) + more if items else "Nothing like that is there."
            )
        if action == "text":
            text = str(got.get("text") or "")
            return _ok(
                f"{now}\n\n{text}"
                if text
                else f"{now}\n\nNone of that was read out so far, or it wasn't written down."
            )
        return _ok(now)

    return [conversation_audio]


__all__ = ["ACTIONS", "Ask", "build"]
