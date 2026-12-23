"""The pinned pi, driven for real: the parts of it PiKernel depends on."""

from __future__ import annotations

import pathlib
import subprocess

import pytest

from core.events import CapturingEmitter
from core.kernel import KernelSpec
from kernels.pi.kernel import PiKernel

from tests.pi_fake_openai import FakeOpenAI, install, real_pi

needs_pi = pytest.mark.skipif(real_pi() is None, reason="needs pi 1.x")


async def _run(tmp_path: pathlib.Path, prompt: str = "go", **spec):
    cap = CapturingEmitter()
    result = await PiKernel(cap).run(
        prompt, KernelSpec(model="fake/m", cwd=tmp_path, max_seconds=60, **spec)
    )
    return result, cap


@needs_pi
@pytest.mark.asyncio
async def test_real_pi_resumes_and_compacts(tmp_path, monkeypatch) -> None:
    big = {"prompt_tokens": 95_000, "completion_tokens": 5}
    filler = "word " * 30_000
    script = [{"text": "first"}, {"text": "second", "usage": big}]
    with FakeOpenAI(script) as api:
        install(monkeypatch, tmp_path, api.url)
        one, _ = await _run(tmp_path, prompt="remember 1234 " + filler)
        two, _ = await _run(tmp_path, prompt="again " + filler, resume=one.session_id)
        assert two.session_id == one.session_id
        assert "remember 1234" in str(api.requests[1]["messages"])
        n = len(api.requests)
        api.script = [{"text": f"SUMMARY-{i}"} for i in range(4)]
        three, cap = await _run(tmp_path, prompt="and now?", resume=one.session_id)
        phases = [e for e in cap.events if e["event"] == "compaction"]
        assert phases or n < len(api.requests)
        assert not three.is_error and three.text
        # The summary of the conversation stays out of the event log.
        assert not any("SUMMARY" in str(e) for e in phases)


@needs_pi
@pytest.mark.asyncio
async def test_real_pi_takes_a_follow_up_mid_turn(tmp_path, monkeypatch) -> None:
    from kernels.pi.steer import PiSteerInbox

    delivered: list[str] = []
    inbox = PiSteerInbox(tmp_path / "steer", on_delivered=delivered.append).open()

    def during_the_tool(_body):
        inbox.push("e1", "actually make it blue")
        return {"tools": [("bash", {"command": "sleep 1.5"})]}

    with FakeOpenAI([during_the_tool, {"text": "blue it is"}]) as api:
        install(monkeypatch, tmp_path, api.url)
        kernel = PiKernel(CapturingEmitter())
        kernel.attach_steer(inbox)
        result = await kernel.run(
            "paint it red",
            KernelSpec(model="fake/m", cwd=tmp_path, max_seconds=60, allowed_tools=["Bash"]),
        )
        assert "actually make it blue" in str(api.requests[1]["messages"])
    assert result.text == "blue it is" and delivered == ["e1"]
    assert inbox.close() == []


@needs_pi
def test_pinned_version_matches_the_image() -> None:
    dockerfile = pathlib.Path(__file__).parents[1] / "sandbox" / "Dockerfile"
    out = subprocess.run([real_pi(), "--version"], capture_output=True, text=True)
    version = (out.stdout + out.stderr).strip()
    assert f"@earendil-works/pi-coding-agent@{version}" in dockerfile.read_text()


@needs_pi
@pytest.mark.asyncio
async def test_real_pi_reads_the_manual_and_skills(tmp_path, monkeypatch) -> None:
    """Newer pi asks whether to trust a project; nobody is there to answer,
    and an unread CLAUDE.md would be an Alice without her instructions."""
    (tmp_path / "CLAUDE.md").write_text("MANUAL-MARKER")
    skill = tmp_path / ".claude" / "skills" / "log-meal"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: log-meal\ndescription: SKILL-MARKER\n---\nbody\n")
    with FakeOpenAI([{"text": "ok"}]) as api:
        install(monkeypatch, tmp_path, api.url)
        await _run(tmp_path, allowed_tools=["Read"])
        sent = str(api.requests[0]["messages"])
    assert "MANUAL-MARKER" in sent and "SKILL-MARKER" in sent
