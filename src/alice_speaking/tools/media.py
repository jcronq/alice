"""Films, series and books for somebody who only talks with her (:mod:`..media`).

``asks`` says in whose name a call is made. It comes from the turn; no parameter names a person, a folder, a server
or a quality. The desk asks for the permission itself, so these work in any session that can say who is asking.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from claude_agent_sdk import SdkMcpTool, tool

from ..media import Desk, No

NOBODY = "this is only for somebody you only talk with, in a turn of their own. For anybody else do it the usual way"

_TITLE = {"type": "string", "description": "Only the title"}
_ID = {"type": "string", "description": "The id from the lookup, exactly"}


def _schema(needed: tuple[str, ...], **properties: Any) -> dict[str, Any]:
    return {"type": "object", "required": list(needed), "properties": properties, "additionalProperties": False}


def build(desk: Desk, asks: Callable[[], str]) -> list[SdkMcpTool[Any]]:
    def made(name: str, description: str, schema: dict[str, Any], work: Callable[[str, dict], Awaitable[str]]) -> SdkMcpTool[Any]:
        async def call(args: dict) -> dict:
            try:
                if not (person := asks()):
                    raise No(NOBODY)
                if odd := set(args) - set(schema["properties"]):
                    raise No(f"there is no {', '.join(sorted(odd))} to give here")
                return {"content": [{"type": "text", "text": await work(person, args)}]}
            except No as exc:
                return {"content": [{"type": "text", "text": f"Not done: {exc}."}], "isError": True}

        return tool(name=name, description=description, input_schema=schema)(call)

    return [
        made("find_film_or_series", "Look up a film or a series: whether it is in the library, and if not, the id to add it with.",
             _schema(("kind", "title"), kind={"type": "string", "enum": ["film", "series"]}, title=_TITLE, year={"type": "integer"}),
             lambda who, a: desk.find(who, a.get("kind"), a.get("title"), a.get("year"))),
        made("add_film_or_series", "Add one film or series they asked for. Ask which one if several fit, and for a long series which season.",
             _schema(("id",), id=_ID, season={"type": "integer", "description": "Only this season of a series. Without it: all of them"}),
             lambda who, a: desk.add(who, a.get("id"), a.get("season"))),
        made("find_book", "Look up a book: whether it is in the library, and if not, the id to have it fetched with.",
             _schema(("title", "author"), title=_TITLE, author={"type": "string", "description": "The author's full name"}),
             lambda who, a: desk.find_book(who, a.get("title"), a.get("author"))),
        made("send_book", "Send them one book they asked for. It goes to their own reading device or into their chat; that is settled.",
             _schema(("id",), id=_ID), lambda who, a: desk.send_book(who, a.get("id"))),
        made("my_wishes", "How the films, series and books they asked for stand.", _schema(()), lambda who, a: desk.status(who)),
    ]


__all__ = ["NOBODY", "build"]
