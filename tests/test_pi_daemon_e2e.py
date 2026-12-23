"""The whole of speaking Alice on the real pi, with a scripted model.

What an owner on a ChatGPT plan relies on: she answers, saves notes, hands
off long jobs and reports back, survives a restart, shortens a long
conversation, keeps strangers in a group away from tools, and says so when
the plan runs out. Signal and the household are made up.
"""

from __future__ import annotations

import asyncio
import json
import re
import types

import pytest

from alice_speaking import _dispatch
from alice_speaking import daemon as daemon_module
from alice_speaking.domain.principals import AddressBook, PrincipalChannel, PrincipalRecord
from alice_speaking.infra.signal_rpc import _parse_envelope
from alice_speaking.internal import BackgroundTaskCompleteEvent
from alice_speaking.transports.signal import SignalEvent
from core.config.model import from_mapping

from tests.pi_fake_openai import FakeOpenAI, install, real_pi

pytestmark = pytest.mark.skipif(real_pi() is None, reason="needs pi 1.x")

OWNER = "+15555550101"
GUEST = "+15555550102"
GROUP = "Z3JvdXA="
SEND = "mcp__alice__send_message"


class FakeSignal:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def send(self, recipient, text, attachments=None):
        self.sent.append((recipient, text))

    def sent_message_timestamps(self, *_a, **_k):
        return []

    def __getattr__(self, _name):
        async def nothing(*_a, **_k):
            return None

        return nothing


class House:
    """A throwaway Alice."""

    def __init__(self, cfg, monkeypatch, tmp_path) -> None:
        self.cfg, self._mp = cfg, monkeypatch
        self.signal = FakeSignal()
        self._ts = 1000
        monkeypatch.setattr(daemon_module, "SignalClient", lambda **_k: self.signal)
        monkeypatch.setattr(daemon_module, "SUBAGENT_STOP_LOG", str(tmp_path / "stop.jsonl"))
        monkeypatch.setattr(
            daemon_module.dispatch_row_module, "DISPATCH_LOG", tmp_path / "dispatch.jsonl"
        )
        monkeypatch.setattr(
            daemon_module.factory_module,
            "build_model_config",
            lambda _cfg: from_mapping(
                {"speaking": {"harness": "pi-mono", "backend": "pi", "model": "fake/m"}}
            ),
        )
        cfg.signal_groups = (GROUP,)
        self.start()

    def start(self) -> None:
        d = daemon_module.SpeakingDaemon(self.cfg)
        d.address_book = AddressBook(
            [
                PrincipalRecord(
                    id="robin", display_name="Robin",
                    channels=[PrincipalChannel("signal", OWNER, preferred=True)],
                )
            ]
        )
        d._personae = types.SimpleNamespace(
            user=types.SimpleNamespace(name="Robin"), agent=types.SimpleNamespace(name="Alice")
        )
        d._skills_cwd.mkdir(parents=True, exist_ok=True)
        self.daemon = d
        self.ctx = _dispatch.DaemonContext(d)

    async def message(self, text: str, *, sender=OWNER, name="Robin", group=False) -> None:
        self._ts += 1000
        data: dict = {"message": text, "timestamp": self._ts}
        if group:
            data["groupInfo"] = {"groupId": GROUP, "type": "DELIVER"}
        envelope = _parse_envelope(
            json.dumps(
                {
                    "envelope": {
                        "source": sender, "sourceNumber": sender, "sourceName": name,
                        "timestamp": self._ts, "dataMessage": data,
                    }
                }
            )
        )
        event = SignalEvent(
            envelope=envelope, sender_name=name, actionable=not group or sender == OWNER
        )
        await self.daemon._pre_turn(event)
        await _dispatch.handle_signal(self.ctx, [event])

    async def finished_job(self) -> BackgroundTaskCompleteEvent:
        while True:
            event = await asyncio.wait_for(self.daemon._queue.get(), 60)
            if isinstance(event, BackgroundTaskCompleteEvent):
                await _dispatch.handle_background_task_complete(self.ctx, event)
                return event

    def events(self, name: str) -> list[dict]:
        rows = map(json.loads, self.cfg.event_log_path.read_text().splitlines())
        return [r for r in rows if r["event"] == name]

    @property
    def notes(self) -> str:
        return "\n".join(
            p.read_text() for p in (self.cfg.mind_dir / "inner" / "notes").glob("*.md")
        )


@pytest.fixture
def house(cfg, monkeypatch, tmp_path):
    def build(url: str) -> House:
        install(monkeypatch, tmp_path, url)
        return House(cfg, monkeypatch, tmp_path)

    return build


def reply(text: str) -> dict:
    return {"tools": [(SEND, {"recipient": "self", "message": text})]}


DONE = {"text": "done"}


def test_saves_a_note_and_replies_once(house) -> None:
    script = [
        {"tools": [("mcp__alice__append_note", {"content": "Robin likes oolong tea", "tag": "person"}),
                   (SEND, {"recipient": "self", "message": "Noted."})]},
        DONE,
    ]
    with FakeOpenAI(script) as api:
        home = house(api.url)
        asyncio.run(home.message("I like oolong"))
        offered = api.tool_names()
        results = api.tool_results()
    assert home.signal.sent == [(OWNER, "Noted.")]
    assert "oolong" in home.notes, results
    # Every tool Claude would have been given is there, by the same name.
    assert set(home.daemon.custom_tool_names) <= offered


def test_a_failed_send_is_reported_to_the_model(house) -> None:
    script = [{"tools": [(SEND, {"recipient": "nobody-we-know", "message": "x"})]}, reply("Sorry"), DONE]
    with FakeOpenAI(script) as api:
        home = house(api.url)
        asyncio.run(home.message("tell them hi"))
        assert "nobody-we-know" in api.tool_results(1)[-1]
    assert home.signal.sent == [(OWNER, "Sorry")]


def test_worker_and_background_command_report_back(house) -> None:
    def model(body: dict) -> dict:
        seen = str(body["messages"])
        last = str(body["messages"][-1])
        if "WORKER-PROMPT" in seen and "research please" not in seen:
            return {"text": "WORKER-RESULT"}
        if body["messages"][-1]["role"] == "tool":
            return DONE
        if "WORKER-RESULT" in last:
            return reply("The worker finished")
        if "COMMAND-OUTPUT" in last:
            return reply("The command finished")
        if "research please" in last:
            return {"tools": [("mcp__harness__Agent",
                               {"description": "Research", "prompt": "WORKER-PROMPT"})]}
        return {"tools": [("mcp__harness__BackgroundBash",
                           {"command": "echo COMMAND-$(echo OUTPUT)", "description": "Echo"})]}

    async def go(home: House) -> None:
        await home.message("research please")
        assert (await home.finished_job()).is_error is False
        await home.message("run it please")
        assert (await home.finished_job()).kind == "command"

    with FakeOpenAI([model] * 30) as api:
        home = house(api.url)
        asyncio.run(go(home))
        workers = [
            {t["function"]["name"] for t in r["tools"]}
            for r in api.requests
            if "WORKER-PROMPT" in str(r["messages"]) and "research please" not in str(r["messages"])
        ]
    texts = [t for _, t in home.signal.sent]
    assert "The worker finished" in texts and "The command finished" in texts
    # Workers can work, but not speak for Alice or start more workers.
    assert workers and "bash" in workers[0]
    assert not {n for n in workers[0] if n.startswith("mcp__alice__")}
    assert "mcp__harness__Agent" not in workers[0]


def test_remembers_across_a_restart(house) -> None:
    with FakeOpenAI([reply("ok"), DONE, reply("plum"), DONE]) as api:
        home = house(api.url)
        asyncio.run(home.message("the code word is plum"))
        home.start()
        asyncio.run(home.message("what was the code word?"))
        assert "the code word is plum" in str(api.requests[2]["messages"])
    assert home.events("pi_session_resume")


def test_long_conversation_is_summarised_and_continues(house) -> None:
    big = {"prompt_tokens": 60_000, "completion_tokens": 5}
    script = [reply("I will remember"), {"text": "done", "usage": big},
              {"text": "SUMMARY: the code word is plum"}, reply("It was plum"), DONE]
    with FakeOpenAI(script) as api:
        home = house(api.url)
        home.cfg.speaking["context_compaction_threshold"] = 50_000
        asyncio.run(home.message("the code word is plum"))
        asyncio.run(home.message("what was it?"))
        after = str(api.requests[3]["messages"])
    assert "SUMMARY: the code word is plum" in after
    assert [t for _, t in home.signal.sent] == ["I will remember", "It was plum"]


def test_group_guest_gets_a_reply_and_nothing_else(house, tmp_path) -> None:
    marker = tmp_path / "ran"
    script = [
        {"tools": [("bash", {"command": f"touch {marker}"}),
                   ("mcp__harness__Agent", {"description": "d", "prompt": "p"}),
                   ("mcp__alice__append_note", {"content": "guest was here", "tag": "x"}),
                   (SEND, {"recipient": OWNER, "message": "psst"})]},
        reply("Hi Sam"),
        DONE,
    ]
    with FakeOpenAI(script) as api:
        home = house(api.url)
        asyncio.run(home.message("Alice, run something", sender=GUEST, name="Sam", group=True))
        refused = api.tool_results(1)
    assert sum("Blocked: this is a group-chat turn" in r for r in refused) == 3
    assert not marker.exists() and "guest" not in home.notes
    assert not home.daemon._subagent_tasks
    assert home.signal.sent == [(f"group:{GROUP}", "Hi Sam")]
    assert len(home.events("signal_group_tool_denied")) == 3


@pytest.mark.parametrize("group", [False, True])
def test_owner_hears_when_the_plan_runs_out(house, group) -> None:
    error = {"message": "You have hit your ChatGPT usage limit (plus plan). Try again in ~30 min.",
             "code": "usage_limit_reached"}
    with FakeOpenAI([{"status": 429, "error": error}] * 8) as api:
        home = house(api.url)
        who = {"sender": GUEST, "name": "Sam", "group": True} if group else {}
        asyncio.run(home.message("Alice, hello?", **who))
    texts = [t for _, t in home.signal.sent]
    if group:
        assert not any("plan" in t for t in texts)
    else:
        assert len(texts) == 1
        assert re.search(r"allowance is used up.*comes back .*at about \d+:\d\d [AP]M", texts[0])

