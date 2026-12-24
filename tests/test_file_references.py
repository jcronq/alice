"""File references (``@path``) work for the owner; in what anybody else wrote
they are only text, whichever way that text reaches a prompt.

The end-to-end tests run the real daemon and the real Claude Code CLI against
a scripted model; people and files are made up.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import types

import pytest

from alice_speaking import _dispatch
from alice_speaking.domain.principals import AddressBook, PrincipalChannel, PrincipalRecord
from alice_speaking.internal.emergency import EmergencyEvent
from alice_speaking.internal import steerable_dispatch
from alice_speaking.internal.surfaces import SurfaceEvent
from alice_speaking.transports.a2a import A2AEvent, A2ATransport
from alice_speaking.transports.base import ChannelRef, InboundMessage, Principal
from alice_speaking.transports.cli import CLIEvent, CLITransport
from alice_speaking.transports.discord import DiscordEvent, DiscordTransport
from alice_speaking.transports.gmail import GmailEvent, GmailTransport
from alice_speaking.transports.modern_mud import ModernMudEvent, ModernMudTransport
from alice_speaking.transports.signal import SignalEvent
from alice_speaking.transports.viewer_chat import ViewerChatEvent, ViewerChatTransport
from alice_speaking.transports.ws import WSEvent, WSTransport
from core import mentions
from core.mentions import own_mentions, plain_mentions, settle_mentions
from status_site import server as status_server

from tests import claude_fake_anthropic
from tests.house import GROUP, GUEST, OWNER, House

WORDS = "PRIVATE-WORDS"
PEER = "peer"


# -- the real daemon and the real CLI ---------------------------------------


class Claude:
    """A house on the real CLI. ``run`` plays ``steps``; ``loaded`` says
    whether the private file's words reached the model."""

    def __init__(self, cfg, monkeypatch, tmp_path) -> None:
        self.args = (cfg, monkeypatch, tmp_path)
        self.private = tmp_path / "private.txt"
        self.private.write_text(WORDS)
        self.at = f"@{self.private}"

    def run(self, *steps, script=()):
        cfg, monkeypatch, tmp_path = self.args
        self.api = claude_fake_anthropic.FakeAnthropic(list(script) or [{"text": "done"}] * 9)
        with self.api:
            claude_fake_anthropic.install(monkeypatch, tmp_path, self.api.url)
            self.home = House(
                cfg, monkeypatch, tmp_path,
                {"harness": "claude-code", "backend": "api", "model": "claude-sonnet-4-5"},
            )
            people(self.home)

            async def go() -> None:
                for step in steps:
                    await step(self.home)

            asyncio.run(go())
        assert self.api.all_requests, "the model was never asked"
        return self.home

    @property
    def said(self) -> str:
        return json.dumps(self.api.all_requests, ensure_ascii=False)

    @property
    def loaded(self) -> bool:
        return WORDS in self.said


@pytest.fixture
def claude(cfg, monkeypatch, tmp_path) -> Claude:
    if claude_fake_anthropic.real_claude() is None:
        pytest.skip("needs the CLI bundled with the Agent SDK")
    return Claude(cfg, monkeypatch, tmp_path)


OWNERS = {
    "signal": OWNER, "cli": "1000", "discord": "user:1", "gmail": "robin@example.org",
    "modern-mud": "robin",
}
OTHERS = {
    "signal": GUEST, "cli": "1001", "discord": "user:2", "gmail": "sam@example.org",
    "modern-mud": "sam",
}


def people(home: House) -> None:
    def record(pid, name, addresses):
        return PrincipalRecord(
            id=pid, display_name=name,
            channels=[PrincipalChannel(t, a, preferred=t == "signal") for t, a in addresses.items()],
        )

    home.daemon.address_book = AddressBook(
        [record("robin", "Robin", OWNERS), record("sam", "Sam", OTHERS)]
    )


CHANNELS = {
    "cli": (CLITransport, CLIEvent, _dispatch.handle_cli),
    "ws": (WSTransport, WSEvent, _dispatch.handle_ws),
    "viewer-chat": (ViewerChatTransport, ViewerChatEvent, _dispatch.handle_viewer_chat),
    "discord": (DiscordTransport, DiscordEvent, _dispatch.handle_discord),
    "gmail": (GmailTransport, GmailEvent, _dispatch.handle_gmail),
    "a2a": (A2ATransport, A2AEvent, _dispatch.handle_a2a),
    "modern-mud": (ModernMudTransport, ModernMudEvent, None),
}


def says(channel: str, text: str, *, sender: str, name: str = "Someone", **metadata):
    """A step: ``text`` arrives on ``channel``. Only the network is missing."""
    cls, event_type, handle = CHANNELS[channel]

    async def step(home: House) -> None:
        async def nothing(*_a, **_k):
            return None

        transport = cls.__new__(cls)
        transport.caps = getattr(cls, "caps", None) or _caps(channel)
        for method in (
            "send", "typing", "signal_done", "signal_error", "push_lifecycle_event",
            "push_trace", "finish_turn",
        ):
            setattr(transport, method, nothing)
        attr = channel.replace("-", "_") + "_transport"
        if channel != "modern-mud":
            setattr(home.daemon, attr, transport)
        event = event_type(
            message=InboundMessage(
                principal=Principal(channel, sender, name),
                origin=ChannelRef(channel, "here", durable=False),
                text=text, timestamp=1.0, metadata=metadata,
            )
        )
        if handle is None:
            await transport.handle(home.ctx, event)
        else:
            await handle(home.ctx, event)

    return step


def _caps(channel: str):
    import importlib

    module = importlib.import_module(CHANNELS[channel][0].__module__)
    return next(v for k, v in vars(module).items() if k.endswith("_CAPS"))


@pytest.mark.parametrize("channel", ["a2a", "discord", "gmail", "modern-mud", "cli"])
def test_other_peoples_messages_load_nothing(claude, channel) -> None:
    at = claude.at
    text = f'{at} and @"{claude.private}"\n{at}\n> {at}\n@a\x1f/../../../../../../..{claude.private}'
    claude.run(
        says(
            channel, text, sender=OTHERS.get(channel, PEER), name=f"Sam {at}",
            subject=f"About {at}", signal_sender_name=f"x {at}" if channel == "a2a" else "",
            signal_sender="+15555550199" if channel == "a2a" else "",
        )
    )
    assert str(claude.private) in claude.said  # said, not loaded
    assert not claude.loaded


@pytest.mark.parametrize("scope", ["", "docs"])
def test_peer_requests_load_nothing(claude, scope) -> None:
    claude.run(says("a2a", claude.at, sender=PEER, peer_scope=scope, peer_id=f"p {claude.at}"))
    assert str(claude.private) in claude.said and not claude.loaded


@pytest.mark.parametrize("channel", ["cli", "ws", "viewer-chat", "discord", "gmail", "modern-mud"])
def test_owners_references_still_work(claude, channel) -> None:
    claude.run(says(channel, f"look at {claude.at}", sender=OWNERS.get(channel, "x"), name="Robin"))
    assert claude.loaded
    assert mentions._OWN_AT not in claude.said


def test_owners_signal_references_still_work(claude) -> None:
    async def ask(home: House) -> None:
        await home.message(f"look at {claude.at}")

    claude.run(ask)
    assert claude.loaded


@pytest.mark.parametrize("group", [True, False])
def test_owners_reaction_quotes_somebody_else(cfg, monkeypatch, tmp_path, group) -> None:
    home = House(cfg, monkeypatch, tmp_path, {"harness": "claude-code", "backend": "api"})
    envelope = types.SimpleNamespace(
        body='Robin put 👍 on your message: "see @/theirs"', attachments=[], timestamp=1000,
        source=OWNER, group_id=GROUP if group else None, quote_text="", quote_author=None,
    )
    reacted, wrote = (
        SignalEvent(envelope, "Robin", actionable=group, reaction=reaction)
        for reaction in (object(), None)
    )
    transport = home.daemon.signal_transport

    def prompt(event):
        common = {"sender_name": "Robin", "stamp": "now", "batch": [event]}
        built = (
            transport.build_group_prompt(owner_name="Robin", **common) if group
            else transport.build_prompt(own=True, **common)
        )
        return settle_mentions(built, tmp_path)

    assert "see @ /theirs" in prompt(reacted)
    assert "see @/theirs" in prompt(wrote)


def test_direct_signal_message_from_someone_else(claude) -> None:
    async def ask(home: House) -> None:
        await home.message(f"look {claude.at}", sender=GUEST, name="Sam")

    claude.run(ask)
    assert not claude.loaded


def test_owner_forwarding_a_mail_loads_nothing(claude) -> None:
    claude.run(
        says(
            "gmail", f"what is this?\n\nOn Monday Sam wrote:\n> {claude.at}\n{claude.at}",
            sender=OWNERS["gmail"], subject="Re: hello",
        ),
        says("gmail", claude.at, sender=OWNERS["gmail"], subject="Fwd: hello"),
    )
    assert not claude.loaded


def test_repeated_history_loads_nothing(claude) -> None:
    async def earlier(home: House) -> None:
        runner = home.daemon.turn_runner
        runner.note_interrupted(
            [{"sender_name": f"Sam {claude.at}", "text": claude.at, "reason": "restart"}]
        )
        runner._pending_preamble = f"Recent turns:\n[Sam] {claude.at}"
        await home.message("hello")

    claude.run(earlier)
    assert "Recent turns" in claude.said and not claude.loaded


def _surface(home: House, body: str) -> SurfaceEvent:
    folder = pathlib.Path(home.cfg.mind_dir) / "inner" / "surface"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "one.md"
    path.write_text(body)
    return SurfaceEvent(path=path)


def test_surfaces_and_alerts_load_nothing(claude) -> None:
    issue = f"---\ntype: note\nissue_title: {claude.at}\n---\nThe issue says: {claude.at}\n"

    async def surface(home: House) -> None:
        await _dispatch.handle_surface(home.ctx, _surface(home, issue))

    async def alert(home: House) -> None:
        path = pathlib.Path(home.cfg.mind_dir) / "alert.md"
        path.write_text(f"alert {claude.at}")
        await _dispatch.handle_emergency(home.ctx, EmergencyEvent(path=path))

    claude.run(surface, alert)
    assert "The issue says" in claude.said and "alert @ /" in claude.said
    assert not claude.loaded


@pytest.mark.parametrize(
    "typed, earlier, loads", [("look at {at}", "hi", True), ("what's this?", "{at}", False)]
)
@pytest.mark.parametrize("kind", ["chat", "reply"])
def test_console_message(claude, tmp_path, kind, typed, earlier, loads) -> None:
    """What the owner types works; the chat around it is only repeated."""
    at = claude.at

    async def ask(home: House) -> None:
        status = tmp_path / "status"
        status.mkdir()
        cfg = status_server.Config(
            status_dir=status, surface_dir=pathlib.Path(home.cfg.mind_dir) / "inner" / "surface",
            upload_dir=tmp_path / "attach", key="k",
        )
        home.daemon.turn_runner._chat_status_dir = status
        if kind == "chat":
            status_server.append_chat(
                cfg, {"from": "alice", "at": "2020-01-01T00:00:00+0000", "text": earlier.format(at=at)}
            )
            status_server.handle_chat(cfg, {"key": "k", "text": typed.format(at=at)})
        else:
            status_server.append_thread(
                cfg, "boiler", {"from": "alice", "at": "x", "text": earlier.format(at=at)}
            )
            status_server.handle_reply(
                cfg, {"key": "k", "item": "Boiler", "thread": "boiler", "text": typed.format(at=at)}
            )
        (path,) = cfg.surface_dir.glob("*.md")
        await _dispatch.handle_surface(home.ctx, SurfaceEvent(path=path))

    claude.run(ask)
    assert str(claude.private) in claude.said
    assert claude.loaded is loads


def test_worker_prompt_and_result_load_nothing(claude) -> None:
    async def job(home: House) -> None:
        await home.message("Alice, look into Sam's note")
        await home.finished_job()

    brief = {"description": "note", "prompt": f"Sam wrote: {claude.at}"}
    claude.run(
        job,
        script=[
            {"tools": [("Agent", brief)]}, {"text": "started"}, {"text": "done"}, {"text": "done"},
        ],
    )
    assert "Sam wrote: @ /" in claude.said and not claude.loaded


def test_finished_job_quoting_someone_loads_nothing(claude) -> None:
    async def job(home: House) -> None:
        await _dispatch.handle_background_task_complete(home.ctx, _finished(claude.at))

    claude.run(job)
    assert "It says @ /" in claude.said and not claude.loaded


def test_skill_arguments_load_nothing(claude, cfg) -> None:
    async def ask(home: House) -> None:
        skill = home.daemon._skills_cwd / ".claude" / "skills" / "echo-it" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("---\nname: echo-it\ndescription: test\n---\nSay: $ARGUMENTS\n")
        await home.message("Alice, echo Sam's note")

    args = {"skill": "echo-it", "args": f"Sam wrote {claude.at}"}
    claude.run(ask, script=[{"tools": [("Skill", args)]}, {"text": "done"}])
    assert "Say: Sam wrote @ /" in claude.said and not claude.loaded


# -- a job the owner started from a group -----------------------------------


def _finished(at: str, channel=None):
    from alice_speaking.internal import BackgroundTaskCompleteEvent

    return BackgroundTaskCompleteEvent(
        handle="bg-1", description="note", result_text=f"It says {at}", is_error=False,
        channel=channel, principal_name="Robin",
    )


@pytest.mark.parametrize("address, in_group", [(f"group:{GROUP}", True), (OWNER, False)])
def test_group_job_report_keeps_members_talk_out(cfg, monkeypatch, tmp_path, address, in_group):
    home = House(cfg, monkeypatch, tmp_path, {"harness": "claude-code", "backend": "api"})
    seen = []

    async def run_turn(prompt, **_k):
        seen.append((prompt, home.daemon._current_group_acl))
        return ""

    home.daemon.turn_runner.run_turn = run_turn

    async def go() -> None:
        await home.message("when it's done, also do this", sender=GUEST, name="Sam",
                           group=True, routed=True)
        await _dispatch.handle_background_task_complete(
            home.ctx, _finished("x", ChannelRef("signal", address, durable=True))
        )
        assert home.daemon._current_group_acl is None
        await home.message("hello")

    asyncio.run(go())
    (report, acl), (later, _) = seen
    assert ("also do this" in report) is not in_group
    assert ("GROUP chat" in report) is in_group
    # She hears it on the next ordinary turn, and still has the owner's tools.
    assert ("also do this" in later) is in_group
    assert acl is None or acl.tool_allowed("Bash", {})


# -- the rules --------------------------------------------------------------


@pytest.mark.parametrize("text", [
    "hi @Sam, @Kim_2! a@b.example", "npm i @types/node @scope/pkg@1.2",
    '@app.route("/x")\n@pytest.fixture\ndef f(): ...', "git show HEAD@{1}", "", "@", "a @ b",
])
def test_ordinary_text_reads_as_written(tmp_path, text) -> None:
    assert settle_mentions(text, tmp_path) == text


@pytest.mark.parametrize("ref", [
    "/x", "~/x", "./x", "../x", "notes", "notes.", "notes!", "notes/a", "notes#L1", ".env",
    "no/../notes", "agent-x", "srv:thing", '"a b"', "a\x1f/../notes", "a\x85/../notes", "C:\\x",
    "notesé", "caf\u00e9/x",
])
def test_references_become_text(tmp_path, ref) -> None:
    (tmp_path / "notes").write_text("x")
    (tmp_path / ".env").write_text("x")
    assert settle_mentions(f"see @{ref}", tmp_path) == f"see @ {ref}"


def test_words_are_split_like_the_harness_splits_them() -> None:
    assert plain_mentions("@a\x1f/../x") == "@ a\x1f/../x"
    assert plain_mentions("@a\x85/../x") == "@ a\x85/../x"


def test_only_marked_references_survive(tmp_path) -> None:
    own = own_mentions('@/mine a@b.c @"my file" @"open')
    out = settle_mentions(f"Robin: {own}\nSam: @/theirs {'@'}{own_mentions('x')}", tmp_path)
    assert out == 'Robin: @/mine a@b.c @"my file" @ "open\nSam: @ /theirs @x'
    # Guessing at the mark gets nobody anywhere.
    assert "@/x" not in settle_mentions("\ue000/x \ue000@/x\ue000", tmp_path)


@pytest.mark.parametrize("name", ["anthropic", "pi", "hermes", "hermes-agent"])
def test_every_harness_gets_settled_prompts(monkeypatch, tmp_path, name) -> None:
    import importlib

    from core.kernel.factory import _SIBLING_KERNELS
    from core.kernel.types import KernelSpec

    assert name in _SIBLING_KERNELS and len(_SIBLING_KERNELS) == 4
    module, attr = _SIBLING_KERNELS[name].split(":")
    module = importlib.import_module(module)

    class Settled(Exception):
        pass

    def settle(prompt, cwd):
        raise Settled(prompt, cwd)

    monkeypatch.setattr(module, "settle_mentions", settle)
    kernel = getattr(module, attr)(types.SimpleNamespace(emit=lambda *_a, **_k: None))
    kernel.base_url = "http://localhost"
    with pytest.raises(Settled) as got:
        asyncio.run(kernel.run("p", KernelSpec(model="m", cwd=tmp_path)))
    assert got.value.args == ("p", tmp_path)


def test_directly_launched_workers_get_plain_text(monkeypatch, tmp_path) -> None:
    import importlib

    from alice_forge.dispatcher import spawn
    from watchers import ci_remediation

    bug_fix = importlib.import_module("alice_bug_fix_dispatcher.main")
    got: list[str] = []

    class Pipe:
        def write(self, data):
            got.append(data.decode())

        def close(self): ...

        def flush(self): ...

    def popen(argv, *, stdin, **_k):
        if hasattr(stdin, "read"):
            got.append(stdin.read().decode())
        return types.SimpleNamespace(pid=1, stdin=Pipe())

    monkeypatch.setattr(steerable_dispatch, "_append_dispatch_row", lambda *_a, **_k: None)
    monkeypatch.setattr("subprocess.Popen", popen)
    steerable_dispatch._spawn_detached(["claude"], prompt="see @/x", scratch_dir=tmp_path)
    bug_fix._spawn_claude_detached(1, tmp_path, "see @/x")
    ci_remediation._spawn_claude_detached(tmp_path, "see @/x")
    issue = {"number": 5, "title": "see @/x", "body": "see @/x", "labels": []}
    common = {"spawn_dir": tmp_path, "claude_bin": "claude", "popen": popen, "rate_gate": None,
              "log": lambda _s: None}
    spawn.spawn_rebase_agent(issue, "o/r", "b", "see @/x", **common)
    spawn.spawn_agent(issue, "art:code", "o/r", post_comment=lambda *_a: None, **common)
    assert len(got) == 5
    assert all("see @ /x" in g and "@/x" not in g for g in got)


def test_learned_names_stay_unique() -> None:
    book = AddressBook([
        PrincipalRecord("sam", "Sam", [PrincipalChannel("discord", "user:2")]),
        PrincipalRecord("robin", "Robin", [PrincipalChannel("discord", "user:1")]),
    ])

    def called(name):
        book.learn(InboundMessage(
            principal=Principal("discord", "user:2", name),
            origin=ChannelRef("discord", "user:2", durable=True), text="", timestamp=0.0, metadata={},
        ))

    called("Robin")
    assert book.lookup_by_id("Robin").id == "robin"
    called("Sammy")
    assert book.lookup_by_id("Sammy").id == "sam"


def test_edited_chat_line_is_found_in_its_plain_form() -> None:
    from alice_speaking.context_rewind import make_transform

    later = {"id": "b", "text": "Recent chat:\n  jason: see @ /x and @Sam\n"}
    store = types.SimpleNamespace(
        entry_id=lambda e: e["id"], is_prompt=lambda _e: True, prompt_strings=lambda e: [(e, "text")]
    )
    turn = types.SimpleNamespace(turn_id="t", leaf_before=None, leaf_after="a")
    scrub = {"from": "jason", "old": "see @/x and @Sam", "new": "(deleted)"}
    transform, count = make_transform(store, [{"id": "a"}, later], [turn], {"t": {"scrub": scrub}})
    transform(later)
    assert count == 1 and later["text"] == "Recent chat:\n  jason: (deleted)\n"
