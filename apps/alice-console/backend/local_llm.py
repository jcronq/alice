"""Small local-model calls for the voice modes (table-mode rules classifier,
transcript cleanup). Goes through alice-llm-proxy (``LLM_PROXY_URL``, aimax1
:4100, OpenAI-compatible) — the same router the console's Inference tab
reads — never a cloud model.

The model is the proxy's fast one: the first id from ``/v1/models`` with
"swift" in it (else the first id). No knob: the proxy already decides what
is loaded. Any failure (proxy unset / down / busy / bad JSON) raises
``LocalLLMUnavailable``; callers fall back (heuristic classifier, raw text
in the transcript) and never lose input.
"""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

import httpx

log = logging.getLogger("alice-console.local-llm")

_CFG: dict[str, str] = {"url": "", "key": ""}
_MODEL: dict[str, Any] = {"id": "", "ts": 0.0}
MODEL_TTL_S = 600.0


class LocalLLMUnavailable(RuntimeError):
    pass


def configure(url: str, key: str) -> None:
    _CFG["url"] = (url or "").rstrip("/")
    _CFG["key"] = key or ""
    _MODEL.update(id="", ts=0.0)


def pick_model(ids: list[str]) -> str:
    for i in ids:
        if "swift" in i.lower():
            return i
    return ids[0] if ids else ""


def _headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {_CFG['key']}"} if _CFG["key"] else {}


async def _model(c: httpx.AsyncClient) -> str:
    if _MODEL["id"] and time.monotonic() - _MODEL["ts"] < MODEL_TTL_S:
        return _MODEL["id"]
    r = await c.get(f"{_CFG['url']}/v1/models", headers=_headers(), timeout=5.0)
    r.raise_for_status()
    ids = [str(m.get("id")) for m in (r.json().get("data") or []) if m.get("id")]
    mid = pick_model(ids)
    if not mid:
        raise LocalLLMUnavailable("no model on the proxy")
    _MODEL.update(id=mid, ts=time.monotonic())
    return mid


async def chat(system: str, user: str, *, max_tokens: int, timeout: float) -> str:
    """One non-streamed completion; returns the assistant text."""
    if not _CFG["url"]:
        raise LocalLLMUnavailable("no LLM proxy configured")
    try:
        async with httpx.AsyncClient() as c:
            model = await _model(c)
            r = await c.post(
                f"{_CFG['url']}/v1/chat/completions",
                headers=_headers(),
                json={
                    "model": model,
                    "messages": [{"role": "system", "content": system},
                                 {"role": "user", "content": user}],
                    "max_tokens": max_tokens,
                    "temperature": 0.2,
                    "stream": False,
                    # Qwen-family templates: answer directly, no <think> block.
                    "chat_template_kwargs": {"enable_thinking": False},
                },
                timeout=httpx.Timeout(timeout, connect=5.0),
            )
            r.raise_for_status()
            msg = (r.json().get("choices") or [{}])[0].get("message") or {}
    except LocalLLMUnavailable:
        raise
    except (httpx.HTTPError, ValueError, KeyError, IndexError, AttributeError) as e:
        _MODEL.update(id="", ts=0.0)
        raise LocalLLMUnavailable(f"{type(e).__name__}: {e}") from e
    text = str(msg.get("content") or "")
    return re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()


def parse_json_object(text: str) -> dict[str, Any]:
    """The first {...} object in a model reply (tolerates ```json fences and
    chatter around it). Raises LocalLLMUnavailable when there is none."""
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.I | re.M)
    start = t.find("{")
    while start != -1:
        depth = 0
        in_str = esc = False
        for i in range(start, len(t)):
            ch = t[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(t[start:i + 1])
                    except ValueError:
                        break
                    if isinstance(obj, dict):
                        return obj
                    break
        start = t.find("{", start + 1)
    raise LocalLLMUnavailable("model reply had no JSON object")
