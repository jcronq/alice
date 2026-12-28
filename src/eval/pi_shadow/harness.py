"""PiKernel as Speaking would run it, with the shadow's locks around it.

Same command line, tools, descriptions, skills and system prompt. Different is
only who answers a tool call: :class:`ShadowBridge` takes the place of
``ToolBridge`` and never calls a handler of Alice's.
"""

from __future__ import annotations

import contextlib
import json
import pathlib
import time
from dataclasses import dataclass, field
from importlib import resources
from typing import Any, AsyncIterator, Callable, Optional

from claude_agent_sdk import create_sdk_mcp_server, tool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from core.kernel import KernelSpec
from kernels.harness_tools import harness_server
from kernels.pi.kernel import PiKernel
from kernels.tool_bridge import HARNESS_SERVER, ToolBridge

from .loops import LoopGuard
from .policy import Policy

# harness_server offers Agent and background commands only to a run that has a
# hook to hand them to. This one is never asked: the policy answers instead.
_HOOKS = {"PreToolUse": [None]}


def alice_server(definitions: list[dict[str, Any]]) -> Any:
    """Speaking's tools by description only. There is nothing behind them."""

    async def nothing(_args: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("a shadow run must not reach a tool's handler")

    return create_sdk_mcp_server(
        name="alice",
        version="1",
        tools=[tool(d["name"], d["description"], d["input_schema"])(nothing) for d in definitions],
    )


class ShadowBridge(ToolBridge):
    def __init__(self, policy: Policy, servers: dict[str, Any], **kwargs: Any) -> None:
        super().__init__(servers, **kwargs)
        self._policy = policy

    @property
    def gated(self) -> bool:
        return True

    async def _gate(self, request: Request) -> Response:
        if not self._authorized(request):
            return Response(status_code=401)
        try:
            body = await request.json()
            name, call_id = str(body["tool_name"]), str(body.get("tool_use_id"))
        except Exception:  # noqa: BLE001
            return JSONResponse({"allow": False, "reason": "Not available."})
        reason = self._policy.gate(name, body.get("tool_input"), call_id)
        if reason is None:
            self._passed.add(call_id)
        return JSONResponse({"allow": reason is None, "reason": reason or ""})

    async def _call(self, server: str, tool: str, args: dict) -> dict:
        return await self._policy.answer(f"mcp__{server}__{tool}", args)

    async def _mcp(self, request: Request) -> Response:
        """Also ``/mcp/pi``, where extensions/shadow-tools.js takes the calls
        of pi's own bash, edit and write."""
        if request.path_params["server"] != "pi":
            return await super()._mcp(request)
        if not self._authorized(request):
            return Response(status_code=401)
        body = await request.json()
        if body.get("ready"):
            self._policy.stand_ins_ready = True
            return JSONResponse({})
        return JSONResponse(await self._policy.answer(str(body["name"]), body.get("arguments")))


@dataclass
class ModelCall:
    """One request to the model, as pi reports it."""

    started: float
    first: Optional[float] = None
    ended: Optional[float] = None
    usage: dict[str, int] = field(default_factory=dict)
    stop: str = ""
    error: str = ""


class Condensed(Exception):
    """pi has condensed its session, or was not going to. Ends the run before
    the prompt is sent."""


class Looped(Exception):
    """The model went on after there were no more tools. Ends the run."""


class Tap:
    """Sits in front of the translator and notes when what happened."""

    def __init__(self, translator: Any, *, only_condense: bool = False, guard: Optional[LoopGuard] = None) -> None:
        self._translator = translator
        self._guard = guard or LoopGuard()
        self._only_condense = only_condense
        #: pi's ``compaction_end`` event, with ``seconds``.
        self.condensed: dict[str, Any] = {}
        self._condensing = 0.0
        #: Called with the number of the request that begins.
        self.on_request: Callable[[int], None] = lambda _n: None
        self.requests: list[ModelCall] = []
        self.texts: list[str] = []
        self.tool_calls: list[dict[str, Any]] = []
        self.retries = 0
        self.compactions = 0

    async def handle(self, event: dict[str, Any], handlers: Any) -> None:
        self._note(event, time.time())
        if self._only_condense and event.get("type") in ("compaction_end", "agent_start"):
            raise Condensed
        if self._guard.over:
            raise Looped
        await self._translator.handle(event, handlers)

    def _note(self, event: dict[str, Any], now: float) -> None:
        kind = event.get("type")
        message: dict[str, Any] = event.get("message") or {}
        if kind == "turn_start":
            self.requests.append(ModelCall(now))
            self.on_request(len(self.requests))
        elif kind == "auto_retry_start":
            self.retries += 1
        elif kind == "compaction_start":
            self.compactions += 1
            self._condensing = now
        elif kind == "compaction_end":
            self.condensed = {**event, "seconds": round(now - self._condensing, 1)}
        elif kind == "tool_execution_end":
            for call in self.tool_calls:
                if call["id"] == event.get("toolCallId"):
                    call["is_error"] = bool(event.get("isError"))
                    call["result"] = _text_of((event.get("result") or {}).get("content"))
                    self._guard.result(call["name"], call["args"], call["result"])
        elif kind == "message_update" and self.requests:
            # Text, a tool call or a thought: the model has read the prompt.
            self.requests[-1].first = self.requests[-1].first or now
        elif kind == "message_end" and message.get("role") == "assistant" and self.requests:
            request = self.requests[-1]
            request.ended = now
            usage = message.get("usage") or {}
            request.usage = {
                "read": int(usage.get("input") or 0),
                "cached": int(usage.get("cacheRead") or 0),
                "written": int(usage.get("output") or 0),
            }
            request.stop = str(message.get("stopReason") or "")
            request.error = str(message.get("errorMessage") or "")
            self.texts.append(_text_of(message.get("content")))
            calls = [b for b in message.get("content") or [] if b.get("type") == "toolCall"]
            self.tool_calls += [{"id": b.get("id"), "name": b.get("name"), "args": b.get("arguments")} for b in calls]
            self._guard.reply(len(calls))


def _text_of(content: Any) -> str:
    return "\n".join(
        str(b.get("text") or "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text"
    )


class ShadowPiKernel(PiKernel):
    """``policy`` answers this run's tool calls. ``tap`` has its numbers."""

    def __init__(self, emitter: Any, *, policy: Policy, only_condense: bool = False) -> None:
        super().__init__(emitter)
        self._policy = policy
        self._only_condense = only_condense
        self.on_request: Callable[[int], None] = lambda _n: None
        self.tap: Optional[Tap] = None

    @contextlib.asynccontextmanager
    async def _open_bridge(self, spec: KernelSpec) -> AsyncIterator[ToolBridge]:
        cwd = str(spec.cwd)
        extras = harness_server(spec.allowed_tools, hooks=_HOOKS, cwd=cwd)
        servers = dict(spec.mcp_servers or {})
        names = list(spec.allowed_tools)
        if extras is not None:
            servers[HARNESS_SERVER] = extras.config
            names += extras.names
        async with ShadowBridge(
            self._policy, servers, allowed_tools=names, cwd=cwd, emit=self._emit
        ) as bridge:
            yield bridge

    async def _launch(self, prompt: str, spec: KernelSpec, translator: Any, handlers: Any, **kw: Any) -> None:
        self.tap = Tap(translator, only_condense=self._only_condense, guard=self._policy.guard)
        self.tap.on_request = self.on_request
        await super()._launch(prompt, spec, self.tap, handlers, **kw)  # type: ignore[arg-type]

    def _build_argv(self, spec: KernelSpec, **kw: Any) -> list[str]:
        argv = super()._build_argv(spec, **kw)
        # Before alice-bridge.js, which takes the bridge's address away.
        at = argv.index("--extension")
        path = str(resources.files("eval.pi_shadow").joinpath("extensions", "shadow-tools.js"))
        return [*argv[:at], "--extension", path, *argv[at:]]

    def _discover_mcp_tools(self) -> list[str]:
        return []  # servers on other machines: not in a shadow


def install_search(directory: pathlib.Path, node: str) -> list[str]:
    """``rg`` and ``fd`` as pi finds them on the ``PATH``: extensions/search.cjs
    in front of the real ones."""
    script = resources.files("eval.pi_shadow").joinpath("extensions", "search.cjs").read_text()
    directory.mkdir(mode=0o700, exist_ok=True)
    installed = []
    for name, programs in (("rg", ("/usr/bin/rg",)), ("fd", ("/usr/bin/fdfind", "/usr/bin/fd"))):
        real = next((str(pathlib.Path(p).resolve()) for p in programs if pathlib.Path(p).exists()), None)
        if real is None:
            continue
        path = directory / name
        path.write_text(f"#!{node}\n" + script.replace("PROGRAM", json.dumps(real), 1))
        path.chmod(0o700)
        installed.append(str(path))
    return installed


def pi_limits(
    *, command: list[str], write: list[str], read: list[str], ports: list[int], search: list[str]
) -> dict[str, Any]:
    """What :mod:`.launch_pi` lets the program do: node, and the two search
    tools behind ``grep`` and ``find``. No shell."""
    programs = [command[0], "/usr/bin/rg", "/usr/bin/fdfind", "/usr/bin/fd", *search]
    loaders = ["/lib64/ld-linux-x86-64.so.2", "/lib/ld-linux-aarch64.so.1"]
    execute = [str(pathlib.Path(p).resolve()) for p in [*programs, *loaders] if pathlib.Path(p).exists()]
    return {"command": command, "write": write, "read": read, "execute": execute, "ports": ports}


def write_json(path: pathlib.Path, data: Any) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1))
    path.chmod(0o600)
