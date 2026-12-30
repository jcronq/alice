"""A scripted stand-in for the Anthropic API, for tests that drive the real
Claude Code CLI the Agent SDK ships with. Same script format as
:mod:`tests.pi_fake_openai`: each entry, or what it returns for the request,
answers one request of the main conversation; the CLI's own side requests get a plain "ok".
"""

from __future__ import annotations

import http.server
import json
import pathlib
import threading
from typing import Any, Optional


def real_claude() -> Optional[str]:
    """Path of the CLI bundled with the Agent SDK, or None."""
    import claude_agent_sdk

    path = pathlib.Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
    return str(path) if path.is_file() else None


class FakeAnthropic:
    def __init__(self, script: list[Any], *, main: str = "mcp__alice__send_message") -> None:
        """``main``: the tool by which the main conversation is told from side requests."""
        self.script = list(script)
        self.requests: list[dict] = []
        # Those, and the ones of workers and other sessions without her tools.
        self.all_requests: list[dict] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_a: Any) -> None: ...

            def _answer(self, data: bytes, kind: str) -> None:
                self.send_response(200)
                self.send_header("content-type", kind)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_HEAD(self) -> None:
                self._answer(b"", "application/json")

            def do_GET(self) -> None:
                self._answer(b"{}", "application/json")

            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers.get("content-length") or 0))
                if not self.path.split("?")[0].endswith("/v1/messages"):
                    return self._answer(b'{"input_tokens": 1}', "application/json")
                body = json.loads(raw)
                outer.all_requests.append(body["messages"])
                names = {t.get("name") for t in body.get("tools") or []}
                step: dict = {"text": "ok"}
                if main in names:
                    outer.requests.append(body)
                    step = outer.script.pop(0) if outer.script else {"text": "(script over)"}
                    if callable(step):
                        step = step(body)
                if body.get("stream"):
                    self._answer(outer._sse(step), "text/event-stream")
                else:
                    self._answer(json.dumps(outer._message(step)).encode(), "application/json")

        self._http = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._http.server_address[1]}"

    def _message(self, step: dict) -> dict:
        content: list[dict] = []
        if step.get("text"):
            content.append({"type": "text", "text": step["text"]})
        for i, (name, args) in enumerate(step.get("tools") or []):
            content.append(
                {
                    "type": "tool_use", "id": f"toolu_{len(self.requests)}_{i}",
                    "name": name, "input": args,
                }
            )
        return {
            "id": f"msg_{len(self.requests)}", "type": "message", "role": "assistant",
            "model": "fake", "content": content, "stop_sequence": None,
            "stop_reason": "tool_use" if step.get("tools") else "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }

    def _sse(self, step: dict) -> bytes:
        message = self._message(step)
        blocks, stop = message["content"], message["stop_reason"]
        events: list[dict] = [
            {"type": "message_start", "message": {**message, "content": [], "stop_reason": None}}
        ]
        for i, block in enumerate(blocks):
            if block["type"] == "text":
                empty = {"type": "text", "text": ""}
                delta = {"type": "text_delta", "text": block["text"]}
            else:
                empty = {**block, "input": {}}
                delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
            events += [
                {"type": "content_block_start", "index": i, "content_block": empty},
                {"type": "content_block_delta", "index": i, "delta": delta},
                {"type": "content_block_stop", "index": i},
            ]
        events += [
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop, "stop_sequence": None},
                "usage": {"output_tokens": 5},
            },
            {"type": "message_stop"},
        ]
        return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()

    def tool_results(self, request: int = -1) -> list[str]:
        """What the tools called just before ``request`` answered."""
        out = []
        for block in self.requests[request]["messages"][-1]["content"]:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                c = block.get("content") or ""
                out.append(c if isinstance(c, str) else "".join(p.get("text", "") for p in c))
        return out

    def __enter__(self) -> "FakeAnthropic":
        threading.Thread(target=self._http.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._http.shutdown()
        self._http.server_close()


def install(monkeypatch, tmp_path: pathlib.Path, url: str) -> None:
    """Point the CLI at ``url``, with a private home and no real credentials."""
    config = tmp_path / "claude-config"
    config.mkdir(exist_ok=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.setenv("ANTHROPIC_BASE_URL", url)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
    monkeypatch.setenv("DISABLE_AUTOUPDATER", "1")
    # Newer CLIs hold MCP tools back until the model searches for them.
    monkeypatch.setenv("ENABLE_TOOL_SEARCH", "false")
    # Other tests leave a provider choice behind in the environment.
    for name in (
        "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDECODE",
        "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "AWS_REGION", "AWS_PROFILE",
    ):
        monkeypatch.delenv(name, raising=False)
