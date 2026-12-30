"""``answer_in_chat``: write into the console thread the running turn came from.

For turns in which commands are refused (:mod:`..other_people`), where
``status-chat --thread`` can't be used. It takes the words and nothing else: whose
thread it is, the daemon knows. There only while ``speaking.other_people.lock`` is on.
"""

from __future__ import annotations

from typing import Any, Callable

from claude_agent_sdk import SdkMcpTool, tool

#: Posts the text; returns why it couldn't, or "".
Post = Callable[[str], str]


def build(post: Post) -> list[SdkMcpTool[Any]]:
    @tool(
        name="answer_in_chat",
        description=(
            "Answer somebody in their own console chat thread (not the main one), in the turn "
            "their message there started. Use it instead of the status-chat command, which is "
            "refused in such a turn. Takes only the text; it always goes to that person's thread."
        ),
        input_schema={"text": str},
    )
    async def answer_in_chat(args: dict) -> dict:
        text = str(args.get("text") or "").strip()
        why = post(text) if text else "text must not be empty"
        return {"content": [{"type": "text", "text": f"error: {why}" if why else "posted in their chat thread"}],
                **({"isError": True} if why else {})}

    return [answer_in_chat]


__all__ = ["Post", "build"]
