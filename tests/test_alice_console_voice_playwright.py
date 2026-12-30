"""Browser pass for console voice mode (fake STT/TTS, fake mic, local only).

Wraps ``apps/alice-console/scripts/verify_voice.py``. Skips when
playwright/chromium or the console's deps are missing.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("playwright.async_api")
pytest.importorskip("ruamel.yaml")
pytest.importorskip("uvicorn")

SCRIPT = Path(__file__).resolve().parents[1] / "apps/alice-console/scripts/verify_voice.py"


def test_voice_mode_in_browser(tmp_path):
    r = subprocess.run([sys.executable, str(SCRIPT), "--out", str(tmp_path)],
                       capture_output=True, text=True, timeout=300)
    out = r.stdout + r.stderr
    if "Executable doesn't exist" in out or "playwright install" in out:
        pytest.skip("chromium not installed for playwright")
    assert r.returncode == 0, out[-4000:]
    shots = {p.name for p in tmp_path.glob("*.png")}
    assert {"voice-recording.png", "voice-speaking.png", "voice-desktop.png", "voice-phone.png"} <= shots


CONV_SCRIPT = SCRIPT.parent / "verify_voice_conversation.py"


def test_conversation_mode_in_browser(tmp_path):
    """Hands-free mode: fake mic WAV, fake streaming Alice, fake STT/TTS."""
    r = subprocess.run([sys.executable, str(CONV_SCRIPT), "--out", str(tmp_path)],
                       capture_output=True, text=True, timeout=400)
    out = r.stdout + r.stderr
    if "Executable doesn't exist" in out or "playwright install" in out:
        pytest.skip("chromium not installed for playwright")
    assert r.returncode == 0, out[-4000:]
    shots = {p.name for p in tmp_path.glob("*.png")}
    assert {"conv-listening.png", "conv-hearing.png", "conv-thinking.png", "conv-speaking.png",
            "conv-barge-in.png", "conv-garbage-sent.png", "conv-phone-speaking.png"} <= shots


READ_SCRIPT = SCRIPT.parent / "verify_read_aloud.py"


def test_read_aloud_in_browser(tmp_path):
    """Message menu → Read aloud (desktop right-click + phone touch-and-hold)."""
    r = subprocess.run([sys.executable, str(READ_SCRIPT), "--out", str(tmp_path)],
                       capture_output=True, text=True, timeout=300)
    out = r.stdout + r.stderr
    if "Executable doesn't exist" in out or "playwright install" in out:
        pytest.skip("chromium not installed for playwright")
    assert r.returncode == 0, out[-4000:]
    shots = {p.name for p in tmp_path.glob("*.png")}
    assert {"read-menu-desktop.png", "read-playing-desktop.png", "read-menu-phone.png",
            "read-playing-phone.png", "read-menu-voice-only.png"} <= shots


PICKER_SCRIPT = SCRIPT.parent / "verify_voice_picker.py"


def test_audio_attachments_and_voice_picker_in_browser(tmp_path):
    """Inline <audio> in chat bubbles + Config → Voice (preview, use, persist)."""
    r = subprocess.run([sys.executable, str(PICKER_SCRIPT), "--out", str(tmp_path)],
                       capture_output=True, text=True, timeout=400)
    out = r.stdout + r.stderr
    # It says so itself when only Safari's engine is missing, and goes on.
    if r.returncode and ("Executable doesn't exist" in out or "playwright install" in out):
        pytest.skip("chromium not installed for playwright")
    assert r.returncode == 0, out[-4000:]
    shots = {p.name for p in tmp_path.glob("*.png")}
    assert {"audio-chat-desktop.png", "audio-chat-phone.png", "voice-config-desktop.png",
            "voice-config-phone.png", "voice-config-previewing.png", "voice-config-selected.png"} <= shots


SPEAKER_SCRIPT = SCRIPT.parent / "verify_speaker_id.py"


def test_speaker_id_in_browser(tmp_path):
    """Enroll via Config → Voice, chips, an unknown voice in conversation mode is sent tagged."""
    pytest.importorskip("numpy")
    r = subprocess.run([sys.executable, str(SPEAKER_SCRIPT), "--out", str(tmp_path)],
                       capture_output=True, text=True, timeout=600)
    out = r.stdout + r.stderr
    if "Executable doesn't exist" in out or "playwright install" in out:
        pytest.skip("chromium not installed for playwright")
    assert r.returncode == 0, out[-4000:]
    shots = {p.name for p in tmp_path.glob("*.png")}
    assert {"speakers-enrolling.png", "speakers-enrolled.png", "chat-katie-ptt.png",
            "chat-stranger-ptt-phone.png", "chat-stranger-conv-sent-phone.png",
            "speakers-both-phone.png"} <= shots


TURN_SCRIPT = SCRIPT.parent / "verify_turn_taking.py"


# Spoken conversations in real time, 25 s each and nearly all of it waiting: eight at a
# time, each with a console and a browser of its own.
TURN_RUNS = [
    "pause_merge", "unfinished", "capture_order", "adds", "adds-iphone", "short_sent", "unknown_sent",
    "inherit", "status_quiet", "barge_user", "barge_user-iphone", "barge_noise", "barge_noise-iphone",
    "clatter", "noise_thinking", "echo_quiet", "echo_quiet-iphone", "squeal_gap", "live_draft",
    "reply_before_rest", "reply_before_rest-iphone", "baby_cry", "baby_cry-iphone", "still", "still_over", "end_undo",
]


def test_no_turn_taking_run_is_left_out():
    r = subprocess.run([sys.executable, str(TURN_SCRIPT), "--list"], capture_output=True, text=True, timeout=60)
    assert r.stdout.split() == TURN_RUNS, r.stderr[-2000:]


@pytest.mark.parametrize("runs", [TURN_RUNS[i::3] for i in range(3)], ids=" ".join)
def test_conversation_turn_taking_in_browser(tmp_path, runs):
    """Adaptive end of turn, capture order, what he adds while she thinks, never-held clips,
    speaker inheritance, status posts silent, barge-in (user vs echo), End + Undo."""
    pytest.importorskip("numpy")
    jobs = {run: subprocess.Popen([sys.executable, str(TURN_SCRIPT), "--out", str(tmp_path), "--cases", run],
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) for run in runs}
    try:
        said = {run: job.communicate(timeout=200)[0] for run, job in jobs.items()}
    finally:
        for job in jobs.values():
            job.kill()
    out = "\n".join(said.values())
    if "Executable doesn't exist" in out or "playwright install" in out:
        pytest.skip("chromium not installed for playwright")
    assert all(job.returncode == 0 for job in jobs.values()), "\n".join(
        f"{run}: {said[run][-3000:]}" for run, job in jobs.items() if job.returncode)


SESSION_SCRIPT = SCRIPT.parent / "verify_audio_session.py"


def test_ios_audio_session_never_blocks_capture(tmp_path):
    """Enrollment / PTT capture under a page left in 'playback' (iOS), silent-mic diagnostics."""
    r = subprocess.run([sys.executable, str(SESSION_SCRIPT), "--out", str(tmp_path)],
                       capture_output=True, text=True, timeout=300)
    out = r.stdout + r.stderr
    if "Executable doesn't exist" in out or "playwright install" in out:
        pytest.skip("chromium not installed for playwright")
    assert r.returncode == 0, out[-4000:]


REPLY_SCRIPT = SCRIPT.parent / "verify_reply.py"


def test_reply_in_browser(tmp_path):
    """Message menu → Reply strip → send carries reply_to + quote; swipe right on touch."""
    r = subprocess.run([sys.executable, str(REPLY_SCRIPT), "--out", str(tmp_path)],
                       capture_output=True, text=True, timeout=300)
    out = r.stdout + r.stderr
    if "Executable doesn't exist" in out or "playwright install" in out:
        pytest.skip("chromium not installed for playwright")
    assert r.returncode == 0, out[-4000:]


LISTENING_SCRIPT = SCRIPT.parent / "verify_listening_sounds.py"


def test_listening_sounds_in_browser(tmp_path):
    """Off: nothing loaded. On: sounds, and the very same messages. Another voice: no more of them."""
    r = subprocess.run([sys.executable, str(LISTENING_SCRIPT), "--out", str(tmp_path)],
                       capture_output=True, text=True, timeout=300)
    out = r.stdout + r.stderr
    if "Executable doesn't exist" in out or "playwright install" in out:
        pytest.skip("chromium not installed for playwright")
    assert r.returncode == 0, out[-4000:]


LINE_SCRIPT = SCRIPT.parent / "verify_conversation_line.py"


@pytest.mark.parametrize("part", ["off", "on", "buttons"])
def test_the_page_as_a_line_in_browser(tmp_path, part):
    """The conversation on the server: switched off nothing changes, switched on the page only carries sound."""
    r = subprocess.run([sys.executable, str(LINE_SCRIPT), "--out", str(tmp_path), "--only", part],
                       capture_output=True, text=True, timeout=300)
    out = r.stdout + r.stderr
    if "Executable doesn't exist" in out or "playwright install" in out:
        pytest.skip("chromium not installed for playwright")
    assert r.returncode == 0, out[-4000:]
