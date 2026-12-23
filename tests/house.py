"""A throwaway speaking Alice: the real daemon, a made-up owner, no Signal."""

from __future__ import annotations

import asyncio
import json
import types

from alice_speaking import _dispatch
from alice_speaking import daemon as daemon_module
from alice_speaking.domain.principals import AddressBook, PrincipalChannel, PrincipalRecord
from alice_speaking.infra.signal_rpc import _parse_envelope
from alice_speaking.internal import BackgroundTaskCompleteEvent
from alice_speaking.transports.signal import SignalEvent
from core.config.model import from_mapping


OWNER = "+15555550101"
GUEST = "+15555550102"
GROUP = "Z3JvdXA="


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

    def __init__(self, cfg, monkeypatch, tmp_path, speaking: dict) -> None:
        self.cfg = cfg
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
            lambda _cfg: from_mapping({"speaking": speaking}),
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

    async def finished_job(self, limit: float = 60) -> BackgroundTaskCompleteEvent:
        while True:
            event = await asyncio.wait_for(self.daemon._queue.get(), limit)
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
