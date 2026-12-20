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
            "conv-barge-in.png", "conv-held.png", "conv-phone-speaking.png"} <= shots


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
    if "Executable doesn't exist" in out or "playwright install" in out:
        pytest.skip("chromium not installed for playwright")
    assert r.returncode == 0, out[-4000:]
    shots = {p.name for p in tmp_path.glob("*.png")}
    assert {"audio-chat-desktop.png", "audio-chat-phone.png", "voice-config-desktop.png",
            "voice-config-phone.png", "voice-config-previewing.png", "voice-config-selected.png"} <= shots


SPEAKER_SCRIPT = SCRIPT.parent / "verify_speaker_id.py"


def test_speaker_id_in_browser(tmp_path):
    """Enroll via Config → Voice, chips, conversation-mode hold for an unknown voice."""
    pytest.importorskip("numpy")
    r = subprocess.run([sys.executable, str(SPEAKER_SCRIPT), "--out", str(tmp_path)],
                       capture_output=True, text=True, timeout=600)
    out = r.stdout + r.stderr
    if "Executable doesn't exist" in out or "playwright install" in out:
        pytest.skip("chromium not installed for playwright")
    assert r.returncode == 0, out[-4000:]
    shots = {p.name for p in tmp_path.glob("*.png")}
    assert {"speakers-enrolling.png", "speakers-enrolled.png", "chat-katie-ptt.png",
            "chat-stranger-ptt-phone.png", "chat-stranger-conv-held-phone.png",
            "speakers-both-phone.png"} <= shots


FOLLOWUP_SCRIPT = SCRIPT.parent / "verify_conv_followup.py"


def test_conversation_speech_while_thinking_is_never_lost(tmp_path):
    """Fake-mic burst during Thinking / STT upload / reply arrival → its own message."""
    r = subprocess.run([sys.executable, str(FOLLOWUP_SCRIPT), "--out", str(tmp_path)],
                       capture_output=True, text=True, timeout=1500)
    out = r.stdout + r.stderr
    if "Executable doesn't exist" in out or "playwright install" in out:
        pytest.skip("chromium not installed for playwright")
    assert r.returncode == 0, out[-4000:]


SESSION_SCRIPT = SCRIPT.parent / "verify_audio_session.py"


def test_ios_audio_session_never_blocks_capture(tmp_path):
    """Enrollment / PTT capture under a page left in 'playback' (iOS), silent-mic diagnostics."""
    r = subprocess.run([sys.executable, str(SESSION_SCRIPT), "--out", str(tmp_path)],
                       capture_output=True, text=True, timeout=300)
    out = r.stdout + r.stderr
    if "Executable doesn't exist" in out or "playwright install" in out:
        pytest.skip("chromium not installed for playwright")
    assert r.returncode == 0, out[-4000:]


ENDPOINT_SCRIPT = SCRIPT.parent / "verify_conv_endpointing.py"


def test_conversation_adaptive_end_of_turn_and_noise(tmp_path):
    """Filler pause merges; finished sentences don't wait; squeals never become messages."""
    pytest.importorskip("numpy")
    r = subprocess.run([sys.executable, str(ENDPOINT_SCRIPT), "--out", str(tmp_path)],
                       capture_output=True, text=True, timeout=900)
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
