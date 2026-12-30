"""Config → Background: thinking and memory, a switch each (the section "BACKGROUND" in frontend/app.js).

* ``GET  /api/parts``         both, with what they do, what they cost and how they are
* ``POST /api/parts/{part}``  ``{"on": true | false}`` → that part as it is now

The settings, and how a part is, come from ``src/core/config/parts.py`` of Alice's code, loaded by its
path like ``model_aliases.py``. Nothing is restarted: both parts look at their switch once a minute.

Owner only (not in ``principals.HOUSEHOLD_ROUTES``, and checked here again), and only from this page.
"""
from __future__ import annotations

import importlib.util
import logging
from pathlib import Path
from types import ModuleType
from typing import Any

import yaml
from fastapi import Depends, FastAPI, HTTPException, Request
from starlette.concurrency import run_in_threadpool

log = logging.getLogger("alice-console.parts")

NAMES = {"thinking": "Thinking", "memory": "Memory"}
WHAT = {
    "thinking": "She thinks by herself: goes over what she knows, follows up ideas, and tells you what she found.",
    "memory": "Files what she notes down, so that she finds it again later, and keeps the notes tidy.",
}


def load(repo: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location("alice_console_parts", repo / "src/core/config/parts.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _block(path: Path) -> dict[str, Any]:
    """The settings of thinking in model.yml, as far as they can be read."""
    try:
        block = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("thinking")
    except (OSError, ValueError, AttributeError, yaml.YAMLError):
        block = None
    return block if isinstance(block, dict) else {}


def thinking_costs(block: dict[str, Any]) -> str:
    """Measured in April 2026 on the author's install: 220 to 250 runs a day, one each five minutes or so."""
    backend, model = str(block.get("backend") or "subscription"), str(block.get("model") or "")
    often = "about 230 times a day, also at night"
    if backend in ("api", "bedrock"):
        return f"You pay for it also when you aren't talking to her: {often}."
    if backend == "pi" and "/" in model and not model.startswith("openai-codex/"):
        return f"Keeps the model {model} busy also when you aren't talking to her: {often}."
    return f"Uses your subscription also when you aren't talking to her: {often}. That can use it up."


def memory_costs(combine: bool, often: int) -> str:
    if combine and often > 0:
        return ("Filing uses no AI model, so nothing from your subscription. Yours also combines notes, for which it "
                f"asks the model set up for that, usually one on your own computer, up to {often} times a day.")
    return "Nothing from your subscription: it uses no AI model. It takes a moment of computing every half hour."


def register(app: FastAPI, m: ModuleType) -> None:
    def tool() -> ModuleType:
        return load(m.REPO_ROOT)

    def shown(part: str, parts: ModuleType) -> dict[str, Any]:
        now = parts.state(m.ALICE_MIND, m.WORKER_STATE_DIR, part)
        if part == "thinking":
            costs, off = thinking_costs(_block(m.MODEL_YML)), "She answers, works and remembers as before. She only doesn't come up with things by herself."
        else:
            try:
                combine = parts.json_get((m.CONFIG_DIR / "alice.config.json").read_text(encoding="utf-8"), "memory_worker", "stage_d")
            except (OSError, ValueError):
                combine = None
            combine = combine if isinstance(combine, dict) else {}
            often = combine.get("max_per_day", 48)
            costs = memory_costs(combine.get("enabled", True) is not False, often if isinstance(often, int) else 48)
            off = "New notes aren't filed until you switch it on again. They wait, and nothing is lost, but until then she doesn't find them when she looks something up."
            if parts.is_on(m.ALICE_MIND, "thinking"):
                off = "Thinking files the new notes then, which uses more of your subscription."
            now["waiting"] = sum(1 for p in (m.ALICE_MIND / "inner/notes").glob("[!.]*.md"))
        return {"id": part, "name": NAMES[part], "what": WHAT[part], "costs": costs, "off": off, **now}

    def owner(s: dict[str, Any] = Depends(m.require_session)) -> dict[str, Any]:
        if not m._session_principal(s).is_owner:
            raise HTTPException(403, "not available for this account")
        return s

    @app.get("/api/parts")
    async def parts_get(_s: dict[str, Any] = Depends(owner)) -> dict[str, Any]:
        def both() -> list[dict[str, Any]]:
            parts = tool()
            return [shown(part, parts) for part in NAMES]
        return {"parts": await run_in_threadpool(both)}

    @app.post("/api/parts/{part}")
    async def parts_switch(part: str, request: Request, _s: dict[str, Any] = Depends(owner)) -> dict[str, Any]:
        if part not in NAMES:
            raise HTTPException(404, "there is no such part")
        # The middleware has compared Origin with Host. Here it has to be there.
        if not request.headers.get("origin") or request.headers.get("sec-fetch-site", "same-origin") != "same-origin":
            raise HTTPException(403, "cross-origin request refused")
        try:
            on = (await request.json())["on"]
        except (ValueError, KeyError, TypeError):
            on = None
        if not isinstance(on, bool):
            raise HTTPException(400, '"on" has to be true or false')

        def do() -> dict[str, Any]:
            parts, block = tool(), _block(m.MODEL_YML)
            if part == "thinking" and on and m._is_pi_backed(block.get("harness"), block.get("backend")):
                if problem := m._pi_model_problem(block.get("model")):
                    raise HTTPException(409, f"Thinking can't start with its model. {problem}")
            try:
                parts.switch(m.ALICE_MIND, part, on)
            except parts.SettingsError as exc:
                raise HTTPException(409, f"Not changed: {exc}.") from exc
            except OSError as exc:
                raise HTTPException(409, f"Not changed: the settings file can't be written ({type(exc).__name__}).") from exc
            log.info("%s switched %s", part, "on" if on else "off")
            return shown(part, parts)
        return await run_in_threadpool(do)
