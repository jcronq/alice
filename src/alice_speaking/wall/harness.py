"""What a public session runs in. Three locks, each enough by itself:

* the harness is started with this list of tools, and without anything it would look for by itself (settings,
  instructions in files, its memory, skills, extensions);
* :func:`gate` is asked before every call, by name and by file;
* the whole process sits in a box (:mod:`alice_subject.box`): the kernel shows it its own folder and the system's
  programs, and lets it connect to the model and nowhere else.

If one can't be set up, the session doesn't start.
"""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import shutil
import sys
from typing import Any, Awaitable, Callable, Iterable, Optional, Sequence
from urllib.parse import urlsplit

from claude_agent_sdk import ClaudeAgentOptions, HookMatcher

from alice_subject.box import _SYSTEM, Box, BoxError, claude
from core.events import EventEmitter
from core.kernel import KernelResult, KernelSpec
from kernels.anthropic.kernel import AnthropicKernel
from kernels.pi import kernel as pi_kernel
from kernels.pi import transport as pi_transport
from kernels.tool_bridge import BRIDGE_URL_ENV, ToolBridge

from .store import Kept

SERVER = "public"
#: Of the harness's own. ToolSearch only finds what is on the list.
BUILT_IN = ("Read", "WebSearch")
OWN = ("reply", "react", "ask_home", "ask_subject_agent", "look_up", "look_in_chat", "find_out")
ALLOWED = frozenset((*BUILT_IN, "ToolSearch", *(f"mcp__{SERVER}__{n}" for n in OWN)))
MAX_S = 300
CLAUDE, PI = "claude-code", "pi-mono"
#: What Pi hasn't got itself: searching, and reading a PDF that was sent.
_PI_STAND_INS = ("mcp__harness__WebSearch", "mcp__harness__ReadPdf")
_PI_KEEP = ("ALICE_TOOL_BRIDGE_", "PI_OFFLINE", "LANG", "LC_", "TZ")


def refusal(name: str, given: Any, files: pathlib.Path) -> str:
    """Why this call may not go ahead, or ""."""
    if name not in ALLOWED:
        return f"There is no {name} here."
    if name == "Read":
        raw = given.get("file_path") if isinstance(given, dict) else None
        folder = os.path.realpath(files)
        if not isinstance(raw, str) or not os.path.isabs(raw):
            return "Give the whole path of a file that was sent to you."
        real = os.path.realpath(raw)
        if os.path.dirname(real) != folder or not os.path.isfile(real):
            return "Only files that were sent to you here can be read."
    return ""


def gate(files: pathlib.Path, refused: Callable[[str], None]) -> Callable[..., Awaitable[dict[str, Any]]]:
    async def ask(hook_input: Any, _id: Any, _context: Any) -> dict[str, Any]:
        got = hook_input if isinstance(hook_input, dict) else {}
        name = str(got.get("tool_name") or "")
        why = refusal(name, got.get("tool_input"), files)
        if not why:
            return {}
        refused(name)
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": why}}

    return ask


class _Place:
    """What :class:`Box` asks of a subject, for a public session."""

    def __init__(self, kept: Kept) -> None:
        self.name, self.folder, self.box, self.kept = "public", kept.folder, kept.box, kept.kept
        self.vault = kept.box / "scratch"
        self.ports: tuple[int, ...] = () if os.environ.get("ANTHROPIC_BASE_URL") else (443,)


class PublicBox(Box):
    """Nothing of a repository, and of the environment only what the model's side needs."""

    extra_read: tuple[str, ...] = ()
    extra_env: dict[str, str] = {}
    keep: Optional[tuple[str, ...]] = None

    def __init__(self, kept: Kept) -> None:
        super().__init__(_Place(kept))  # type: ignore[arg-type]

    def make(self) -> None:
        super().make()
        shutil.rmtree(self.root / "repo", ignore_errors=True)

    def _limits(self, command: Sequence[str], changes: bool) -> dict[str, Any]:
        limits = super()._limits(command, False)
        limits["read"] = [*_SYSTEM, command[0], str(self.root), *self.extra_read]
        # Its transcript, and what it needs while it runs. Not the files that were sent.
        limits["write"] = [str(self.root / n) for n in ("home", "tmp", "session", "scratch")]
        limits["env"] |= {"PATH": "/usr/local/bin:/usr/bin:/bin", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
                          "ENABLE_CLAUDEAI_MCP_SERVERS": "false", **self.extra_env}
        if self.keep is not None:
            limits["keep"] = list(self.keep)
        return limits


class _Claude(AnthropicKernel):
    program = ""

    def _build_options(self, spec: KernelSpec, *, append_system_prompt_path: Optional[str] = None) -> ClaudeAgentOptions:
        made = super()._build_options(spec, append_system_prompt_path=append_system_prompt_path)
        extra = dict(made.extra_args)
        extra["system-prompt-file"] = extra.pop("append-system-prompt-file")     # instead of Claude Code's own
        extra["strict-mcp-config"] = None
        return dataclasses.replace(
            made, cli_path=self.program, allowed_tools=[], tools=list(BUILT_IN), setting_sources=[], add_dirs=[], extra_args=extra)


class _Pi(pi_kernel.PiKernel):
    box: PublicBox
    program = ""

    def _stage_session_dir(self) -> Optional[str]:
        return str(self.box.root / "session")

    def _discover_mcp_tools(self) -> list[str]:
        return []

    def _build_argv(self, spec: KernelSpec, *, bridge: Optional[ToolBridge] = None, **kw: Any) -> list[str]:
        if bridge is None or not bridge.gated:
            raise BoxError("Pi would run without its gate")
        argv = super()._build_argv(spec, bridge=bridge, **kw)
        if "--tools" not in argv:
            raise BoxError("Pi would start with its own tools")
        at = argv.index("--tools") + 1
        tools = argv[at].split(",")
        if odd := [x for x in tools if x != "read" and not x.startswith((f"mcp__{SERVER}__", "mcp__harness__"))]:
            raise BoxError(f"Pi would start with other tools: {', '.join(odd)}")
        argv[at] = ",".join(x for x in tools if not x.startswith("mcp__harness__") or x in _PI_STAND_INS)
        prompt = argv.index("--append-system-prompt")
        argv[prompt] = "--system-prompt"
        self.box.extra_read = (*self.box.extra_read, os.path.dirname(argv[prompt + 1]), str(pathlib.Path(pi_kernel.__file__).parent / "extensions"))
        port = urlsplit(bridge.env[BRIDGE_URL_ENV]).port
        self.box.subject.ports = (*self.box.subject.ports, port or 0)
        argv[0] = self.box.launcher([self.program], name="pi")
        argv[1:1] = ["--no-context-files", "--no-prompt-templates", "--no-themes"]
        return argv


def _pi_at_home(box: PublicBox, model: str) -> None:
    """Pi's own folder in the box: the one provider this model is from, and its sign-in as it is now. Never the
    part of a sign-in that makes new ones: used here, it would be worth nothing any more for the admin session."""
    from kernels.pi.models_staging import ensure_pi_models_json

    ensure_pi_models_json(emit=lambda *a, **k: None)
    name = pi_kernel._normalize_pi_model(model).split("/", 1)[0]
    source = pathlib.Path(os.environ.get("PI_CODING_AGENT_DIR") or os.environ.get("PI_AGENT_DIR") or pathlib.Path.home() / ".pi" / "agent")
    known = _json(source / "models.json").get("providers", {}).get(name)
    signed_in = _json(source / "auth.json").get(name)
    folder = box.root / "home" / ".pi" / "agent"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    _keep_to(folder / "models.json", {"providers": {name: known}} if known else {})
    _keep_to(folder / "auth.json", {name: {k: ("" if k == "refresh" else v) for k, v in signed_in.items()}} if isinstance(signed_in, dict) else {})
    keep = list(_PI_KEEP)
    ports = (443,)
    if isinstance(known, dict):
        if isinstance(known.get("apiKey"), str) and known["apiKey"] in os.environ:
            keep.append(known["apiKey"])
        if isinstance(known.get("baseUrl"), str):
            url = urlsplit(known["baseUrl"])
            ports = (url.port or (443 if url.scheme == "https" else 80),)
    box.keep, box.subject.ports = tuple(keep), ports
    box.extra_env = {"PI_CODING_AGENT_DIR": str(folder)}


def _json(path: pathlib.Path) -> dict[str, Any]:
    try:
        got = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def _keep_to(path: pathlib.Path, what: Any) -> None:
    path.unlink(missing_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as fh:
        json.dump(what, fh)


def spec_for(kept: Kept, *, harness: str, model: str, system: str, servers: dict[str, Any], own: Iterable[str],
             refused: Callable[[str], None]) -> KernelSpec:
    return KernelSpec(
        model=model, cwd=kept.box, resume=kept.session_id, max_seconds=MAX_S, append_system_prompt=system, mcp_servers=servers,
        allowed_tools=[*BUILT_IN, *(f"mcp__{SERVER}__{n}" for n in own)] if harness == PI else [],
        permission_mode="bypassPermissions" if harness == CLAUDE else None, thinking="low", end_on_result=True, closeout_on_timeout=False,
        hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[gate(kept.files, refused)])]})


async def run(prompt: str, spec: KernelSpec, kept: Kept, *, harness: str, events: EventEmitter, turn_id: str,
              handlers: Sequence[Any] = ()) -> KernelResult:
    """One turn, in the box. Raises :class:`BoxError` rather than running outside of it."""
    box = PublicBox(kept)
    box.make()
    kernel: Any
    if harness == CLAUDE:
        kernel = _Claude(events, correlation_id=turn_id, silent=True)
        kernel.program = box.launcher([claude()])
    elif harness == PI:
        program = shutil.which(pi_transport.pi_bin())
        if program is None:
            raise BoxError("Pi isn't installed")
        _pi_at_home(box, spec.model)
        kernel = _Pi(events, correlation_id=turn_id, silent=True)
        kernel.box, kernel.program = box, os.path.realpath(program)
        # Pi and what it is made of, wherever npm has put it.
        box.extra_read = tuple(str(p) for p in pathlib.Path(kernel.program).parents if p.name == "node_modules")[-1:]
    else:
        raise BoxError(f"no public session on {harness}")
    return await kernel.run(prompt, spec, list(handlers))


async def try_box(kept: Kept, never: Iterable[pathlib.Path]) -> None:
    """Does the kernel really hold it in? Raises :class:`BoxError`."""
    box = PublicBox(kept)
    box.extra_read = (sys.base_prefix, sys.prefix)              # it is tried with Python
    box.make()
    await box.test(never)


__all__ = ["ALLOWED", "BUILT_IN", "BoxError", "CLAUDE", "OWN", "PI", "SERVER", "gate", "refusal", "run", "spec_for", "try_box"]
