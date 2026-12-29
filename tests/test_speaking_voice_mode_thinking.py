"""Open-mic voice turns run Speaking with less extended thinking.

alice-console's hands-free modes (conversation / table / fireside) mark
each send with a structured ``voice_mode``; Speaking maps it to the turn's
kernel thinking level. Typed chat, push-to-talk, Signal and everything
else keep ``"medium"``. Fakes only — no live model.
"""

from __future__ import annotations

import asyncio
import importlib
import pathlib
import sys
import types
from types import SimpleNamespace

import pytest

from alice_speaking import turn_runner as tr_mod
from alice_speaking.domain.turn_log import TurnLog
from alice_speaking.pipeline import compaction as compaction_module
from core.config.model import BackendSpec
from core.events import CapturingEmitter
from core.kernel import KernelSpec
from kernels.anthropic.kernel import AnthropicKernel, _thinking_to_sdk_dict


# ─── the mapping ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "mode,level",
    [
        ("conversation", "off"),
        ("table", "off"),
        ("fireside", "low"),
        ("call", "off"),
        ("room", "off"),
        (None, "medium"),
        ("", "medium"),
        ("ptt", "medium"),
        ("Conversation ", "medium"),  # exact names only
        ("bogus", "medium"),
    ],
)
def test_thinking_for_voice_mode(mode, level):
    assert tr_mod.thinking_for_voice_mode(mode) == level


# ─── the turn runner hands that level to the kernel ─────────────────


class _FakeKernel:
    def __init__(self, seen):
        self._seen = seen

    async def run(self, prompt, spec, handlers=()):
        self._seen.append(spec)
        return SimpleNamespace(
            text="ok",
            session_id="s1",
            error=None,
            usage=None,
            is_error=False,
            interrupted=False,
            stalled=False,
        )


def _runner(tmp_path: pathlib.Path) -> tr_mod.TurnRunner:
    cfg = types.SimpleNamespace(speaking={}, work_dir=tmp_path, mind_dir=tmp_path)
    return tr_mod.TurnRunner(
        cfg=cfg,
        events=CapturingEmitter(),
        turns=TurnLog(tmp_path / "turns.jsonl"),
        mcp_servers={},
        custom_tool_names=[],
        session_path=tmp_path / "session.json",
        summary_path=tmp_path / "context-summary.md",
        compaction=compaction_module.CompactionTrigger(),
        turn_did_send_getter=lambda: True,
        current_reply_channel_getter=lambda: None,
        backend=BackendSpec(
            backend="subscription", model="fake", harness="claude-code"
        ),
        skills_cwd=tmp_path,
    )


@pytest.mark.parametrize(
    "kw,level",
    [
        ({"voice_mode": "conversation"}, "off"),
        ({"voice_mode": "table"}, "off"),
        ({"voice_mode": "fireside"}, "low"),
        ({"voice_mode": "nonsense"}, "medium"),
        ({}, "medium"),
    ],
)
def test_run_turn_passes_voice_mode_thinking_to_kernel(
    tmp_path, monkeypatch, kw, level
):
    seen: list[KernelSpec] = []
    monkeypatch.setattr(tr_mod, "make_kernel", lambda *a, **k: _FakeKernel(seen))
    monkeypatch.setattr(tr_mod.TurnRunner, "_log_pre_turn_hygiene", lambda self: None)
    runner = _runner(tmp_path)
    try:
        asyncio.run(
            runner.run_turn(
                "hi", turn_id="t1", outbound_recipient=None, silent=True, **kw
            )
        )
    except Exception:  # noqa: BLE001 — post-run bookkeeping on a fake result
        pass
    assert seen, "kernel never ran"
    assert seen[0].thinking == level
    logged = runner._events.of_kind("turn_thinking_level")
    if kw:
        assert [(e["voice_mode"], e["thinking"]) for e in logged] == [
            (kw["voice_mode"], level)
        ]
    else:
        assert logged == []


def test_build_spec_default_is_medium(tmp_path):
    assert _runner(tmp_path)._build_spec().thinking == "medium"


# ─── the Claude kernel actually honours off / low ───────────────────


def test_anthropic_off_disables_thinking():
    # Omitting the flag would leave the CLI default (adaptive) on.
    assert _thinking_to_sdk_dict("off") == {"type": "disabled"}
    assert _thinking_to_sdk_dict(None) is None
    assert _thinking_to_sdk_dict("medium") == {
        "type": "adaptive",
        "display": "summarized",
    }


@pytest.mark.parametrize(
    "level,thinking,effort",
    [
        # "off" must also cap effort: on models that reject disabled
        # thinking the CLI rewrites ``disabled`` to adaptive.
        ("off", {"type": "disabled"}, "low"),
        ("low", {"type": "adaptive", "display": "summarized"}, "low"),
        ("medium", {"type": "adaptive", "display": "summarized"}, None),
    ],
)
def test_anthropic_build_options(level, thinking, effort):
    opts = AnthropicKernel(CapturingEmitter())._build_options(
        KernelSpec(model="m", thinking=level)
    )
    assert opts.thinking == thinking
    assert opts.effort == effort


@pytest.mark.parametrize(
    "level,want,unwanted",
    [
        ("off", ["--thinking", "disabled", "--effort", "low"], []),
        ("low", ["--thinking", "adaptive", "--effort", "low"], []),
        ("medium", ["--thinking", "adaptive"], ["--effort"]),
    ],
)
def test_anthropic_off_reaches_cli_argv(level, want, unwanted):
    """The level must survive into the actual CLI argv the SDK builds —
    a dict on ClaudeAgentOptions is not proof the CLI sees it."""
    from claude_agent_sdk._internal.transport.subprocess_cli import (
        SubprocessCLITransport,
    )

    opts = AnthropicKernel(CapturingEmitter())._build_options(
        KernelSpec(model="m", thinking=level)
    )
    opts.cli_path = "/bin/true"
    cmd = SubprocessCLITransport(prompt="x", options=opts)._build_command()
    pairs = list(zip(cmd, cmd[1:]))
    for flag, val in zip(want[::2], want[1::2]):
        assert (flag, val) in pairs, cmd
    for flag in unwanted:
        assert flag not in cmd, cmd


# ─── transports carry the field ─────────────────────────────────────


def _surface_ctx(seen):
    async def run_turn(prompt, *, turn_id, outbound_recipient, **kw):
        seen.append(kw)

    return SimpleNamespace(
        events=SimpleNamespace(emit=lambda *a, **k: None),
        _current_turn_kind=None,
        turn_runner=SimpleNamespace(
            begin_chat_status=lambda *a: None,
            chat_status=None,
            end_chat_status=lambda *a, **k: None,
        ),
        _run_turn=run_turn,
        _surface_watcher=SimpleNamespace(settle_unresolved=lambda p, **kw: "archived"),
    )


@pytest.mark.parametrize(
    "front,kw",
    [
        (
            "type: status-chat\nvoice_mode: conversation\n",
            {"voice_mode": "conversation"},
        ),
        ("type: status-chat\nvoice_mode: fireside\n", {"voice_mode": "fireside"}),
        ("type: status-chat\ninput: voice\n", {}),  # push-to-talk
        ("type: note\nvoice_mode: conversation\n", {}),  # not a chat surface
    ],
)
def test_handle_surface_forwards_voice_mode(tmp_path, front, kw):
    from alice_speaking._dispatch import handle_surface

    p = tmp_path / "s.md"
    p.write_text(f"---\n{front}---\n\nvoice_mode: table\n")  # body text never parsed
    seen: list = []
    asyncio.run(handle_surface(_surface_ctx(seen), SimpleNamespace(path=p)))
    assert seen == [kw]


def test_status_site_surface_frontmatter():
    ss = importlib.import_module("status_site.server")
    cfg = SimpleNamespace(page_url=lambda page="": f"http://status.local/?p={page}")
    doc = ss.render_chat_surface(
        cfg, text="hi", prior=[], voice=True, voice_mode="conversation"
    )
    assert "\nvoice_mode: conversation\n" in doc.split("\n---", 1)[0] + "\n"
    assert "voice_mode" not in ss.render_chat_surface(
        cfg, text="hi", prior=[], voice=True
    )
    assert "voice_mode" not in ss.render_chat_surface(
        cfg, text="hi", prior=[], voice_mode="evil\nx"
    )


def test_chat_shim_passes_voice_mode():
    from status_site.sources.chat_shim import translate_send_body

    assert (
        translate_send_body({"text": "x", "voice_mode": "table"})["voice_mode"]
        == "table"
    )
    assert "voice_mode" not in translate_send_body({"text": "x"})


# ─── alice-console podman-exec path → alice-client env ──────────────


@pytest.fixture
def console_main():
    root = pathlib.Path(__file__).resolve().parents[1] / "apps" / "alice-console"
    sys.path.insert(0, str(root))
    try:
        try:
            mod = importlib.import_module("backend.main")
        except ImportError as e:  # CI installs no alice-console deps
            pytest.skip(f"alice-console deps missing: {e}")
        yield mod
    finally:
        sys.path.remove(str(root))


def test_console_voice_mode_env(console_main):
    m = console_main
    assert m._voice_mode("conversation") == "conversation"
    assert m._voice_mode(None) is None and m._voice_mode(" ") is None
    # An open page of another version: never passed off as the owner's own message.
    assert m._voice_mode("fireside") == m._voice_mode("unheardof") == "fireside"
    tok = m._VOICE_MODE.set("fireside")
    try:
        cmd = m._podman_client_cmd()
    finally:
        m._VOICE_MODE.reset(tok)
    i = cmd.index("ALICE_CLI_VOICE_MODE=fireside")
    assert cmd[i - 1] == "-e"
    assert not any("ALICE_CLI_VOICE_MODE" in a for a in m._podman_client_cmd())


def test_build_spec_marks_speaking_turn_env(tmp_path):
    """Speaking's own tool calls carry ALICE_SPEAKING_TURN=1 (status-chat's
    reply discriminator); the Anthropic kernel forwards it to the CLI env."""
    spec = _runner(tmp_path)._build_spec()
    assert spec.env == {tr_mod.SPEAKING_TURN_ENV: "1"}
    opts = AnthropicKernel(CapturingEmitter())._build_options(KernelSpec(model="m", env=spec.env))
    assert opts.env == {"ALICE_SPEAKING_TURN": "1"}
    assert not AnthropicKernel(CapturingEmitter())._build_options(KernelSpec(model="m")).env
