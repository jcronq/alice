"""``conversation_audio``: books, music, sounds and pages of the console in a voice conversation.

Only there when ``speaking.calls.audio`` names somebody. The player is the console's
(``apps/alice-console/backend/playing``), and so are the rules: whose conversation, which files,
and that nothing starts or goes on unless they have just asked for it.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from claude_agent_sdk import SdkMcpTool, tool

Ask = Callable[..., Awaitable[dict[str, Any]]]

ACTIONS = ("find", "play", "prepare", "pause", "resume", "stop", "seek", "again", "status", "text")
_WHY = {
    "off": "it isn't switched on for them",
    "not_theirs": "it only works for somebody it is switched on for, in a turn that is theirs and not in a group",
    "no_conversation": "they aren't in a voice conversation or on a call with you right now, and it can only play there",
    "nothing": "nothing has been chosen yet; use find and play",
    "not_found": "nothing like that is in the media folders. Try other words, or find with fewer",
    "not_asked": "it only starts or goes on when they have just said so themselves",
    "spoke_again": "they have said something else since, so it stays paused. Their newer message comes to you",
    "not_heard": "they said something before it began, so nothing of it was heard. Their newer message comes to you",
    "no_announcement": "every row in `next_up` needs an `announce`",
    "speaking": "they began to speak, so it stays paused",
    "echo": "their device doesn't cancel its echo, so you wouldn't hear them over it",
    "not_short": "only short sounds (up to 15 seconds each) from the sounds folders can be played in a row",
    "no_chapter": "there is no such chapter or section",
    "company": "that page is about them, and somebody else may be listening. It can be read on a private call",
    "not_allowed": "they may not open the console's pages",
    "no_text": "there is nothing on that page that can be read out",
    "unreadable": "the file can't be read right now",
}


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def build(ask: Ask) -> list[SdkMcpTool[Any]]:
    @tool(
        name="conversation_audio",
        description=(
            "Play a book, music or a recording to the person you are in a voice conversation with, or read them a page of the console. `action`: "
            "`find` (what there is; `what` empty lists it), `play` (`what`: words from the title or author, or an id from "
            "find; a book goes on where they were, `from_start` begins it anew), `pause`, `resume`, `stop` (puts it away; the place is kept), "
            "`seek` (`by_seconds`, `to_seconds` in the current part, or `chapter`), `status`, `text` (what was read out of a book: the last "
            "`minutes`, or where the words in `what` come up).\n"
            "Short sounds, to compare or judge them: `play` with `sounds`, one or up to 12 ids or names, played as they are, "
            'in that order, `gap_seconds` apart. `again` repeats them; when they say "again" that happens without you. You are silent '
            "while they play. What they say afterwards comes to you as a message that names the sounds.\n"
            "They don't want a sound without being told what is coming. So give `announce`, a few words for the ear (\"Number three, the "
            'lower one."): it is spoken first and the sound follows at once. Don\'t announce it in any other way.\n'
            "More than one to go through: put all that come after it into `next_up` right away, each with its own `announce`, or have all of them "
            'ready with `prepare` and tell them to say "go". Then "go", "next" or "keep. Next." starts the next one at once; without '
            "that they wait eight seconds for each, for your turn. You still hear what they say to each. Change what is left with `prepare`.\n"
            "All you say and play is heard in the order in which you ask for it. This returns when it has been heard (a book: when it has "
            "begun), or says that it still waits. What you want to say about a sound afterwards, you say after that.\n"
            "A book pauses by itself when anybody speaks, and goes on only when they say so: resume only if they have just "
            'asked for it. If it was you who spoke, it goes on without you. "Go on", "pause" and "go back a minute" '
            "work without you.\n"
            "A page (kind `pages`): any text page of the console that they may open, published pages, review pages and their documents, "
            "Model notes. It plays like a book, in the console's reading voice, and keeps the place the page's own Read aloud button has. "
            'Never read a page out yourself. `chapter` is a heading: "go to the decisions" is `seek` with `chapter`: "decisions", and works '
            "without you, too. When they remark on something in it, look with `text` first: it has the sentences they heard last, under "
            "their headings, the last one where it stopped. So you know which place they mean.\n"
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
                "announce": {
                    "type": "string",
                    "description": "For `play`: spoken right before it, as if that were you",
                },
                "next_up": {
                    "type": "array",
                    "description": 'For `play` and `prepare`: short sounds that stand ready, a row for each "next". Replaces what stood ready before',
                    "items": {
                        "type": "object",
                        "properties": {
                            "announce": {"type": "string"},
                            "sounds": {"type": "array", "items": {"type": "string"}},
                            "gap_seconds": {"type": "number"},
                        },
                        "required": ["announce", "sounds"],
                    },
                },
                "kind": {"type": "string", "enum": ["books", "music", "sounds", "pages"]},
                "from_start": {"type": "boolean"},
                "by_seconds": {
                    "type": "number",
                    "description": "Forward, or back if negative",
                },
                "to_seconds": {"type": "number"},
                "chapter": {
                    "type": "string",
                    "description": 'Its number, a part of its name, or "next", "previous", "this" (from its beginning). Of a page: a heading. With `play`: begin there',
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
        sounds, rows = args.get("sounds"), args.get("next_up")
        if action == "prepare" and not rows:
            return _ok("Say what: `next_up`.")
        req = {
            "announce": args.get("announce"),
            "next_up": [
                {"announce": r.get("announce"), "sounds": r.get("sounds"), "gap_s": r.get("gap_seconds")}
                for r in rows
                if isinstance(r, dict)
            ]
            if isinstance(rows, list) and rows and action in ("play", "prepare")
            else None,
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
            if n := got.get("n"):
                now = f"That was row {n} of `next_up`; nothing was made ready. {now}"
            if got.get("error") == "which":
                return _ok(
                    f"{now}\n".lstrip()
                    + "Several could be meant. Ask them, or play one by its id:\n"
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
