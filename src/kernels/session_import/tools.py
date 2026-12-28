"""Names and arguments of the tools that several harnesses have.

In the neutral form a shared tool goes by its Claude Code name. A model copies
the calls it sees in its history, so each writer turns them into its harness's
own. Every other call keeps its name: it is history, and nothing looks it up.
"""

from __future__ import annotations

from typing import Any

from .conversation import ToolCall

# Claude Code → pi, with the arguments that are called something else.
_PI: dict[str, tuple[str, dict[str, str]]] = {
    "Bash": ("bash", {}),
    "Read": ("read", {"file_path": "path"}),
    "Write": ("write", {"file_path": "path"}),
    "Edit": ("edit", {"file_path": "path"}),
    "Grep": ("grep", {"-i": "ignoreCase", "-C": "context", "head_limit": "limit"}),
    "Glob": ("find", {}),
    # Stand-ins from kernels.harness_tools
    "WebFetch": ("mcp__harness__WebFetch", {}),
    "WebSearch": ("mcp__harness__WebSearch", {}),
    "Agent": ("mcp__harness__Agent", {}),
    # The native extension PiKernel loads when no MCP server brings this one
    "mcp__alice__send_message": ("mcp__alice__send_message", {}),
}
_FROM_PI = {pi: (name, {v: k for k, v in args.items()}) for name, (pi, args) in _PI.items()}
_FROM_PI["send_message"] = ("mcp__alice__send_message", {})


def to_pi(call: ToolCall) -> tuple[str, dict[str, Any]]:
    name, renamed = _PI.get(call.name, (call.name, {}))
    args = {renamed.get(k, k): v for k, v in call.args.items()}
    if call.name == "Bash" and isinstance(args.get("timeout"), (int, float)):
        args["timeout"] = _whole(args["timeout"] / 1000)  # pi counts in seconds
    if call.name == "Edit" and "old_string" in args:
        args["edits"] = [{"oldText": args.pop("old_string"), "newText": args.pop("new_string", "")}]
    return name, args


def from_pi(call_id: str, name: str, args: dict[str, Any]) -> ToolCall:
    known, renamed = _FROM_PI.get(name, (name, {}))
    args = {renamed.get(k, k): v for k, v in args.items()}
    if known == "Bash" and isinstance(args.get("timeout"), (int, float)):
        args["timeout"] = _whole(args["timeout"] * 1000)
    edits = args.get("edits")
    if known == "Edit" and isinstance(edits, list) and len(edits) == 1 and isinstance(edits[0], dict):
        del args["edits"]
        args["old_string"] = edits[0].get("oldText", "")
        args["new_string"] = edits[0].get("newText", "")
    return ToolCall(call_id, known, args)


def _whole(n: float) -> float:
    return int(n) if n == int(n) else n
