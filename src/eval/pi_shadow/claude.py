"""The third arm: Claude Code as Speaking runs it, with pi's model.

Against pi's answer to the same message the harness is what differs, against the
real one the model. Same kernel, program, options, system prompt and tools as
Speaking; :mod:`.gateway` is its model, :class:`.policy.ClaudePolicy` answers its
calls.

What keeps it from doing anything, each by itself enough:

* Claude Code asks our hook about every call and gets a no, except for looking
  at files and for Alice's tools, behind which there is only the policy. Without
  an answer it refuses too: the run has no permission to act (Speaking's does).
* The kernel (:mod:`.confine`): no shell, no writing outside this run's
  directory, no address but the gateway's, no reading of the real login.
* It never gets a login: a configuration directory of its own, and as key a
  random word that only the gateway knows.
"""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
import uuid
from typing import Any, Optional, Sequence

import claude_agent_sdk
from claude_agent_sdk import ClaudeAgentOptions, HookMatcher, create_sdk_mcp_server, tool

from alice_speaking.turn_runner import AUTOMATIC_REJECTION_NOTE, BUILTIN_TOOLS, thinking_for_voice_mode
from core.events import CapturingEmitter
from core.kernel import KernelSpec
from kernels.anthropic.kernel import AnthropicKernel
from kernels.session_import.claude_code_writer import ClaudeCodeWriter
from kernels.session_import.source import Draft, Source, file_fingerprint

from .gateway import Gateway
from .harness import pi_limits, write_json
from .history import History
from .home import CONTEXT_WINDOW, Home, Setup, SetupError, readable_places
from .policy import ClaudePolicy

MAX_SECONDS = 5400
VARIANT = "claude-code"
#: What Speaking's Claude Code loads by itself from its configuration, next to
#: the notes it keeps for her working directory. Nothing else is taken over: no
#: login, permissions or hooks.
_CONFIG = ("CLAUDE.md", "skills", "commands", "agents", "rules")
_PLUGINS = ("installed_plugins.json", "known_marketplaces.json")


def kept(home: Home) -> pathlib.Path:
    """What stays the same from turn to turn: a copy of the configuration, and
    the notes Claude Code begins a session with. A change in them is a change at
    the beginning of the prompt, and the model would read everything again."""
    return home.base / "claude"


def config_dir(home: Home) -> pathlib.Path:
    # Always the same place: Claude Code names it in the system prompt.
    return home.run / "claude"


def find_cli(version: str = "") -> tuple[str, str]:
    """The Claude Code that comes with the Agent SDK, and its release: the one
    Speaking had if it is here, else the newest. She may run from another Python
    environment than the shadow."""
    own = pathlib.Path(claude_agent_sdk.__file__).parent
    others = pathlib.Path("/opt/alice-venv/lib").glob("python3*/site-packages/claude_agent_sdk")
    found = [p / "_bundled" / "claude" for p in (own, *others) if (p / "_bundled" / "claude").is_file()]
    if not found:
        raise SetupError("the Agent SDK's Claude Code is not here")
    versions = {cli_version(p): str(p.resolve()) for p in found}
    if version not in versions:
        version = max(versions, key=lambda v: [int(n) for n in re.findall(r"\d+", v)])
    return versions[version], version


def cli_version(path: pathlib.Path) -> str:
    done = subprocess.run([str(path), "--version"], capture_output=True, text=True, timeout=60)
    return done.stdout.split(" ")[0].strip()


def real_config() -> pathlib.Path:
    return pathlib.Path.home() / ".claude"


def freeze(home: Home, setup: Setup) -> None:
    """Take over anew what :func:`kept` keeps. Only reads the real one."""
    claude = real_config()
    shutil.rmtree(kept(home), ignore_errors=True)
    config = kept(home) / "config"
    (config / "tmp").mkdir(parents=True)
    kept(home).chmod(0o700)
    for name in _CONFIG:
        if (claude / name).is_dir():
            shutil.copytree(claude / name, config / name, symlinks=False, ignore_dangling_symlinks=True)
        elif (claude / name).is_file():
            shutil.copy(claude / name, config / name)
    project = re.sub(r"[^a-zA-Z0-9]", "-", os.path.realpath(setup.cwd))
    if (notes := claude / "projects" / project / "memory").is_dir():
        shutil.copytree(notes, config / "projects" / project / "memory")
    settings: dict[str, Any] = {}
    try:
        settings["enabledPlugins"] = json.loads((claude / "settings.json").read_text())["enabledPlugins"]
        (config / "plugins").mkdir()
        for name in _PLUGINS:
            shutil.copy(claude / "plugins" / name, config / "plugins" / name)
    except (OSError, ValueError, KeyError):
        settings = {}
    write_json(config / "settings.json", settings)
    write_json(config / ".claude.json", {
        "hasCompletedOnboarding": True, "projects": {os.path.realpath(setup.cwd): {"hasTrustDialogAccepted": True}}})


def _places(home: Home, setup: Setup) -> list[str]:
    """As pi, but for the file with the proxy's key, which only the gateway needs."""
    never = {str(p) for p in (home.agent, home.pi, home.base, real_config())}
    return [p for p in readable_places(home, setup) if p not in never]


def write_limits(home: Home, setup: Setup, cli: str) -> pathlib.Path:
    """For :mod:`.launch_pi`. The gateway's port is added there."""
    node = (home.bin / "rg").read_text().splitlines()[0].removeprefix("#!") if (home.bin / "rg").exists() else cli
    limits = pi_limits(
        command=[cli],
        write=[str(config_dir(home))],
        read=[*_places(home, setup), str(real_config() / "plugins")],
        ports=[],
        search=[str(home.bin / "rg"), node],
    )
    write_json(home.run / "claude-limits.json", limits)
    launcher = home.run / "claude-code"
    script = pathlib.Path(__file__).with_name("launch_pi.py")
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" -IB "{script}" "$@"\n')
    launcher.chmod(0o700)
    return launcher


def environment(home: Home, gateway: Gateway, model: str, max_tokens: int) -> dict[str, str]:
    config = config_dir(home)
    wait = str(MAX_SECONDS * 1000)
    return {
        "SHADOW_PI_LIMITS": str(home.run / "claude-limits.json"),
        "ALICE_TOOL_BRIDGE_URL": gateway.url,  # the one port the launcher lets it use
        "ANTHROPIC_BASE_URL": gateway.url,
        "ANTHROPIC_API_KEY": gateway.token,
        "ANTHROPIC_SMALL_FAST_MODEL": model,
        "CLAUDE_CONFIG_DIR": str(config),
        "CLAUDE_CODE_TMPDIR": str(config / "tmp"),
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_AUTOUPDATER": "1",
        # As pi: all tools from the start. Searching for them needs Anthropic's API.
        "ENABLE_TOOL_SEARCH": "false",
        # A line in the system prompt that is another one each time: no cache.
        "CLAUDE_CODE_ATTRIBUTION_HEADER": "0",
        "CLAUDE_CODE_MAX_CONTEXT_TOKENS": str(CONTEXT_WINDOW),
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(max_tokens),
        "CLAUDE_CODE_MAX_RETRIES": "3",  # as pi
        "CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK": "1",
        "API_TIMEOUT_MS": wait,
        "CLAUDE_STREAM_IDLE_TIMEOUT_MS": wait,
        "USE_BUILTIN_RIPGREP": "0",  # but extensions/search.cjs, as pi
    }


def _alice_server(definitions: list[dict[str, Any]], policy: ClaudePolicy) -> Any:
    """Speaking's tools by description; the policy answers."""

    def stand_in(name: str) -> Any:
        async def answer(args: dict[str, Any]) -> dict[str, Any]:
            result = await policy.answer(f"mcp__alice__{name}", args)
            return {"content": result["content"], "is_error": bool(result.get("isError"))}

        return answer

    return create_sdk_mcp_server(
        name="alice",
        version="1",
        tools=[tool(d["name"], d["description"], d["input_schema"])(stand_in(d["name"])) for d in definitions],
    )


class _Kernel(AnthropicKernel):
    """Speaking's kernel with another program behind it, and no permission."""

    launcher = ""

    def _build_options(self, spec: KernelSpec, **kw: Any) -> ClaudeAgentOptions:
        options = super()._build_options(spec, **kw)
        # Names that are allowed would run without the hook's answer.
        return dataclasses.replace(options, cli_path=self.launcher, allowed_tools=[])


class FollowUps:
    """What the owner wrote while Speaking's turn ran: behind the results of as
    many replies as it was with her, by the hook the daemon uses for it."""

    def __init__(self, said: Sequence[tuple[int, str]], gateway: Gateway) -> None:
        self._waiting = list(enumerate(said))
        self._gateway = gateway
        self.how = [""] * len(said)

    def due(self) -> str:
        out = []
        while self._waiting and self._waiting[0][1][0] <= len(self._gateway.texts):
            n, (_, text) = self._waiting.pop(0)
            self.how[n] = "joined"
            out.append(text)
        return "\n\n".join(out)

    def late(self) -> list[str]:
        left, self._waiting = self._waiting, []
        for n, _ in left:
            self.how[n] = "after"
        return [text for _, (_, text) in left]


def write_session(history: History, cwd: str, notes: Sequence[dict[str, Any]]) -> Optional[Source]:
    """The steps pi gets, as a Claude Code session in ``CLAUDE_CONFIG_DIR``, with
    Claude Code's own ``notes`` behind the first message, where it puts them."""
    if not history.steps and not history.summary:
        return None
    source = ClaudeCodeWriter().write(Draft("claude-code", cwd, history.summary, history.steps))
    rows = [json.loads(line) for line in source.path.read_text().splitlines()]
    at = next(i for i, r in enumerate(rows) if r["type"] == "user")
    parent = rows[at]["uuid"]
    put = []
    for note in notes:
        same = {k: rows[at][k] for k in ("timestamp", "sessionId", "cwd")}
        put.append({**note, **same, "uuid": str(uuid.uuid4()), "parentUuid": parent})
        parent = put[-1]["uuid"]
    if at + 1 < len(rows):
        rows[at + 1]["parentUuid"] = parent
    source.path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in [*rows[: at + 1], *put, *rows[at + 1 :]]))
    return dataclasses.replace(source, fingerprint=file_fingerprint(source.path))


def _notes_of(session: pathlib.Path) -> list[dict[str, Any]]:
    """Those between the first prompt and its answer."""
    out = []
    for line in session.read_text().splitlines():
        row = json.loads(line)
        if row.get("type") == "assistant":
            break
        if row.get("type") == "attachment":
            out.append(row)
    return out


def _provider(home: Home) -> dict[str, Any]:
    return json.loads((home.agent / "models.json").read_text())["providers"]["llm-proxy"]


async def ask(
    prompt: str,
    setup: Setup,
    home: Home,
    policy: ClaudePolicy,
    *,
    past: History,
    version: str = "",
    voice_mode: Optional[str] = None,
    follow_ups: Sequence[tuple[int, str]] = (),
) -> dict[str, Any]:
    """Claude Code's turn: what :func:`.turn.run` records of one."""
    cli, version = find_cli(version)
    launcher = write_limits(home, setup, cli)
    if not kept(home).is_dir():
        freeze(home, setup)
    shutil.copytree(kept(home) / "config", config_dir(home), dirs_exist_ok=True)
    os.environ["CLAUDE_CONFIG_DIR"] = str(config_dir(home))  # the writer and the kernel look there
    provider = _provider(home)
    model = provider["models"][0]
    alice = {f"mcp__alice__{d['name']}" for d in setup.tools}
    opening = True  # nothing goes to the model yet
    cwd = str(setup.cwd)

    async with Gateway(
        url=provider["baseUrl"], key=provider["apiKey"],
        headers={**(provider.get("headers") or {}), "x-alice-client": "claude-code-shadow"},
        model=model["id"], max_tokens=model["maxTokens"],
        is_turn=lambda names: not opening and bool(names & alice), results=policy.results,
        guard=policy.guard,
    ) as gateway:
        joined = FollowUps(follow_ups, gateway)

        async def before(data: dict[str, Any], call_id: Optional[str], _context: Any) -> dict[str, Any]:
            policy.offered = frozenset(gateway.offered)
            allowed = await policy.decide(data["tool_name"], data.get("tool_input"), str(call_id))
            out: dict[str, Any] = {
                "hookEventName": "PreToolUse", "permissionDecision": "allow" if allowed else "deny"}
            if not allowed:
                out["permissionDecisionReason"] = "Not carried out."
                if said := joined.due():
                    out["additionalContext"] = said
            return {"hookSpecificOutput": out}

        async def after(_data: dict[str, Any], _call_id: Optional[str], _context: Any) -> dict[str, Any]:
            said = joined.due()
            return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": said}} if said else {}

        hooks = [HookMatcher(matcher=None, hooks=[before])], [HookMatcher(matcher=None, hooks=[after])]
        spec = KernelSpec(
            model=model["id"],
            allowed_tools=[*BUILTIN_TOOLS, *sorted(alice)],
            mcp_servers={"alice": _alice_server(setup.tools, policy)},
            cwd=setup.cwd,
            add_dirs=[setup.mind],
            max_seconds=MAX_SECONDS,
            end_on_result=True,
            thinking=thinking_for_voice_mode(voice_mode),
            append_system_prompt=f"{setup.system_prompt}\n\n{AUTOMATIC_REJECTION_NOTE}",
            hooks={"PreToolUse": hooks[0], "PostToolUse": hooks[1]},
            permission_mode="default",
            env=environment(home, gateway, model["id"], model["maxTokens"]),
        )
        events = CapturingEmitter()
        began = time.time()
        text, error = "", ""

        async def go(said: str, resume: Optional[str]) -> Optional[str]:
            nonlocal text, error
            kernel = _Kernel(events)
            kernel.launcher = str(launcher)
            gateway.on_loop = kernel.interrupt
            try:
                result = await kernel.run(said, dataclasses.replace(spec, resume=resume))
            except Exception as exc:  # noqa: BLE001 — a failed run is data
                if policy.guard.over:
                    return None
                error = f"{type(exc).__name__}: {exc}"[:500]
                return None
            text, error = result.text or text, "" if policy.guard.over else result.error or ""
            return result.session_id

        notes_file = kept(home) / "notes.json"
        if not notes_file.is_file():
            began_with = await go("hello", None)
            if not began_with:
                raise SetupError(f"Claude Code did not start: {error}")
            [first] = (config_dir(home) / "projects").glob(f"*/{began_with}.jsonl")
            write_json(notes_file, _notes_of(first))
            first.unlink()
        opening, text = False, ""
        session = write_session(past, cwd, json.loads(notes_file.read_text()))
        events.clear()
        aside, began = gateway.aside, time.time()
        own = await go(prompt, session.session_id if session else None)
        if own and not policy.guard.over and (late := joined.late()):
            await go("\n\n".join(late), own)
            if error:
                joined.how = ["" if h == "after" else h for h in joined.how]

        return {
            "text": text,
            "texts": gateway.texts,
            "calls": gateway.tool_calls,
            "answers": policy.rows(),
            "how": policy.counts(),
            "loop": policy.guard.row(),
            "offered": sorted(gateway.offered),
            "requests": [dataclasses.asdict(r) for r in gateway.requests],
            "aside": gateway.aside - aside,
            "retries": sum(bool(r.error) for r in gateway.requests),
            "compactions": sum(
                e["event"] == "system" and e.get("subtype") == "compact_boundary" for e in events.events),
            "events": sorted({e["event"] for e in events.events}),
            "seconds": round(time.time() - began, 1),
            "cli": version,
            "error": error,
            "follow_ups": joined.how,
        }
