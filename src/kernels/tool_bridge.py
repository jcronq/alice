"""One local bridge that gives any subprocess harness Alice's own tools.

Claude Code gets Alice's in-process tools (``KernelSpec.mcp_servers``) and
her ``PreToolUse`` gate (``KernelSpec.hooks``) through the Agent SDK. A
harness that runs as a separate program has neither, so this module serves
both over loopback HTTP for the length of one kernel run:

* ``POST /mcp/<server>`` — plain MCP over streamable HTTP (JSON replies) for
  every in-process SDK server in the spec, so any MCP client can use it.
* ``POST /gate`` — asks the spec's own ``PreToolUse`` hooks about one tool
  call. Answers ``{"allow": bool, "reason": str}``. Anything unexpected is
  a "no": the caller must treat every non-answer as a refusal too.
* ``POST /hello`` — the harness-side gate asks what there is to serve.
* ``POST /ready`` — it has loaded completely. The kernel refuses to run a
  gated turn whose gate never got this far.

There is one extra server, ``harness``, for abilities Claude Code has built
in and other harnesses lack (see :mod:`kernels.harness_tools`).

Access needs a random bearer token that exists only for this run. It is
handed to the harness in its environment, never in argv.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import inspect
import logging
import re
import secrets
import socket
from typing import Any, Callable, Iterable, Mapping, Optional

import uvicorn
from mcp import types as mcp_types
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route


__all__ = [
    "BRIDGE_TOKEN_ENV",
    "BRIDGE_URL_ENV",
    "HARNESS_SERVER",
    "ToolBridge",
    "claude_tool_call",
    "run_pre_tool_hooks",
]

_log = logging.getLogger(__name__)

BRIDGE_URL_ENV = "ALICE_TOOL_BRIDGE_URL"
BRIDGE_TOKEN_ENV = "ALICE_TOOL_BRIDGE_TOKEN"
HARNESS_SERVER = "harness"
_PROTOCOL_VERSION = "2025-06-18"

# Native tool names of other harnesses → what Claude Code calls them. The
# daemon's hooks are written against the Claude names.
_CLAUDE_NAMES: dict[str, str] = {
    "bash": "Bash",
    "read": "Read",
    "write": "Write",
    "edit": "Edit",
    "grep": "Grep",
    "find": "Glob",
    "ls": "LS",
    "send_message": "mcp__alice__send_message",
    f"mcp__{HARNESS_SERVER}__WebFetch": "WebFetch",
    f"mcp__{HARNESS_SERVER}__WebSearch": "WebSearch",
    f"mcp__{HARNESS_SERVER}__ReadPdf": "Read",
}

# Harness tools that ask the hooks themselves, as part of running (the hook
# IS the implementation: it starts the worker / background command). Asking
# at the gate as well would start the job twice.
_SELF_GATED = frozenset(
    {f"mcp__{HARNESS_SERVER}__Agent", f"mcp__{HARNESS_SERVER}__BackgroundBash"}
)


def claude_tool_call(name: str, tool_input: Any) -> tuple[str, dict]:
    """A harness's tool call in Claude Code's vocabulary."""
    args = dict(tool_input) if isinstance(tool_input, dict) else {}
    claude = _CLAUDE_NAMES.get(name, name)
    if claude != name and claude in ("Read", "Write", "Edit"):
        # These tools act on ``path`` and ignore a stray ``file_path``, so
        # the hooks must never judge the latter.
        args["file_path"] = args.get("path")
    return claude, args


def _matches(matcher: Any, tool_name: str) -> bool:
    if matcher in (None, "", "*"):
        return True
    return re.fullmatch(str(matcher), tool_name) is not None


async def run_pre_tool_hooks(
    hooks: Optional[Mapping[str, Any]],
    tool_name: str,
    tool_input: dict,
    *,
    tool_use_id: Optional[str] = None,
    cwd: Optional[str] = None,
    changed: Optional[dict[str, Any]] = None,
) -> Optional[str]:
    """Run the spec's ``PreToolUse`` hooks for one call.

    Returns the refusal text, or ``None`` when every hook lets it through.
    A hook that raises refuses the call. ``changed``: gets what a hook wants
    the tool to be called with instead (``updatedInput``).
    """
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": tool_name,
        "tool_input": tool_input,
        "tool_use_id": tool_use_id,
        "cwd": cwd,
    }
    for matcher in (hooks or {}).get("PreToolUse") or []:
        if not _matches(getattr(matcher, "matcher", None), tool_name):
            continue
        for hook in getattr(matcher, "hooks", None) or []:
            try:
                out = hook(payload, tool_use_id, {"signal": None})
                if inspect.isawaitable(out):
                    out = await out
            except Exception as exc:  # noqa: BLE001 — a broken gate is a closed gate
                _log.exception("PreToolUse hook failed for %s", tool_name)
                return f"Blocked: the permission check failed ({type(exc).__name__})."
            out = out if isinstance(out, dict) else {}
            specific = out.get("hookSpecificOutput") or {}
            decision = specific.get("permissionDecision")
            if changed is not None and isinstance(specific.get("updatedInput"), dict):
                changed.update(specific["updatedInput"])
            # Nobody is at the keyboard to answer an "ask".
            if decision in ("deny", "ask") or out.get("decision") == "block":
                return str(
                    specific.get("permissionDecisionReason")
                    or out.get("reason")
                    or "Blocked by the permission rules."
                )
    return None


class _Server(uvicorn.Server):
    """uvicorn that never touches the daemon's signal handlers."""

    @contextlib.contextmanager
    def capture_signals(self):  # type: ignore[override]
        yield


class ToolBridge:
    """Serves one kernel run. Use as ``async with ToolBridge(...) as b``."""

    def __init__(
        self,
        servers: Optional[Mapping[str, Any]],
        *,
        hooks: Optional[Mapping[str, Any]] = None,
        allowed_tools: Iterable[str] = (),
        cwd: Optional[str] = None,
        emit: Optional[Callable[..., None]] = None,
        tool_timeouts: Optional[Mapping[str, float]] = None,
    ) -> None:
        self._hooks = hooks
        self._allowed = frozenset(allowed_tools)
        self._cwd = cwd
        self._emit = emit or (lambda *a, **k: None)
        self._timeouts = dict(tool_timeouts or {})
        self._servers: dict[str, Any] = {}
        for name, cfg in (servers or {}).items():
            instance = cfg.get("instance") if isinstance(cfg, dict) else None
            if instance is None:
                # External (stdio/http) entry: not ours to proxy.
                self._emit("tool_bridge_server_skipped", server=str(name))
                continue
            self._servers[str(name)] = instance
        self._tools: dict[str, list[dict]] = {}
        self.token = secrets.token_urlsafe(32)
        self.url = ""
        self.gate_ready = False
        # Ids of the calls the gate let through (see :meth:`was_checked`).
        self._passed: set[str] = set()
        self._server: Optional[_Server] = None
        self._task: Optional[asyncio.Task] = None

    # -- lifecycle -------------------------------------------------------

    @property
    def gated(self) -> bool:
        return bool((self._hooks or {}).get("PreToolUse"))

    def was_checked(self, tool_use_id: Any) -> bool:
        """Whether the gate let this call through. False for a tool that ran
        means the harness isn't asking."""
        return str(tool_use_id) in self._passed

    @property
    def tool_names(self) -> list[str]:
        """``mcp__<server>__<tool>`` for every tool this run may use."""
        return [f"mcp__{s}__{t['name']}" for s, ts in self._tools.items() for t in ts]

    @property
    def env(self) -> dict[str, str]:
        return {BRIDGE_URL_ENV: self.url, BRIDGE_TOKEN_ENV: self.token}

    async def __aenter__(self) -> "ToolBridge":
        for name, instance in self._servers.items():
            self._tools[name] = await self._load_tools(name, instance)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", 0))
            sock.listen(64)
            sock.setblocking(False)
        except OSError:
            sock.close()
            raise
        self.url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        app = Starlette(
            routes=[
                Route("/hello", self._hello, methods=["POST"]),
                Route("/ready", self._ready, methods=["POST"]),
                Route("/gate", self._gate, methods=["POST"]),
                Route("/mcp/{server}", self._mcp, methods=["POST"]),
            ]
        )
        self._server = _Server(
            uvicorn.Config(
                app,
                log_level="warning",
                access_log=False,
                lifespan="off",
                timeout_graceful_shutdown=1,
                timeout_keep_alive=3600,        # else a pause in a turn costs the next call its connection
            )
        )
        self._task = asyncio.create_task(
            self._server.serve(sockets=[sock]), name="alice-tool-bridge"
        )
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            with contextlib.suppress(Exception):
                await self._task

    async def _load_tools(self, server: str, instance: Any) -> list[dict]:
        handler = instance.request_handlers.get(mcp_types.ListToolsRequest)
        if handler is None:
            return []
        result = await handler(mcp_types.ListToolsRequest(method="tools/list"))
        tools = [
            t.model_dump(by_alias=True, exclude_none=True, mode="json")
            for t in result.root.tools
        ]
        if not self._allowed:
            return tools
        return [t for t in tools if f"mcp__{server}__{t['name']}" in self._allowed]

    # -- HTTP ------------------------------------------------------------

    def _authorized(self, request: Request) -> bool:
        got = request.headers.get("authorization", "")
        return hmac.compare_digest(got.encode(), f"Bearer {self.token}".encode())

    async def _hello(self, request: Request) -> Response:
        if not self._authorized(request):
            return Response(status_code=401)
        return JSONResponse({"servers": sorted(self._tools), "gated": self.gated})

    async def _ready(self, request: Request) -> Response:
        if not self._authorized(request):
            return Response(status_code=401)
        self.gate_ready = True
        return JSONResponse({})

    async def _gate(self, request: Request) -> Response:
        if not self._authorized(request):
            return Response(status_code=401)
        try:
            body = await request.json()
            raw_name = str(body["tool_name"])
            raw_input = body.get("tool_input")
            call_id = body.get("tool_use_id")
        except Exception:  # noqa: BLE001
            return JSONResponse({"allow": False, "reason": "Blocked: unreadable tool call."})
        if raw_name in _SELF_GATED:
            self._passed.add(str(call_id))
            return JSONResponse({"allow": True})
        name, args = claude_tool_call(raw_name, raw_input)
        changed: dict[str, Any] = {}
        reason = await run_pre_tool_hooks(
            self._hooks, name, args, tool_use_id=call_id, cwd=self._cwd, changed=changed
        )
        if reason is None:
            self._passed.add(str(call_id))
        answer: dict[str, Any] = {"allow": reason is None, "reason": reason or ""}
        if reason is None and changed.get("file_path") and name in ("Read", "Write", "Edit"):
            # The harness knows it by its own name (see :func:`claude_tool_call`).
            answer["input"] = {"path": changed["file_path"]}
        return JSONResponse(answer)

    async def _mcp(self, request: Request) -> Response:
        if not self._authorized(request):
            return Response(status_code=401)
        server = request.path_params["server"]
        if server not in self._tools:
            return Response(status_code=404)
        try:
            msg = await request.json()
            method = msg["method"]
        except Exception:  # noqa: BLE001
            return Response(status_code=400)
        req_id = msg.get("id")
        if req_id is None:
            return Response(status_code=202)  # notification
        if method == "initialize":
            return self._reply(
                req_id,
                {
                    "protocolVersion": _PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": server, "version": "1"},
                },
            )
        if method == "ping":
            return self._reply(req_id, {})
        if method == "tools/list":
            return self._reply(req_id, {"tools": self._tools[server]})
        if method == "tools/call":
            params = msg.get("params") or {}
            result = await self._call(
                server, str(params.get("name") or ""), params.get("arguments") or {}
            )
            return self._reply(req_id, result)
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"unknown method {method}"},
            }
        )

    @staticmethod
    def _reply(req_id: Any, result: dict) -> Response:
        return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": result})

    async def _call(self, server: str, tool: str, args: dict) -> dict:
        full = f"mcp__{server}__{tool}"
        if not any(t["name"] == tool for t in self._tools[server]):
            return _error(f"unknown tool {full}")
        handler = self._servers[server].request_handlers[mcp_types.CallToolRequest]
        call = handler(
            mcp_types.CallToolRequest(
                method="tools/call",
                params=mcp_types.CallToolRequestParams(name=tool, arguments=args),
            )
        )
        timeout = self._timeouts.get(full)
        try:
            result = await asyncio.wait_for(call, timeout)
        except asyncio.TimeoutError:
            self._emit("tool_bridge_timeout", tool=full, seconds=timeout)
            return _error(f"error: {tool} timed out after {timeout:.0f}s")
        except Exception as exc:  # noqa: BLE001 — becomes the tool's own error
            _log.exception("bridged tool %s failed", full)
            return _error(f"error: {type(exc).__name__}: {exc}")
        return result.root.model_dump(by_alias=True, exclude_none=True, mode="json")


def _error(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": True}
