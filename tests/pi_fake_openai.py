"""A scripted stand-in for the OpenAI API, for tests that drive the real pi.

Each entry of ``script`` answers one model request, in order: a dict
``{"text": ...}``, ``{"tools": [(name, args), ...]}`` or
``{"status": 429, "error": {...}}``. ``thinking`` goes in front. A callable gets the request body and
returns such a dict. Requests are kept in ``requests``.
"""

from __future__ import annotations

import http.server
import json
import os
import pathlib
import shutil
import threading
from typing import Any, Optional


def real_pi() -> Optional[str]:
    """Path of an installed pi 1.x, or None. ``PI_TEST_BIN`` overrides."""
    path = os.environ.get("PI_TEST_BIN") or shutil.which("pi")
    if not path:
        return None
    pkg = pathlib.Path(path).resolve()
    for parent in pkg.parents:
        meta = parent / "package.json"
        if meta.is_file():
            data = json.loads(meta.read_text())
            if "pi-coding-agent" in data.get("name", ""):
                return path if int(data["version"].split(".")[0]) >= 1 else None
    return None


class FakeOpenAI:
    def __init__(self, script: list[Any], *, usage: Optional[dict] = None) -> None:
        self.script = list(script)
        self.requests: list[dict] = []
        self.usage = usage or {"prompt_tokens": 100, "completion_tokens": 5}
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_a: Any) -> None: ...

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                outer.requests.append(body)
                step = outer.script.pop(0) if outer.script else {"text": "(script over)"}
                if callable(step):
                    step = step(body)
                if step.get("status", 200) != 200:
                    data = json.dumps({"error": step["error"]}).encode()
                    self.send_response(step["status"])
                    self.send_header("content-type", "application/json")
                else:
                    data = outer._sse(step)
                    self.send_response(200)
                    self.send_header("content-type", "text/event-stream")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._http = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._http.server_address[1]}/v1"

    def _sse(self, step: dict) -> bytes:
        def chunk(delta: dict, finish: Optional[str] = None, **extra: Any) -> str:
            return "data: " + json.dumps(
                {
                    "id": "c", "object": "chat.completion.chunk", "created": 1,
                    "model": "fake",
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                    **extra,
                }
            ) + "\n\n"

        out = [chunk({"role": "assistant", "reasoning_content": step["thinking"]})] if step.get("thinking") else []
        out.append(chunk({"role": "assistant", "content": step.get("text") or ""}))
        calls = step.get("tools") or []
        for i, (name, args) in enumerate(calls):
            out.append(
                chunk(
                    {
                        "tool_calls": [
                            {
                                "index": i,
                                "id": f"call_{len(self.requests)}_{i}",
                                "type": "function",
                                "function": {"name": name, "arguments": json.dumps(args)},
                            }
                        ]
                    }
                )
            )
        usage = step.get("usage") or self.usage
        usage = {**usage, "total_tokens": usage["prompt_tokens"] + usage["completion_tokens"]}
        out.append(chunk({}, "tool_calls" if calls else "stop", usage=usage))
        return ("".join(out) + "data: [DONE]\n\n").encode()

    def tool_names(self, request: int = 0) -> set[str]:
        return {t["function"]["name"] for t in self.requests[request].get("tools") or []}

    def tool_results(self, request: int = -1) -> list[str]:
        out = []
        for m in self.requests[request]["messages"]:
            if m["role"] == "tool":
                c = m["content"]
                out.append(c if isinstance(c, str) else "".join(p.get("text", "") for p in c))
        return out

    def __enter__(self) -> "FakeOpenAI":
        threading.Thread(target=self._http.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._http.shutdown()
        self._http.server_close()


def install(monkeypatch, tmp_path: pathlib.Path, url: str, *, context: int = 100_000) -> None:
    """Point the real pi at ``url`` with a private config directory."""
    agent = tmp_path / "pi-agent"
    agent.mkdir(exist_ok=True)
    (agent / "models.json").write_text(
        json.dumps(
            {
                "providers": {
                    "fake": {
                        "baseUrl": url, "api": "openai-completions", "apiKey": "x",
                        "models": [
                            {
                                "id": "m", "name": "m", "reasoning": False,
                                "input": ["text", "image"], "contextWindow": context,
                                "maxTokens": 1000,
                                "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
                            }
                        ],
                    }
                }
            }
        )
    )
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent))
    monkeypatch.setenv("ALICE_PI_BIN", real_pi() or "pi")
    monkeypatch.setenv("ALICE_PI_SESSION_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("ALICE_PI_MCP_CONFIG", str(tmp_path / "none.json"))
    monkeypatch.setattr("kernels.pi.kernel.ensure_pi_models_json", lambda emit: None)
