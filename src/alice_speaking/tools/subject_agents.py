"""Alice's tools for her subject agents (:mod:`..subject_agents`). They exist only while those are switched on."""

from __future__ import annotations

from typing import Any, Awaitable, Protocol

from claude_agent_sdk import SdkMcpTool, tool

from ..subject_agents import CantAsk


class Agents(Protocol):
    def describe(self) -> str: ...
    def ask(self, name: str, kind: str, text: str) -> Awaitable[str]: ...
    def status(self, name: str) -> Awaitable[str]: ...
    def read(self, name: str, query: str, note: str) -> str: ...


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _no(exc: Exception) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": f"Not done: {exc}."}], "isError": True}


def build(agents: Agents) -> list[SdkMcpTool[Any]]:
    @tool(
        "ask_subject_agent",
        "Hand something to the agent that looks after one subject. Only she changes that subject, so whatever somebody wants there goes "
        "to her. Whose wish it is goes along by itself, and what they may do is checked by her. Give the wish and what she needs to know "
        "for it, and nothing personal that the job doesn't need. You hear later what came of it and tell the person then. "
        "The agents, and what each can be asked: " + agents.describe(),
        {"type": "object", "required": ["agent", "kind", "request"], "properties": {
            "agent": {"type": "string"}, "kind": {"type": "string", "description": "One of those named for that agent"},
            "request": {"type": "string", "description": "What is wanted, in full. If it belongs to an earlier request, name its id"}}},
    )
    async def ask_subject_agent(args: dict) -> dict:
        text = str(args.get("request") or "").strip()
        try:
            if not text:
                raise CantAsk("the request is empty")
            return _ok(await agents.ask(str(args.get("agent") or ""), str(args.get("kind") or ""), text))
        except CantAsk as exc:
            return _no(exc)

    @tool(
        "subject_agent_status",
        "What the subject agents are working on and what came of the last requests.",
        {"type": "object", "properties": {"agent": {"type": "string", "description": "Only this one"}}},
    )
    async def subject_agent_status(args: dict) -> dict:
        try:
            return _ok(await agents.status(str(args.get("agent") or "")))
        except CantAsk as exc:
            return _no(exc)

    @tool(
        "read_subject_notes",
        "Look into the notes of a subject agent: search with a few words, or read one note by its path. Without either you get the "
        "newest. Notes that aren't for whoever reads your answer (spoilers, say) are left out.",
        {"type": "object", "required": ["agent"], "properties": {
            "agent": {"type": "string"}, "query": {"type": "string"}, "note": {"type": "string", "description": "A path from a search"}}},
    )
    async def read_subject_notes(args: dict) -> dict:
        try:
            return _ok(agents.read(str(args.get("agent") or ""), str(args.get("query") or ""), str(args.get("note") or "")))
        except CantAsk as exc:
            return _no(exc)

    return [ask_subject_agent, subject_agent_status, read_subject_notes]
