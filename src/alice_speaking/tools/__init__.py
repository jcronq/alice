"""Custom SDK tools for the speaking hemisphere.

Exposes dedicated affordances over the built-in Bash/Read/Write tools so the
agent has semantic operations for tending her inner life: the directive,
notes, thoughts, memory, her own runtime config, and the explicit outbox
(send_message).

Tools are built via a factory (`build`) so each one closes over the Config —
no module-level state. Plan 05 Phase 5 added a ``personae`` argument so
descriptions can substitute the configured agent + user names instead of
hardcoding ``"Alice"`` / ``"owner"``.
"""

from __future__ import annotations

import dataclasses
from typing import Any, Callable, Iterable, Optional

from claude_agent_sdk import McpSdkServerConfig, create_sdk_mcp_server

from core.config.personae import Personae, placeholder as placeholder_personae
from core.note_fields import NOBODY_KNOWS, NoteFields

from ..domain.principals import AddressBook
from ..infra.config import Config
from ..retrieval.readers import Sight, closed
from ..infra.signal_rpc import SignalRPC as SignalClient
from . import (
    answer_in_chat as answer_in_chat_tool,
    arm_control,
    calls,
    config_tools,
    conversation_audio as conversation_audio_tool,
    deploy,
    fs,
    host_claude,
    inner,
    memory,
    messaging,
    moving_out as moving_out_tool,
    search_notes,
    subject_agents as subject_agents_tool,
    workers,
    wall as wall_tool,
)


SERVER_NAME = "alice"


def _asks_first(tool_def: Any, refuses: Callable[[str, dict], str]) -> Any:
    """The same tool, which asks ``refuses(full name, input)`` before it does anything."""
    handler, name = tool_def.handler, f"mcp__{SERVER_NAME}__{tool_def.name}"

    async def asked(args: dict) -> dict:
        if why := refuses(name, args):
            return {"content": [{"type": "text", "text": why}], "isError": True}
        return await handler(args)

    return dataclasses.replace(tool_def, handler=asked)


def _python_type_to_json_schema(py_type: Any) -> dict[str, Any]:
    """Mirror of claude_agent_sdk._python_type_to_json_schema, kept local
    so the probe doesn't reach into the SDK's private API."""
    import typing as _t

    if py_type is str:
        return {"type": "string"}
    if py_type is int:
        return {"type": "integer"}
    if py_type is float:
        return {"type": "number"}
    if py_type is bool:
        return {"type": "boolean"}
    if py_type is list:
        return {"type": "array"}
    if py_type is dict:
        return {"type": "object"}
    origin = _t.get_origin(py_type)
    if origin is list:
        return {"type": "array"}
    if origin is dict:
        return {"type": "object"}
    return {"type": "string"}


def _tool_input_schema(tool_def: Any) -> dict[str, Any]:
    """Reduce an SdkMcpTool's input_schema (which may be a python type-shape
    dict like ``{'q': str}``, a full JSON Schema dict, or a TypedDict) to a
    plain JSON Schema dict that's safe to JSON-serialize for the probe."""
    schema = getattr(tool_def, "input_schema", None)
    if isinstance(schema, dict):
        if (
            "type" in schema
            and "properties" in schema
            and isinstance(schema["type"], str)
        ):
            return schema
        properties = {
            name: _python_type_to_json_schema(t) for name, t in schema.items()
        }
        return {
            "type": "object",
            "properties": properties,
            "required": list(properties.keys()),
        }
    return {"type": "object", "properties": {}}


def _tool_def_dict(tool_def: Any) -> dict[str, Any]:
    return {
        "name": getattr(tool_def, "name", "?"),
        "description": getattr(tool_def, "description", "") or "",
        "input_schema": _tool_input_schema(tool_def),
    }


def build(
    cfg: Config,
    *,
    address_book: AddressBook,
    signal: Optional[SignalClient] = None,
    sender: Optional[messaging.SendCallable] = None,
    reactor: Optional[messaging.ReactCallable] = None,
    personae: Optional[Personae] = None,
    worker_steer: Optional[workers.SteerCallable] = None,
    worker_lister: Optional[workers.ListCallable] = None,
    note_principal: Optional[Callable[[], Optional[str]]] = None,
    note_fields: Callable[[], NoteFields] = lambda: NOBODY_KNOWS,
    private_note: Callable[[dict[str, Any]], Optional[str]] = lambda given: None,
    current_acl: Optional[messaging.CurrentACL] = None,
    reply_to: Optional[messaging.ReplyTo] = None,
    may_see_notes: Optional[search_notes.MaySeeNotes] = None,
    is_private: search_notes.IsPrivate = lambda: False,
    notes_found: Callable[[Iterable[str]], None] = lambda paths: None,
    sight: Callable[[], Sight] = closed,
    place_call: Optional[calls.PlaceCall] = None,
    hang_up: Optional[calls.HangUp] = None,
    learn_voice: Optional[calls.LearnVoice] = None,
    conversation_audio: Optional[conversation_audio_tool.Ask] = None,
    answer_in_chat: Optional[answer_in_chat_tool.Post] = None,
    refuses: Optional[Callable[[str, dict], str]] = None,
    subject_agents: Optional[subject_agents_tool.Agents] = None,
    wall: Optional[wall_tool.Wall] = None,
    moving_out: Optional[moving_out_tool.Asks] = None,
) -> tuple[
    dict[str, McpSdkServerConfig],
    list[str],
    dict[str, list[dict[str, Any]]],
]:
    """Return the mcp_servers dict, the fully-qualified allowed_tools list
    for ClaudeAgentOptions, and a JSON-friendly inventory of every tool's
    full definition (name, description, JSON Schema input).

    The third return value backs the viewer's /context tab — it lets the
    page show the actual schemas Anthropic's harness sees, not just tool
    names.

    ``signal`` or ``sender`` is optional — when both are omitted the
    send_message tool is skipped (useful for tests and the think-hemisphere
    harness). Daemon callers should pass their own ``sender`` closure so the
    daemon can track whether a turn produced any outbound (missed_reply
    detection).

    ``personae`` is an :class:`core.config.personae.Personae`; its
    agent + user names interpolate into tool descriptions (Plan 05 Phase 5).
    Defaults to the placeholder personae so existing callers (tests, the
    think-hemisphere harness) don't have to load one.

    ``refuses`` says why a call may not go ahead in the running turn, or ""
    (:mod:`..other_people`); ``answer_in_chat`` is there only with it.
    """
    if personae is None:
        personae = placeholder_personae()
    tool_list: list[Any] = [
        *inner.build(cfg, personae=personae, note_principal=note_principal, note_fields=note_fields,
                     private_note=private_note),
        *memory.build(cfg, personae=personae, is_private=is_private, sight=sight),
        *config_tools.build(cfg, personae=personae),
        *fs.build(cfg, personae=personae),
        *deploy.build(cfg, personae=personae),
        *host_claude.build(cfg, personae=personae),
        *arm_control.build(cfg, personae=personae),
    ]
    if sender is not None or signal is not None:
        tool_list.extend(
            messaging.build(
                cfg,
                address_book=address_book,
                signal=signal,
                sender=sender,
                personae=personae,
                reactor=reactor,
                current_acl=current_acl,
                reply_to=reply_to,
            )
        )
    if worker_steer is not None and worker_lister is not None:
        tool_list.extend(
            workers.build(
                steer=worker_steer, lister=worker_lister, personae=personae
            )
        )
    if may_see_notes is not None:
        # Without someone to ask who is reading, there is no tool.
        tool_list.extend(
            search_notes.build(cfg, may_see_notes=may_see_notes, personae=personae, is_private=is_private,
                               on_found=notes_found, sight=sight)
        )
    if place_call is not None and hang_up is not None and learn_voice is not None:
        tool_list.extend(calls.build(place_call=place_call, hang_up=hang_up, learn_voice=learn_voice))
    if conversation_audio is not None:
        tool_list.extend(conversation_audio_tool.build(conversation_audio))
    if answer_in_chat is not None:
        tool_list.extend(answer_in_chat_tool.build(answer_in_chat))
    if subject_agents is not None:
        tool_list.extend(subject_agents_tool.build(subject_agents))
    if wall is not None:
        tool_list.extend(wall_tool.build(wall))
    if moving_out is not None:
        tool_list.extend(moving_out_tool.build(moving_out))
    if refuses is not None:
        # The daemon's gate has asked already. Not every harness has one.
        tool_list = [_asks_first(t, refuses) for t in tool_list]
    server = create_sdk_mcp_server(name=SERVER_NAME, version="0.1.0", tools=tool_list)
    # Agent SDK scopes MCP tools as `mcp__<server>__<tool>` in allowed_tools.
    allowed = [f"mcp__{SERVER_NAME}__{t.name}" for t in tool_list]
    tool_defs = {SERVER_NAME: [_tool_def_dict(t) for t in tool_list]}
    return {SERVER_NAME: server}, allowed, tool_defs
