"""The small model that reads a message before others do.

Unless it is one on the owner's own computer, it goes through the Agent SDK with the login the daemon already has, like every
other Claude call here, in a process of its own per message: no tools, no
settings, no memory, and nothing kept. It sees the message, who will read it and
that chat's last lines, never a list of what is secret.
"""

from __future__ import annotations

import asyncio
import json
import logging
import pathlib
import re
import tempfile
from dataclasses import dataclass, field
from typing import Any

from kernels.pi.plan_errors import OWN_MODEL
from prompts import load as load_prompt

log = logging.getLogger(__name__)

#: Compared with claude-haiku-5-5 in docs/components/outbound_privacy.md.
MODEL = "claude-sonnet-5-6"
TIMEOUT_S = 5.0
CHAT_LINES = 30
_LINE_CHARS = 1200
#: Longer than Alice ever writes; more can't be judged and is held back.
MAX_CHARS = 12_000

CATEGORIES = frozenset({
    "health", "relationship", "sexuality", "money", "whereabouts", "plans", "contacts", "credentials",
    "home security", "private project", "private conversation", "hint", "other",
})
WHOSE = frozenset({"owner", "other", "unclear"})


class NoVerdict(Exception):
    """The checker didn't answer, or not in a way that can be trusted."""


@dataclass(frozen=True)
class Line:
    sender: str
    text: str
    from_alice: bool = False
    is_owner: bool = False


@dataclass(frozen=True)
class Question:
    message: str
    readers: str
    chat: tuple[Line, ...] = ()
    files: tuple[str, ...] = ()
    agent: str = "Alice"
    owner: str = "the owner"
    #: Set when the reader is one of the people she works for: their name.
    to_owner: str = ""
    #: Must somebody in the chat have asked for the files?
    ask_file: bool = False
    #: A plain rule has stopped it already: only whose matter is it?
    whose_only: bool = False


@dataclass(frozen=True)
class Verdict:
    stop: bool
    category: str = ""
    whose: str = "unclear"
    secrets: tuple[str, ...] = field(default=(), repr=False)
    file_asked: bool = False


def system_prompt(q: Question) -> str:
    if q.whose_only:
        return load_prompt("speaking.outbound_privacy_whose", agent=q.agent, owner=q.owner)
    return load_prompt("speaking.outbound_privacy", agent=q.agent, owner=q.owner, to_owner=bool(q.to_owner),
                       reader=q.to_owner, ask_file=q.ask_file)


def data(q: Question) -> str:
    """The question as JSON, so nothing in it can pass for anything but text."""
    chat = []
    for line in q.chat[-CHAT_LINES:]:
        text = line.text if len(line.text) <= _LINE_CHARS else line.text[:_LINE_CHARS] + "…"
        chat.append({"from": q.agent if line.from_alice else line.sender, "text": text,
                     **({"is_owner": True} if line.is_owner else {})})
    return json.dumps({"readers": q.readers, "chat": chat, "message": q.message,
                       **({"files": list(q.files)} if q.files else {})}, ensure_ascii=False)


def parse(raw: str, *, whose_only: bool = False) -> Verdict:
    """Strict: whatever isn't plainly a verdict is none."""
    m = re.fullmatch(r"\s*(?:```(?:json)?\s*)?(\{.*\})\s*(?:```)?\s*", raw or "", re.DOTALL)
    try:
        got = json.loads(m.group(1)) if m else None
    except ValueError:
        got = None
    if whose_only and isinstance(got, dict) and got.get("whose") in WHOSE:
        got = {**got, "verdict": "stop"}
    elif whose_only or not isinstance(got, dict) or got.get("verdict") not in ("go", "stop"):
        raise NoVerdict("no readable verdict")
    asked = got.get("file_asked") is True
    if got["verdict"] == "go":
        return Verdict(False, file_asked=asked)
    category, whose, secrets = got.get("category"), got.get("whose"), got.get("secrets")
    return Verdict(
        True,
        category if category in CATEGORIES else "other",
        whose if whose in WHOSE else "unclear",
        tuple(s for s in secrets if isinstance(s, str)) if isinstance(secrets, list) else (),
        asked,
    )


def _login() -> dict[str, str]:
    """The login for the subprocess, whatever model Alice herself runs on."""
    from core.config.auth import find_auth_env

    auth = find_auth_env()
    if auth.mode == "subscription":
        return {"CLAUDE_CODE_OAUTH_TOKEN": auth.oauth_token}
    if auth.mode == "api":
        pairs = {"ANTHROPIC_BASE_URL": auth.base_url, "ANTHROPIC_API_KEY": auth.api_key,
                 "ANTHROPIC_AUTH_TOKEN": auth.auth_token}
        return {k: v for k, v in pairs.items() if v}
    return {}


def has_model(model: str) -> bool:
    """Is there a login for it? With a ChatGPT account alone there is none, and every check ends without a verdict."""
    return model.startswith(OWN_MODEL) or bool(_login()) or (pathlib.Path.home() / ".claude/.credentials.json").exists()


def options(model: str, system: str, cwd: str) -> Any:
    from claude_agent_sdk import ClaudeAgentOptions

    return ClaudeAgentOptions(
        model=model,
        system_prompt=system,
        tools=[],
        setting_sources=[],
        max_turns=1,
        effort="low",
        cwd=cwd,
        extra_args={"no-session-persistence": None, "strict-mcp-config": None},
        env={
            **_login(),
            # Else Claude Code has a title made for the "session" out of the text
            # it is judging, and writes that to ~/.claude/projects.
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "CLAUDE_CODE_DISABLE_TERMINAL_TITLE": "1",
        },
    )


_closing: set[asyncio.Task] = set()


async def _ask_own(model: str, q: Question) -> str:
    """A model on the owner's own computer, named as in model.yml (``litellm/…``)."""
    from core.llm_client import LLMClient, LLMUnreachable

    try:
        # The caller's time limit counts, not the client's.
        client = LLMClient(model=model.removeprefix(OWN_MODEL), temperature=0.0, timeout_seconds=600)
        return await client.complete_text(data(q), system_prompt=system_prompt(q))
    except LLMUnreachable:
        raise NoVerdict("the model on your own computer didn't answer") from None


async def _ask(model: str, q: Question) -> str:
    if model.startswith(OWN_MODEL):
        return await _ask_own(model, q)
    from claude_agent_sdk import AssistantMessage, ClaudeSDKClient, ResultMessage, TextBlock

    cwd = pathlib.Path(tempfile.gettempdir()) / "alice-outbound-privacy"
    cwd.mkdir(mode=0o700, exist_ok=True)
    client = ClaudeSDKClient(options(model, system_prompt(q), str(cwd)))
    out: list[str] = []
    try:
        await client.connect()
        await client.query(data(q))
        async for msg in client.receive_response():
            if isinstance(msg, AssistantMessage):
                if msg.error:
                    raise NoVerdict(f"model error: {msg.error}")
                out += [b.text for b in msg.content if isinstance(b, TextBlock)]
            elif isinstance(msg, ResultMessage) and msg.is_error:
                raise NoVerdict("the model gave up")
        return "".join(out)
    finally:
        # Ending the process takes a moment that nobody should wait for.
        task = asyncio.get_running_loop().create_task(_close(client))
        _closing.add(task)
        task.add_done_callback(_closing.discard)


async def _close(client: Any) -> None:
    try:
        await client.disconnect()
    except Exception as exc:  # noqa: BLE001
        log.debug("privacy check: closing failed: %s", type(exc).__name__)


async def judge(q: Question, *, model: str = MODEL, timeout_s: float = TIMEOUT_S) -> Verdict:
    """The model's verdict, or :class:`NoVerdict`. Its text says why, never what
    was in the message."""
    if len(q.message) > MAX_CHARS:
        raise NoVerdict("the message is too long to be checked")
    try:
        async with asyncio.timeout(timeout_s):
            return parse(await _ask(model, q), whose_only=q.whose_only)
    except NoVerdict:
        raise
    except TimeoutError:
        raise NoVerdict(f"no answer within {timeout_s:g} seconds") from None
    except Exception as exc:  # noqa: BLE001 — anything else is no verdict either
        raise NoVerdict(type(exc).__name__) from None
