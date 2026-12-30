"""A throwaway speaking Alice: the real daemon, a made-up owner, no Signal."""

from __future__ import annotations

import asyncio
import json
import pathlib
import time
import types

from alice_speaking import _dispatch
from alice_speaking import daemon as daemon_module
from alice_speaking import signal_group
from alice_speaking.domain.principals import AddressBook, PrincipalChannel, PrincipalRecord
from alice_speaking.infra import signal_rpc
from alice_speaking.infra.signal_rpc import _parse_envelope
from alice_speaking.internal import BackgroundTaskCompleteEvent
from alice_speaking.pipeline import outbox as outbox_module
from alice_speaking.tools import messaging
from alice_speaking.transports.signal import SignalEvent
from core.config.model import from_mapping


OWNER = "+15555550101"
GUEST = "+15555550102"
GROUP = "Z3JvdXA="


class FakeSignal:
    account = "+15555550100"

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        # What was in each file at the moment it went out.
        self.files: list[tuple[str, str]] = []

    async def send(self, recipient, text, attachments=None):
        self.sent.append((recipient, text))
        for path in attachments or []:
            self.files.append((recipient, pathlib.Path(path).read_text()))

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
        self._ts = int(time.time() * 1000)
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
        monkeypatch.setattr(signal_group, "in_group_quiet_hours", lambda *_a: False)
        # Else whether a message goes out would depend on when the tests run.
        monkeypatch.setattr(outbox_module, "is_quiet_hours", lambda *_a, **_k: False)
        cfg.signal_groups = (GROUP,)
        self.outbox = tmp_path / "outbox"
        monkeypatch.setattr(messaging, "DEFAULT_OUTBOX_DIR", self.outbox)
        self.inbox = tmp_path / "signal-attachments"
        self.inbox.mkdir()
        monkeypatch.setattr(signal_rpc, "DEFAULT_ATTACHMENTS_DIR", self.inbox)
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

    async def message(
        self, text: str, *, sender=OWNER, name="Robin", group=False, files=(),
        filename="", quote="", routed=False,
    ) -> None:
        """``files``: names of files in ``self.inbox`` that came with it, all
        called ``filename`` by the sender. ``quote``: what the guest wrote
        that this replies to. ``routed``: go through the group policy, which
        may decide there is no turn."""
        self._ts += 1000
        data: dict = {"message": text, "timestamp": self._ts}
        if group:
            data["groupInfo"] = {"groupId": GROUP, "type": "DELIVER"}
        if files:
            data["attachments"] = [
                {"id": f, "contentType": "text/plain", "filename": filename} for f in files
            ]
        if quote:
            data["quote"] = {"id": 1, "authorNumber": GUEST, "text": quote}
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
        if routed:
            event = self.daemon.signal_transport._route_group_envelope(self.ctx, envelope)
            if event is None:
                return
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
