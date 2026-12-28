"""A scripted stand-in for the Anthropic API, for tests that drive the real
Claude Code CLI (the one inside claude_agent_sdk). Each entry of ``script`` is
the text of one reply, or a ``(status, error type)``. Side requests that Claude
Code makes on its own (no tools offered) are answered and not recorded."""

from __future__ import annotations

import http.server
import json
import pathlib
import threading
from typing import Any, Optional

import claude_agent_sdk


def bundled_claude() -> Optional[str]:
    path = pathlib.Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
    return str(path) if path.is_file() else None


class FakeAnthropic:
    def __init__(self, script: list[Any]) -> None:
        self.script = list(script)
        self.requests: list[dict] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_a: Any) -> None: ...

            def _send(self, status: int, kind: str, data: bytes) -> None:
                self.send_response(status)
                self.send_header("content-type", kind)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                self._send(404, "application/json", b"{}")

            do_HEAD = do_GET

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["content-length"])) or b"{}")
                if not self.path.startswith("/v1/messages"):
                    self._send(200, "application/json", b"{}")
                    return
                if "count_tokens" in self.path:
                    self._send(200, "application/json", b'{"input_tokens": 100}')
                    return
                step: Any = "ok"
                if body.get("tools"):
                    outer.requests.append(body)
                    step = outer.script.pop(0) if outer.script else "(script over)"
                if isinstance(step, tuple):
                    error = {"type": "error", "error": {"type": step[1], "message": "no"}}
                    self._send(step[0], "application/json", json.dumps(error).encode())
                elif body.get("stream"):
                    self._send(200, "text/event-stream", _sse(step))
                else:
                    self._send(200, "application/json", json.dumps(_message(step)).encode())

        self._http = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._http.server_address[1]}"

    def __enter__(self) -> "FakeAnthropic":
        threading.Thread(target=self._http.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._http.shutdown()
        self._http.server_close()


def _message(text: str) -> dict:
    return {
        "id": f"msg_{abs(hash(text)):x}", "type": "message", "role": "assistant", "model": "claude-fake",
        "content": [{"type": "text", "text": text}], "stop_reason": "end_turn", "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 2},
    }


def _sse(text: str) -> bytes:
    start = {**_message(text), "content": [], "stop_reason": None}
    events = [
        {"type": "message_start", "message": start},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 2}},
        {"type": "message_stop"},
    ]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def install(monkeypatch, tmp_path: pathlib.Path, url: str) -> None:
    """The CLI talks to ``url`` and has a config directory of its own."""
    # Other tests leave a choice of provider behind in the environment.
    for name in (
        "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", url)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
    monkeypatch.setenv("CLAUDE_CODE_MAX_RETRIES", "0")
