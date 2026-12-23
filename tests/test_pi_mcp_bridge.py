"""Tests for the pi kernel's HTTP MCP bridge (kernels.pi.mcp_bridge +
extensions/mcp-bridge.js wiring in PiKernel._build_argv)."""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from core.events import CapturingEmitter
from core.kernel import KernelSpec

from kernels.pi import kernel as pi_kernel_mod
from kernels.pi import mcp_bridge
from kernels.pi.kernel import PiKernel, _mcp_bridge_extension_path


_TOOLS = [
    {
        "name": "generate_page",
        "description": "Generate a manga page.\nSlow.",
        "inputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {"prompt": {"type": "string"}, "n": {"type": "integer"}},
            "required": ["prompt"],
        },
    },
    {"name": "list.pages", "description": "List pages."},
]


class _StubMcp(BaseHTTPRequestHandler):
    sse = False
    calls: list[dict] = []

    def log_message(self, *a: Any) -> None:  # silence
        pass

    def _reply(self, payload: dict, *, session: bool = False) -> None:
        if self.sse:
            body = f"event: message\ndata: {json.dumps(payload)}\n\n".encode()
            ctype = "text/event-stream"
        else:
            body = json.dumps(payload).encode()
            ctype = "application/json"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        if session:
            self.send_header("Mcp-Session-Id", "sess-123")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.calls.append({"msg": msg, "session": self.headers.get("Mcp-Session-Id")})
        method = msg.get("method")
        if "id" not in msg:
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if method == "initialize":
            self._reply(
                {
                    "jsonrpc": "2.0",
                    "id": msg["id"],
                    "result": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "stub", "version": "0"},
                        "instructions": "Use generate_page for art.",
                    },
                },
                session=True,
            )
        elif method == "tools/list":
            self._reply(
                {"jsonrpc": "2.0", "id": msg["id"], "result": {"tools": _TOOLS}}
            )
        elif method == "tools/call":
            args = msg["params"]["arguments"]
            if args.get("prompt") == "fail":
                result = {
                    "content": [{"type": "text", "text": "boom"}],
                    "isError": True,
                }
            else:
                result = {
                    "content": [
                        {"type": "text", "text": f"made {args.get('prompt')}"},
                        {"type": "image", "data": "aGVsbG8=", "mimeType": "image/png"},
                    ]
                }
            self._reply({"jsonrpc": "2.0", "id": msg["id"], "result": result})
        else:
            self._reply(
                {
                    "jsonrpc": "2.0",
                    "id": msg["id"],
                    "error": {"code": -32601, "message": "nope"},
                }
            )


@pytest.fixture
def stub_server():
    started: list[ThreadingHTTPServer] = []

    def start(*, sse: bool = False) -> str:
        handler = type("H", (_StubMcp,), {"sse": sse, "calls": []})
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        started.append(srv)
        start.handlers.append(handler)  # type: ignore[attr-defined]
        return f"http://127.0.0.1:{srv.server_address[1]}/mcp"

    start.handlers = []  # type: ignore[attr-defined]
    yield start
    for srv in started:
        srv.shutdown()
        srv.server_close()


@pytest.fixture(autouse=True)
def _clear_cache():
    mcp_bridge.clear_cache()
    yield
    mcp_bridge.clear_cache()


def _write_config(tmp_path, monkeypatch, servers: dict) -> str:
    path = tmp_path / "mcp-servers.json"
    path.write_text(json.dumps({"mcpServers": servers}))
    monkeypatch.setenv("ALICE_PI_MCP_CONFIG", str(path))
    return str(path)


def _kernel() -> tuple[PiKernel, CapturingEmitter]:
    emitter = CapturingEmitter()
    return PiKernel(emitter), emitter


def _tools_arg(argv: list[str]) -> list[str]:
    return argv[argv.index("--tools") + 1].split(",")


EXPECTED = ["mcp__manga-ui__generate_page", "mcp__manga-ui__list_pages"]


@pytest.mark.parametrize("sse", [False, True])
def test_argv_includes_bridge_and_tool_names(tmp_path, monkeypatch, stub_server, sse):
    url = stub_server(sse=sse)
    _write_config(tmp_path, monkeypatch, {"manga-ui": {"type": "http", "url": url}})
    kernel, emitter = _kernel()
    argv = kernel._build_argv(KernelSpec(model="m", allowed_tools=["Bash"]))

    assert _mcp_bridge_extension_path() in argv
    assert argv[argv.index(_mcp_bridge_extension_path()) - 1] == "--extension"
    assert _tools_arg(argv) == ["bash", *EXPECTED]
    events = [e for e in emitter.events if e["event"] == "pi_mcp_bridge"]
    assert events and events[0]["servers"] == {"manga-ui": 2}


def test_session_id_carried_after_initialize(stub_server):
    url = stub_server()
    names = mcp_bridge._list_server_tools(url, {"X-Test": "1"}, timeout=3)
    assert names == ["generate_page", "list.pages"]
    calls = stub_server.handlers[-1].calls
    assert [c["msg"]["method"] for c in calls] == [
        "initialize",
        "notifications/initialized",
        "tools/list",
    ]
    assert calls[0]["session"] is None
    assert calls[1]["session"] == calls[2]["session"] == "sess-123"


def test_allowed_mcp_tool_not_reported_dropped(tmp_path, monkeypatch, stub_server):
    url = stub_server()
    _write_config(tmp_path, monkeypatch, {"manga-ui": {"type": "http", "url": url}})
    kernel, emitter = _kernel()
    argv = kernel._build_argv(
        KernelSpec(
            model="m",
            allowed_tools=["Read", "mcp__manga-ui__generate_page", "mcp__other__x"],
        ),
    )
    assert _tools_arg(argv) == ["read", *EXPECTED]
    dropped = [e["tool"] for e in emitter.events if e["event"] == "pi_tool_dropped"]
    assert dropped == ["mcp__other__x"]


def test_no_tools_list_still_loads_bridge(tmp_path, monkeypatch, stub_server):
    url = stub_server()
    _write_config(tmp_path, monkeypatch, {"manga-ui": {"type": "http", "url": url}})
    kernel, _ = _kernel()
    argv = kernel._build_argv(KernelSpec(model="m"))
    assert _mcp_bridge_extension_path() in argv
    assert "--tools" not in argv


def test_no_config_is_unchanged(monkeypatch, tmp_path):
    monkeypatch.setenv("ALICE_PI_MCP_CONFIG", str(tmp_path / "missing.json"))
    kernel, emitter = _kernel()
    argv = kernel._build_argv(KernelSpec(model="m", allowed_tools=["Bash"]))
    assert _mcp_bridge_extension_path() not in argv
    assert _tools_arg(argv) == ["bash"]
    assert not [e for e in emitter.events if e["event"].startswith("pi_mcp")]


def test_non_http_servers_ignored(tmp_path, monkeypatch):
    _write_config(tmp_path, monkeypatch, {"local": {"type": "stdio", "command": "x"}})
    kernel, emitter = _kernel()
    argv = kernel._build_argv(KernelSpec(model="m", allowed_tools=["Bash"]))
    assert _mcp_bridge_extension_path() not in argv
    assert not [e for e in emitter.events if e["event"].startswith("pi_mcp")]


def test_unreachable_server_skipped(tmp_path, monkeypatch, stub_server):
    up = stub_server()
    _write_config(
        tmp_path,
        monkeypatch,
        {
            "down": {"type": "http", "url": "http://127.0.0.1:1/mcp"},
            "manga-ui": {"type": "http", "url": up},
        },
    )
    kernel, emitter = _kernel()
    argv = kernel._build_argv(KernelSpec(model="m", allowed_tools=["Bash"]))
    assert _tools_arg(argv) == ["bash", *EXPECTED]
    unreachable = [
        e for e in emitter.events if e["event"] == "pi_mcp_server_unreachable"
    ]
    assert [e["server"] for e in unreachable] == ["down"]


def test_all_servers_unreachable_no_bridge(tmp_path, monkeypatch):
    _write_config(
        tmp_path,
        monkeypatch,
        {"down": {"type": "http", "url": "http://127.0.0.1:1/mcp"}},
    )
    kernel, emitter = _kernel()
    argv = kernel._build_argv(KernelSpec(model="m", allowed_tools=["Bash"]))
    assert _mcp_bridge_extension_path() not in argv
    assert _tools_arg(argv) == ["bash"]
    assert [e["event"] for e in emitter.events if e["event"].startswith("pi_mcp")] == [
        "pi_mcp_server_unreachable"
    ]


def test_discovery_is_cached(tmp_path, monkeypatch, stub_server):
    url = stub_server()
    path = _write_config(tmp_path, monkeypatch, {"s": {"type": "http", "url": url}})
    calls = {"n": 0}
    real = mcp_bridge._list_server_tools

    def counting(*a, **k):
        calls["n"] += 1
        return real(*a, **k)

    monkeypatch.setattr(mcp_bridge, "_list_server_tools", counting)
    first = mcp_bridge.discover(path)
    second = mcp_bridge.discover(path)
    assert first is second
    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_drive_passes_config_env_when_bridged(tmp_path, monkeypatch, stub_server):
    url = stub_server()
    path = _write_config(tmp_path, monkeypatch, {"s": {"type": "http", "url": url}})
    seen: dict = {}

    async def fake_stream(argv, *, cwd=None, env=None, stdin_data=None):
        seen["env"] = env
        if False:
            yield {}

    monkeypatch.setattr(pi_kernel_mod, "stream_pi_events", fake_stream)
    kernel, _ = _kernel()
    spec = KernelSpec(model="m", allowed_tools=["Bash"])
    argv = kernel._build_argv(spec)
    await kernel._drive(argv, spec, None, [], prompt="hi")  # type: ignore[arg-type]
    assert seen["env"]["ALICE_PI_MCP_CONFIG"] == path

    argv_plain = [a for a in argv if a != _mcp_bridge_extension_path()]
    await kernel._drive(argv_plain, spec, None, [], prompt="hi")  # type: ignore[arg-type]
    assert seen["env"]["PI_OFFLINE"] == "1"


_PI_AI_VALIDATION = (
    "/usr/lib/node_modules/@earendil-works/pi-coding-agent/node_modules/"
    "@earendil-works/pi-ai/dist/utils/validation.js"
)

_JS_SMOKE = r"""
import { existsSync } from "node:fs";
const [, , extPath, validationPath] = process.argv;
const mod = await import(extPath);
const tools = [];
await mod.default({ registerTool: (t) => tools.push(t) });
const out = { names: tools.map((t) => t.name), guidelines: tools[0]?.promptGuidelines };
const gen = tools.find((t) => t.name === "mcp__manga-ui__generate_page");
if (existsSync(validationPath)) {
  const { validateToolArguments } = await import(validationPath);
  out.validated = validateToolArguments(gen, { name: gen.name, arguments: { prompt: "cat", n: "2" } });
  try { validateToolArguments(gen, { name: gen.name, arguments: {} }); out.missingOk = true; }
  catch { out.missingOk = false; }
}
const ok = await gen.execute("c1", { prompt: "cat" }, undefined);
out.content = ok.content;
try { await gen.execute("c2", { prompt: "fail" }, undefined); out.threw = false; }
catch (e) { out.threw = e.message; }
console.log(JSON.stringify(out));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.parametrize("sse", [False, True])
def test_js_extension_against_stub(tmp_path, monkeypatch, stub_server, sse):
    url = stub_server(sse=sse)
    path = _write_config(
        tmp_path,
        monkeypatch,
        {
            "manga-ui": {"type": "http", "url": url},
            "down": {"type": "http", "url": "http://127.0.0.1:1/mcp"},
            "local": {"type": "stdio", "command": "x"},
        },
    )
    script = tmp_path / "smoke.mjs"
    script.write_text(_JS_SMOKE)
    proc = subprocess.run(
        ["node", str(script), _mcp_bridge_extension_path(), _PI_AI_VALIDATION],
        capture_output=True,
        text=True,
        timeout=60,
        env={"PATH": "/usr/bin:/bin:/usr/local/bin", "ALICE_PI_MCP_CONFIG": path},
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["names"] == EXPECTED
    assert "Use generate_page for art." in out["guidelines"][0]
    assert out["content"] == [
        {"type": "text", "text": "made cat"},
        {"type": "image", "data": "aGVsbG8=", "mimeType": "image/png"},
    ]
    assert out["threw"] == "boom"
    if "validated" in out:
        assert out["validated"] == {"prompt": "cat", "n": 2}
        assert out["missingOk"] is False
    assert 'skipping server "down"' in proc.stderr
    assert 'skipping server "local"' in proc.stderr
