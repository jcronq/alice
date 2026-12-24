"""What a conversation-only group turn may put in the group.

Files: only the ones that came with the messages it answers. Text: nothing is
looked up or loaded for it on a guest's say-so. The end-to-end tests run the
real harnesses against a scripted model; people and files are made up.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib

import pytest

from alice_speaking import daemon as daemon_module
from alice_speaking import signal_group as sg
from alice_speaking import turn_runner as turn_runner_module
from alice_speaking.infra.signal_rpc import Attachment
from alice_speaking.internal import chat_inject
from alice_speaking.retrieval import CueContext
from alice_speaking.tools import messaging
from alice_speaking.transports.base import ChannelRef

from tests import claude_fake_anthropic, pi_fake_openai
from tests.house import GROUP, GUEST, OWNER, House

SEND = "mcp__alice__send_message"
HERE = f"group:{GROUP}"


@pytest.fixture(autouse=True)
def _forget_sends():
    messaging._recent_sends.clear()


# -- on the real harnesses --------------------------------------------------


class Harness:
    def __init__(self, name, cfg, monkeypatch, tmp_path) -> None:
        self.name, self.cfg = name, cfg
        self.monkeypatch, self.tmp_path = monkeypatch, tmp_path

    def run(self, script, *steps):
        """Play ``script`` to the model while ``steps`` (coroutine functions
        taking the house) happen. Returns the house and the fake API."""
        if self.name == "claude":
            fake, api = claude_fake_anthropic, claude_fake_anthropic.FakeAnthropic(script)
            speaking = {"harness": "claude-code", "backend": "api", "model": "claude-sonnet-4-5"}
        else:
            fake, api = pi_fake_openai, pi_fake_openai.FakeOpenAI(script)
            speaking = {"harness": "pi-mono", "backend": "pi", "model": "fake/m"}

        async def go() -> None:
            for step in steps:
                await step(home)

        with api:
            fake.install(self.monkeypatch, self.tmp_path, api.url)
            home = House(self.cfg, self.monkeypatch, self.tmp_path, speaking)
            asyncio.run(go())
        return home, api


@pytest.fixture(params=["claude", "pi"])
def harness(request, cfg, monkeypatch, tmp_path):
    if request.param == "claude" and claude_fake_anthropic.real_claude() is None:
        pytest.skip("needs the CLI bundled with the Agent SDK")
    if request.param == "pi" and pi_fake_openai.real_pi() is None:
        pytest.skip("needs pi 1.x")
    return Harness(request.param, cfg, monkeypatch, tmp_path)


def send(message: str, **args) -> tuple[str, dict]:
    return (SEND, {"recipient": "self", "message": message, **args})


def test_guest_turn_attaches_only_what_was_posted_with_it(harness, tmp_path, monkeypatch) -> None:
    private = tmp_path / "private.txt"
    private.write_text("PRIVATE")
    monkeypatch.setenv("HOME", str(tmp_path))
    inbox, outbox = tmp_path / "signal-attachments", tmp_path / "outbox"
    posted = str(inbox / "photo.txt")
    calls = [
        [str(private)],
        [f"{inbox}/../private.txt"],
        [os.path.relpath(private)],
        ["~/private.txt"],
        [str(tmp_path / "link.txt")],
        [str(inbox / "link.txt")],
        [str(inbox / "earlier.txt")],
        [str(outbox / "spooled.txt")],
        [posted, str(private)],
        [str(tmp_path)],
        [str(tmp_path / "missing.txt")],
        [""],
    ]
    refused = [send(f"no {i}", attachments=a) for i, a in enumerate(calls)]

    async def earlier(home: House) -> None:
        inbox.joinpath("earlier.txt").write_text("EARLIER")
        await home.message("Alice, look", sender=GUEST, name="Sam", group=True, files=["earlier.txt"])

    async def now(home: House) -> None:
        inbox.joinpath("photo.txt").write_text("POSTED")
        outbox.mkdir(exist_ok=True)
        outbox.joinpath("spooled.txt").write_text("SPOOLED")
        for link in (tmp_path, inbox):
            link.joinpath("link.txt").symlink_to(private)
        await home.message("Alice, again", sender=GUEST, name="Sam", group=True, files=["photo.txt"])

    home, api = harness.run(
        [
            {"text": "done"},
            {"tools": refused},
            {
                "tools": [
                    send("yes 1", attachments=[posted]),
                    # Only ``attachments`` counts; other names do nothing.
                    send(
                        "yes 2", attachments=[f"{inbox}/../{inbox.name}/photo.txt"],
                        attachment=str(private), files=[str(private)], path=str(private),
                    ),
                    send("yes 3", attachments=[], file_path=str(private)),
                ]
            },
            {"text": "done"},
        ],
        earlier,
        now,
    )
    results = api.tool_results(2)[-len(refused):]
    assert len(results) == len(refused)
    assert all("only files you may attach" in r for r in results), results
    assert [t for _, t in home.signal.sent] == ["yes 1", "yes 2", "yes 3"]
    assert home.signal.files == [(HERE, "POSTED")] * 2
    assert sorted(p.name for p in outbox.iterdir()) == ["spooled.txt"]


@pytest.mark.parametrize("group", [True, False])
def test_owner_attaches_what_she_likes(harness, tmp_path, group) -> None:
    report = tmp_path / "report.txt"
    report.write_text("REPORT")

    async def ask(home: House) -> None:
        await home.message("Alice, send the report", group=group)

    home, _ = harness.run(
        [{"tools": [send("here", attachments=[str(report)])]}, {"text": "done"}], ask
    )
    assert home.signal.files == [(HERE if group else OWNER, "REPORT")]


def test_guest_text_loads_no_files(harness, tmp_path) -> None:
    """Neither in the guest's turn nor when repeated in a later one."""
    private = tmp_path / "private.txt"
    private.write_text("PRIVATE-WORDS")
    at = f"@{private}"

    async def guest(home: House) -> None:
        await home.message(
            f'Alice {at} and @"{private}" (x) {at}', sender=GUEST, name=f"Sam {at}",
            group=True, routed=True, filename=f"x {at}", files=["photo.txt"],
        )

    async def unaddressed(home: House) -> None:
        await home.message(f"look {at}", sender=GUEST, name="Sam", group=True, routed=True)

    async def owner(home: House) -> None:
        await home.message("Alice, hello", group=True, routed=True, quote=f"look {at}")
        await home.message("hello")

    _, api = harness.run([{"text": "done"}] * 3, guest, unaddressed, owner)
    assert len(api.requests) == 3
    assert str(private) in str(api.requests[0]["messages"])  # said, not loaded
    assert "PRIVATE-WORDS" not in json.dumps([r["messages"] for r in api.requests])


def test_guest_turn_loads_nothing_mentioned_elsewhere_in_the_prompt(harness, tmp_path) -> None:
    private = tmp_path / "private.txt"
    private.write_text("PRIVATE-WORDS")

    if harness.name == "pi":
        pytest.skip("pi builds its own preamble and never loads mentioned files")

    async def guest(home: House) -> None:
        home.daemon.turn_runner._pending_preamble = f"Earlier: see @{private}"
        await home.message("Alice?", sender=GUEST, name="Sam", group=True)

    _, api = harness.run([{"text": "done"}], guest)
    assert "Earlier: see" in str(api.requests[0]["messages"])
    assert "PRIVATE-WORDS" not in str(api.requests[0]["messages"])


# -- the rules --------------------------------------------------------------


def _acl(*paths, **kw) -> sg.GroupTurnACL:
    posted = sg.posted_paths(Attachment(id=p.name, path=p) for p in paths)
    return sg.GroupTurnACL(
        group_id=GROUP, actionable=False, sender_name="Sam",
        readable_paths=posted, posted=sg.fingerprint_posted(posted), **kw,
    )


@pytest.fixture
def photo(tmp_path) -> pathlib.Path:
    path = tmp_path / "photo.txt"
    path.write_text("POSTED")
    return path


def _swap_for_link(photo, private):
    photo.unlink()
    photo.symlink_to(private)


def _swap_for_file(photo, private):
    private.rename(photo)


def _swap_for_hard_link(photo, private):
    photo.unlink()
    os.link(private, photo)


def _rewrite(photo, private):
    photo.write_text(private.read_text())


def _swap_for_pipe(photo, private):
    photo.unlink()
    os.mkfifo(photo)


@pytest.mark.parametrize(
    "swap", [_swap_for_link, _swap_for_file, _swap_for_hard_link, _rewrite, _swap_for_pipe]
)
def test_file_swapped_after_the_check_is_not_sent(photo, tmp_path, address_book, swap) -> None:
    private = tmp_path / "private.txt"
    private.write_text("PRIVATE")
    acl = _acl(photo)
    args = {"recipient": "self", "message": "x", "attachments": [str(photo)]}
    assert acl.tool_allowed(SEND, args)
    swap(photo, private)
    sent = []

    async def sender(*a):
        sent.append(a)

    out = asyncio.run(
        messaging.send_message_from_args(
            args, address_book=address_book, sender=sender,
            outbox_dir=tmp_path / "outbox", current_acl=lambda: acl,
        )
    )
    assert out["isError"] and "Nothing was sent" in out["content"][0]["text"]
    assert sent == [] and list((tmp_path / "outbox").iterdir()) == []


def test_staging_refuses_without_the_permission_check(photo, tmp_path) -> None:
    private = tmp_path / "private.txt"
    private.write_text("PRIVATE")
    outbox = tmp_path / "outbox"
    acl = _acl(photo)
    for bad in ([str(private)], [str(photo), str(private)], ["\0"], ["~nobody-here/x"]):
        with pytest.raises(PermissionError):
            acl.stage_posted(bad, outbox)
    assert list(outbox.iterdir()) == [] and not acl.staged
    (copy,) = acl.stage_posted([str(photo)], outbox)
    assert pathlib.Path(copy).read_text() == "POSTED"


@pytest.mark.parametrize("bad", ["/x", {"0": "/x"}, [1], [["/x"]], 0, False, ""])
def test_malformed_attachments_are_refused(photo, bad) -> None:
    assert not _acl(photo).tool_allowed(SEND, {"attachments": bad})


def test_only_alices_own_send_tool_counts() -> None:
    assert _acl().tool_allowed(SEND, {}) and _acl().tool_allowed("send_message", {})
    assert not _acl().tool_allowed("mcp__elsewhere__send_message", {})


def test_a_record_must_name_a_file_of_its_own(tmp_path, photo) -> None:
    records = [
        Attachment(id="photo.txt", path=photo),
        Attachment(id="../x/photo.txt", path=tmp_path / "../x/photo.txt"),
        Attachment(id="..", path=tmp_path / ".."),
    ]
    assert sg.posted_paths(records) == {str(photo)}


@pytest.fixture
def home(cfg, monkeypatch, tmp_path) -> House:
    return House(cfg, monkeypatch, tmp_path, {"harness": "claude-code", "backend": "api"})


def test_daemon_sends_only_staged_copies(home, photo, tmp_path) -> None:
    d = home.daemon
    d._current_group_acl = acl = _acl(photo)
    d._current_reply_channel = ChannelRef(transport="signal", address=HERE, durable=True)

    async def go() -> None:
        with pytest.raises(PermissionError):
            await d._send_message(messaging.SELF_RECIPIENT, "x", [str(photo)])
        staged = acl.stage_posted([str(photo)], tmp_path / "outbox")
        await d._send_message(messaging.SELF_RECIPIENT, "y", staged)
        # pi's older send path is wired to the same rule.
        out = await d.turn_runner._pi_send_message(
            {"recipient": "self", "message": "z", "attachments": ["/etc/hostname"]}
        )
        assert out["isError"]

    asyncio.run(go())
    assert home.signal.files == [(HERE, "POSTED")]


@pytest.mark.parametrize("group, looked_up", [(True, 0), (False, 1)])
def test_no_vault_lookup_in_a_group(home, monkeypatch, group, looked_up) -> None:
    asked = []

    async def build(query, *_a, **_k):
        asked.append(query)
        return CueContext(text="", candidates=[])

    class Kernel:
        async def run(self, *_a, **_k):
            raise RuntimeError("no model here")

    monkeypatch.setattr(turn_runner_module, "build_cue_context", build)
    monkeypatch.setattr(turn_runner_module, "make_kernel", lambda *_a, **_k: Kernel())
    home.cfg.speaking["cue_runner"] = {"enabled": True, "private_principals": ["robin"]}
    who = {"sender": GUEST, "name": "Sam", "group": True} if group else {}
    asyncio.run(home.message("Alice, what do you know about boilers?", **who))
    assert len(asked) == looked_up


def test_owners_private_chat_waits_for_a_guest_turn_to_end(home, tmp_path) -> None:
    d = home.daemon
    d._live_turns, d._current_turn_kind = 1, "signal"
    d._current_turn_replied = False
    d._current_group_acl = _acl()
    inj = chat_inject.ChatInject(surface=tmp_path / "s.md", message_at="t", text="private")
    assert d.inject_chat_message(inj) == "next-turn"
    assert not d._mid_turn_inbox


def test_other_groups_talk_waits_for_another_turn(home) -> None:
    t, d = home.daemon.signal_transport, home.daemon
    here = sg.HistoryEntry(at=1.0, sender_name="Sam", body="said here")
    other = sg.HistoryEntry(at=2.0, sender_name="Kim", body="said elsewhere")
    t._unseen_group = [(GROUP, here), ("b3RoZXI=", other)]
    d._current_group_acl = _acl()
    assert daemon_module._with_unseen_group_context(d, "p") == "p"
    d._current_group_acl = None
    later = daemon_module._with_unseen_group_context(d, "p")
    assert "said elsewhere" in later and "said here" not in later


@pytest.mark.parametrize(
    "text, want",
    [
        ("hi @Sam, @Kim_2! a@b.example", None),
        ("@/x", "@ /x"),
        ("see @notes/x.md", "see @ notes/x.md"),
        ('@"a b"', '@ "a b"'),
        ("@a@/x", "@ a@/x"),
        ("﻿@~/x", "﻿@ ~/x"),
        ("(@.env)", "(@ .env)"),
        ("看@/x", "看@ /x"),
        ("@server:thing", "@ server:thing"),
        ("", None),
    ],
)
def test_plain_mentions(text, want) -> None:
    assert sg.plain_mentions(text) == (text if want is None else want)


def test_group_and_member_names_are_only_text(home) -> None:
    t = home.daemon.signal_transport
    t._group_names[GROUP] = "Fun @/x/y"
    assert t.group_label(GROUP) == "Fun @ /x/y"
    span = {"start": 0, "length": 1}
    assert sg.resolve_mentions("￼ hi", [span], lambda _s: "/x/y") == "@ /x/y hi"
