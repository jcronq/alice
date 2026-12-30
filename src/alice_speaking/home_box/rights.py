"""Which permission each tool needs in a turn that isn't the owner's. One that isn't here doesn't work there, so a new tool can't be
forgotten. The permissions are those of the record of people (``core/people/roles.yaml``), asked anew at each call.
"""

from __future__ import annotations

from typing import Any, Callable

from ..other_people import _public_page

ROOM = "room.use"
JOBS = "jobs.start"
#: Only the owner's. Not in the list as a permission of its own kind: whoever may run commands on the server may do this.
SERVER = "server.run"
#: Nobody's: it wouldn't stay in the box.
NEVER = "never"
_TALK = "chat.talk"


def _hers(*names: str) -> frozenset[str]:
    return frozenset(f"mcp__alice__{n}" for n in names)


NEEDS: dict[str, str] = {
    # Talking, and what asks by itself for whom it is.
    **dict.fromkeys(_hers("react", "answer_in_chat", "end_call", "learn_voice", "conversation_audio", "hand_over", "read_outside", "ask_subject_agent",
                          "subject_agent_status", "read_subject_notes"), _TALK),
    **dict.fromkeys(("ToolSearch", "TodoWrite"), _TALK),
    "WebSearch": "web.search",
    # In the box, by the kernel.
    **dict.fromkeys(("Bash", "Read", "Write", "Edit", "MultiEdit", "Grep", "Glob", "LS", "Skill"), ROOM),
    **dict.fromkeys(("Agent", "Task", *_hers("steer_worker", "list_workers")), JOBS),
    # Her notes. The two look at who reads the answer, too.
    **dict.fromkeys(_hers("search_notes", "read_memory"), "notes.look"),
    "mcp__alice__append_note": "notes.add",
    **dict.fromkeys(_hers("arm_state",), "home.look"),
    **dict.fromkeys(_hers("arm_goto", "arm_choreo", "arm_abort"), "home.change"),
    # Films, series and books (tools of another piece of work).
    **dict.fromkeys(_hers("find_film_or_series", "my_wishes"), "library.look"),
    "mcp__alice__add_film_or_series": "library.add",
    **dict.fromkeys(_hers("find_book", "send_book"), "books.ask"),
    # They run in the daemon, outside of any box: the way out. Her settings, her thoughts, what nobody has sorted yet.
    **dict.fromkeys(_hers("write_file", "edit_file", "read_config", "write_config", "read_directive", "write_directive", "read_notes", "read_thoughts",
                          "resolve_surface", "request_host_claude", "request_worker_reload", "request_cozylobe_reload"), SERVER),
    # These would go off later in the session as it is then, which may be the owner's.
    **dict.fromkeys(("CronCreate", "CronDelete", "CronList", "ScheduleWakeup", "Monitor"), NEVER),
}

_INSTEAD = {
    NEVER: "a timer of this kind would go off in somebody else's turn. Use the command `hatch reminder` instead",
    SERVER: "that is on the server, which is the owner's. If it is needed, propose it with the command `hatch ask-owner`: the owner sees your exact words, and "
            "a yes starts it",
    "": "this tool isn't there in this turn",
}


def needed(tool: str, given: Any, whom: Callable[[Any], str]) -> str:
    """The permission this call needs. "" for a tool nobody has judged yet. ``whom``: what it takes to write to somebody."""
    given = given if isinstance(given, dict) else {}
    if tool == "mcp__alice__send_message":
        return whom(given.get("recipient"))
    if tool == "mcp__alice__call_person":
        return whom(given.get("person")) if whom(given.get("person")) != _TALK else "calls.use"
    if tool == "WebFetch":
        return "web.search" if _public_page(given.get("url")) else NEVER
    return NEEDS.get(tool, "")


def refusal(tool: str, needs: str, why: str = "") -> str:
    """For her, in words she can pass on."""
    if tool == "WebFetch" and needs == NEVER:
        reason = "only public https:// pages can be opened"
    elif why == "needs a yes":
        return ("Not done: this needs more than a voice. Ask them to write it on Signal or in the app, then do it.")
    else:
        reason = _INSTEAD.get(needs) or f"they don't have the permission for it ({needs})"
    return f"Not done in this turn: {reason}. Nothing has happened. Don't look for another way."


__all__ = ["JOBS", "NEEDS", "NEVER", "ROOM", "SERVER", "needed", "refusal"]
