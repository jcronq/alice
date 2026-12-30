"""The harness of a boxed turn, for Claude Code and Pi.

The same session, tools, instructions and prompt as in the owner's turns, so that the conversation and the prompt cache go on. What differs
is the process: it is in the outer box, and its shell is ours. If the box can't be built here, the harness gets no tool of its own at all.
"""

from __future__ import annotations

import dataclasses
import functools
import json
import logging
import os
import pathlib
import shutil
from typing import Any, Optional
from urllib.parse import urlsplit

from claude_agent_sdk import ClaudeAgentOptions, create_sdk_mcp_server, tool

from alice_subject.box import BoxError
from core.kernel import KernelResult, KernelSpec
from kernels import harness_tools
from kernels.anthropic.kernel import AnthropicKernel
from kernels.pi import kernel as pi_kernel
from kernels.pi import transport as pi_transport
from kernels.tool_bridge import BRIDGE_URL_ENV, ToolBridge

from ..wall import harness as public_harness
from .box import KEEP_PI, Turn

log = logging.getLogger(__name__)

CLAUDE, PI = "claude-code", "pi-mono"
#: Of the harness's own, when there is no box: nothing that opens a file or runs anything.
WITHOUT_A_BOX = ("WebSearch",)
HATCH = "hatch"


def _hatch_tool(room: Any) -> dict[str, Any]:
    """Without a shell there is no program for the hatch, so it is a tool."""
    @tool("step", "One thing outside of this turn. Without a name: what there is.",
          {"type": "object", "properties": {"name": {"type": "string"}, "args": {"type": "object"}}})
    async def step(given: dict) -> dict:
        if not given.get("name"):
            return {"content": [{"type": "text", "text": json.dumps(room.box.offered(room.grant), ensure_ascii=False)}]}
        ok, text = await room.box.use(room.grant, str(given["name"]), dict(given.get("args") or {}))
        return {"content": [{"type": "text", "text": text}], **({} if ok else {"isError": True})}

    return {HATCH: create_sdk_mcp_server(name=HATCH, version="1", tools=[step])}


def _or_no(hook: Any) -> Any:
    """A gate that breaks is a closed one."""
    @functools.wraps(hook)
    async def asked(*args: Any) -> dict[str, Any]:
        try:
            return await hook(*args)
        except Exception as exc:  # noqa: BLE001
            log.exception("home box: a hook broke")
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                           "permissionDecisionReason": f"Not done: the check of this call broke ({type(exc).__name__}). Nothing has happened."}}

    return asked


class _Claude(AnthropicKernel):
    room: Any = None

    async def run(self, prompt: str, spec: KernelSpec, handlers: Any = None) -> KernelResult:
        if self.room.turn is None:
            spec = dataclasses.replace(spec, mcp_servers={**(spec.mcp_servers or {}), **_hatch_tool(self.room)})
        return await super().run(prompt, spec, handlers)

    def _build_options(self, spec: KernelSpec, *, append_system_prompt_path: Optional[str] = None) -> ClaudeAgentOptions:
        made = super()._build_options(spec, append_system_prompt_path=append_system_prompt_path)
        if self.room.turn is None:
            return dataclasses.replace(made, tools=list(WITHOUT_A_BOX), allowed_tools=[t for t in made.allowed_tools if t.startswith("mcp__")],
                                       setting_sources=[])
        # The hooks do the work of the file tools. If one took longer than Claude Code waits, or broke, the tool would run by itself.
        hooks = {event: [dataclasses.replace(m, timeout=86400.0, hooks=[_or_no(h) if event == "PreToolUse" else h for h in m.hooks]) for m in ms]
                 for event, ms in (made.hooks or {}).items()}
        return dataclasses.replace(made, cli_path=self.room.turn.claude(pathlib.Path(spec.cwd or ".")), hooks=hooks)


class _Pi(pi_kernel.PiKernel):
    room: Any = None
    _env: Optional[dict[str, str]] = None

    async def run(self, prompt: str, spec: KernelSpec, handlers: Any = None) -> KernelResult:
        if self.room.turn is None:
            servers = {**(spec.mcp_servers or {}), **_hatch_tool(self.room)}
            spec = dataclasses.replace(
                spec, mcp_servers=servers, allowed_tools=[t for t in spec.allowed_tools if t.startswith("mcp__") or t in WITHOUT_A_BOX] + [f"mcp__{HATCH}__step"])
        # Its stand-ins for web pages and PDFs run in the daemon. This task and what it starts see these; nobody else does.
        a = harness_tools.FETCH_THROUGH.set(self.room.through)
        b = harness_tools.READ_BELOW.set(str(self.room.place.seen))
        try:
            return await super().run(prompt, spec, handlers)
        finally:
            harness_tools.FETCH_THROUGH.reset(a)
            harness_tools.READ_BELOW.reset(b)

    def _discover_mcp_tools(self) -> list[str]:
        return []                                   # other programs' servers: nobody has judged their tools

    def _build_argv(self, spec: KernelSpec, *, bridge: Optional[ToolBridge] = None, **kw: Any) -> list[str]:
        if bridge is None or not bridge.gated:
            raise BoxError("Pi would run without its gate")
        argv = super()._build_argv(spec, bridge=bridge, **kw)
        if "--tools" not in argv:
            raise BoxError("Pi would start with its own tools")
        turn: Optional[Turn] = self.room.turn
        if turn is None:
            at = argv.index("--tools") + 1
            argv[at] = ",".join(t for t in argv[at].split(",") if t.startswith("mcp__"))
            return [argv[0], "--no-context-files", *argv[1:]]
        program = shutil.which(pi_transport.pi_bin())
        if program is None:
            raise BoxError("Pi isn't installed")
        program = os.path.realpath(program)
        agent, ports, keep = _pi_at_home(turn, spec.model)
        ports.add(urlsplit(bridge.env[BRIDGE_URL_ENV]).port or 0)
        read = [str(p) for p in pathlib.Path(program).parents if p.name == "node_modules"][-1:]
        read += [os.path.dirname(argv[i + 1]) for i, a in enumerate(argv[:-1]) if a in ("--append-system-prompt", "--extension", "--fork") and os.path.isabs(argv[i + 1])]
        cwd = pathlib.Path(spec.cwd or ".").resolve()
        read += [str(cwd), *(str(d / n) for d in cwd.parents for n in ("AGENTS.md", "CLAUDE.md") if (d / n).exists())]
        steer = [str(self._steer.directory)] if self._steer is not None else []
        sessions = pi_kernel._resolve_session_dir()
        argv[0] = turn.harness([program], write=[sessions, str(agent), *steer], read=read, ports=ports, keep=(*KEEP_PI, *keep),
                               env={"HOME": str(turn.place.kept), "PI_CODING_AGENT_DIR": str(agent)})
        return argv


def _pi_at_home(turn: Turn, model: str) -> tuple[pathlib.Path, set[int], tuple[str, ...]]:
    """Pi's own folder for this turn: the provider the model is from, its sign-in without the part that makes new ones, and our shell."""
    from kernels.pi.models_staging import ensure_pi_models_json

    ensure_pi_models_json(emit=lambda *a, **k: None)
    name = pi_kernel._normalize_pi_model(model).split("/", 1)[0]
    source = pathlib.Path(os.environ.get("PI_CODING_AGENT_DIR") or os.environ.get("PI_AGENT_DIR") or pathlib.Path.home() / ".pi" / "agent")
    known = public_harness._json(source / "models.json").get("providers", {}).get(name)
    signed_in = public_harness._json(source / "auth.json").get(name)
    settings = public_harness._json(source / "settings.json")
    folder = turn.folder / "pi"
    folder.mkdir(mode=0o700, exist_ok=True)
    public_harness._keep_to(folder / "models.json", {"providers": {name: known}} if known else {})
    public_harness._keep_to(folder / "auth.json", {name: {k: ("" if k == "refresh" else v) for k, v in signed_in.items()}} if isinstance(signed_in, dict) else {})
    # Its other settings stay as they are, or the same session would be cut and condensed in another way.
    public_harness._keep_to(folder / "settings.json", {**{k: v for k, v in settings.items() if k in ("compaction", "retry", "defaultThinkingLevel")},
                                                       "shellPath": str(turn.shell)})
    for text in ("AGENTS.md", "CLAUDE.md"):
        if (source / text).is_file():
            shutil.copyfile(source / text, folder / text)
    if not isinstance(known, dict):
        return folder, {443}, ()
    url = urlsplit(known["baseUrl"]) if isinstance(known.get("baseUrl"), str) else None
    key = known.get("apiKey")
    return folder, {url.port or (443 if url.scheme == "https" else 80)} if url else {443}, (key,) if isinstance(key, str) and key in os.environ else ()


def kernel(room: Any, harness: str, events: Any, **kw: Any) -> Any:
    """In place of :func:`core.kernel.make_kernel`."""
    made: Any
    if harness == PI:
        made = _Pi(events, **kw)
    elif harness == CLAUDE:
        made = _Claude(events, **kw)
    else:
        raise BoxError(f"on {harness} nothing can hold a turn that isn't the owner's")
    made.room = room
    return made


__all__ = ["CLAUDE", "PI", "kernel"]
