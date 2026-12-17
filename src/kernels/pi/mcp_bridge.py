"""HTTP MCP server discovery for the pi kernel.

Pi has no MCP client. PiKernel bridges that gap with a native pi
extension (``extensions/mcp-bridge.js``) that connects to every
streamable-HTTP MCP server in a config file and registers each remote
tool as a pi tool named ``mcp__<server>__<tool>``. Pi filters extension
tools against the ``--tools`` allowlist, so the kernel also has to know
the tool names up front — this module does that discovery in Python
(same ``initialize`` → ``notifications/initialized`` → ``tools/list``
handshake as the JS side) and caches the result for
:data:`_CACHE_TTL_SECONDS` so the per-turn cost is negligible.

Config file
-----------
Resolved as ``$ALICE_PI_MCP_CONFIG`` if set, else
``/home/alice/alice-mind/config/mcp-servers.json``. Same shape as
Claude Code's ``.mcp.json``::

    {
      "mcpServers": {
        "manga-ui": {
          "type": "http",
          "url": "http://169.254.1.2:8200/mcp",
          "headers": {"Authorization": "Bearer ..."}
        }
      }
    }

Only ``"type": "http"`` (streamable HTTP) is supported; other entries
are skipped. ``headers`` is optional. A missing file means no bridge
and zero behavior change. A server that is down is skipped (the turn
still runs, minus that server's tools).

Server and tool names are sanitized to ``[A-Za-z0-9_-]`` (anything
else becomes ``_``) when building the pi tool name, because model
providers reject other characters in tool names. The JS extension
applies the identical rule.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx


__all__ = [
    "MCP_CONFIG_ENV",
    "DEFAULT_MCP_CONFIG",
    "McpDiscovery",
    "resolve_config_path",
    "load_http_servers",
    "pi_tool_name",
    "discover",
    "clear_cache",
]


MCP_CONFIG_ENV = "ALICE_PI_MCP_CONFIG"
DEFAULT_MCP_CONFIG = "/home/alice/alice-mind/config/mcp-servers.json"
PROTOCOL_VERSION = "2025-06-18"

_LIST_TIMEOUT_SECONDS = 3.0
_CACHE_TTL_SECONDS = 60.0
_NAME_SANITIZE_RE = re.compile(r"[^A-Za-z0-9_-]")


@dataclass
class McpDiscovery:
    """Result of one discovery pass over the config file.

    ``tools`` maps server name → list of pi tool names
    (``mcp__<server>__<tool>``). ``errors`` maps server name → short
    error string for servers that were configured but unreachable.
    """

    config_path: str
    tools: dict[str, list[str]] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)

    @property
    def tool_names(self) -> list[str]:
        return [name for names in self.tools.values() for name in names]


_cache: dict[tuple[str, float], tuple[float, Optional[McpDiscovery]]] = {}
_cache_lock = threading.Lock()


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def resolve_config_path() -> str:
    return os.environ.get(MCP_CONFIG_ENV) or DEFAULT_MCP_CONFIG


def pi_tool_name(server: str, tool: str) -> str:
    return (
        f"mcp__{_NAME_SANITIZE_RE.sub('_', server)}__{_NAME_SANITIZE_RE.sub('_', tool)}"
    )


def load_http_servers(path: str) -> dict[str, dict[str, Any]]:
    """Return ``{name: {"url": ..., "headers": {...}}}`` for every
    http-type server in the config. Missing / unreadable / malformed
    file → ``{}``."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    if not isinstance(servers, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for name, cfg in servers.items():
        if not isinstance(cfg, dict) or cfg.get("type") != "http":
            continue
        url = cfg.get("url")
        if not isinstance(url, str) or not url:
            continue
        headers = cfg.get("headers") or {}
        if not isinstance(headers, dict):
            headers = {}
        out[str(name)] = {
            "url": url,
            "headers": {str(k): str(v) for k, v in headers.items()},
        }
    return out


def _parse_rpc_response(resp: httpx.Response, req_id: int) -> dict[str, Any]:
    """Pull the JSON-RPC response for ``req_id`` out of either a plain
    JSON body or an SSE (``text/event-stream``) body."""
    ctype = resp.headers.get("content-type", "")
    messages: list[Any] = []
    if "text/event-stream" in ctype:
        for line in resp.text.splitlines():
            if line.startswith("data:"):
                payload = line[5:].strip()
                if not payload:
                    continue
                try:
                    messages.append(json.loads(payload))
                except ValueError:
                    continue
    else:
        body = resp.json()
        messages = body if isinstance(body, list) else [body]
    for msg in messages:
        if isinstance(msg, dict) and msg.get("id") == req_id:
            if "error" in msg:
                raise RuntimeError(f"rpc error: {msg['error']}")
            result = msg.get("result")
            return result if isinstance(result, dict) else {}
    raise RuntimeError("no JSON-RPC response in body")


def _list_server_tools(
    url: str, headers: dict[str, str], *, timeout: float
) -> list[str]:
    """Run the MCP handshake against one server; return raw tool names."""
    base_headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        **headers,
    }
    with httpx.Client(timeout=timeout) as client:
        resp = client.post(
            url,
            headers=base_headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "alice-pi-kernel", "version": "1"},
                },
            },
        )
        resp.raise_for_status()
        _parse_rpc_response(resp, 1)
        session_headers = dict(base_headers)
        session_headers["MCP-Protocol-Version"] = PROTOCOL_VERSION
        sid = resp.headers.get("mcp-session-id")
        if sid:
            session_headers["Mcp-Session-Id"] = sid
        client.post(
            url,
            headers=session_headers,
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        names: list[str] = []
        cursor: Optional[str] = None
        req_id = 2
        while True:
            params: dict[str, Any] = {"cursor": cursor} if cursor else {}
            resp = client.post(
                url,
                headers=session_headers,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "tools/list",
                    "params": params,
                },
            )
            resp.raise_for_status()
            result = _parse_rpc_response(resp, req_id)
            for tool in result.get("tools") or []:
                if isinstance(tool, dict) and isinstance(tool.get("name"), str):
                    names.append(tool["name"])
            cursor = result.get("nextCursor")
            req_id += 1
            if not cursor or req_id > 50:
                break
        return names


def discover(
    path: Optional[str] = None,
    *,
    timeout: float = _LIST_TIMEOUT_SECONDS,
    ttl: float = _CACHE_TTL_SECONDS,
) -> Optional[McpDiscovery]:
    """Discover bridged tool names. Returns ``None`` when there's no
    config file or it lists no http servers (→ no bridge at all).

    Cached per (path, mtime) for ``ttl`` seconds, failures included, so
    a down server costs at most one timeout per minute.
    """
    path = path or resolve_config_path()
    try:
        mtime = os.stat(path).st_mtime
    except OSError:
        return None
    key = (path, mtime)
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit is not None and now - hit[0] < ttl:
            return hit[1]
    servers = load_http_servers(path)
    if not servers:
        result: Optional[McpDiscovery] = None
    else:
        result = McpDiscovery(config_path=path)
        for name, cfg in servers.items():
            try:
                raw = _list_server_tools(cfg["url"], cfg["headers"], timeout=timeout)
            except Exception as exc:  # noqa: BLE001 — any failure = skip server
                result.errors[name] = f"{type(exc).__name__}: {exc}"[:300]
                continue
            result.tools[name] = [pi_tool_name(name, t) for t in raw]
    with _cache_lock:
        _cache[key] = (now, result)
    return result
