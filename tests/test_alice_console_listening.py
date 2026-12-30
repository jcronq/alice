"""Listening sounds (backend/listening.py): off unless voice.json names the person who is
signed in, and only the console's conversation mode knows of them."""
from __future__ import annotations

import importlib
import json
import os
import re
import subprocess
import sys
import wave
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "apps" / "alice-console"))

try:
    voice = importlib.import_module("backend.voice")
    listening = importlib.import_module("backend.listening")
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)

MADE = json.loads((listening.FOLDER / "sounds.json").read_text())


@pytest.fixture
def get(tmp_path, monkeypatch):
    monkeypatch.setattr(voice, "SETTINGS_FILE", tmp_path / "voice.json")
    monkeypatch.setattr(voice, "_current_voice", None)
    monkeypatch.setattr(voice, "_lang_cache", None)

    def ask(settings=None, person="jason", path="?mode=conversation"):
        if settings is not None:
            voice.SETTINGS_FILE.write_text(settings if isinstance(settings, str) else json.dumps(settings))
        monkeypatch.setattr(voice, "_current_voice", None)
        monkeypatch.setattr(voice, "_lang_cache", None)
        app = FastAPI()
        app.include_router(listening.build_router(
            lambda: {"p": person}, lambda url: _ROOT / "web_components/alice_chat/src" / url.rsplit("/", 1)[1], lambda p: "v1"))
        return TestClient(app).get("/api/voice/listening" + path)

    return ask


ON = {"tts_voice": MADE["voice"], "listening_sounds": {"for": ["jason"]}}


def test_on_for_him_alone(get):
    r = get(ON).json()
    assert r["people"] == ["jason"] and r["module"] == "/shared/alice-chat/listening-sounds.js?v=v1"
    assert {s["id"] for s in r["sounds"]} == set(listening.USED) and {s["kind"] for s in r["sounds"]} == {"mm-hm", "mm"}
    assert get(ON, "katie").json() == {} and get(ON, "").json() == {}


@pytest.mark.parametrize("settings", [
    None, "not json", [], {}, {"tts_voice": MADE["voice"]},
    {**ON, "listening_sounds": True}, {**ON, "listening_sounds": {"for": "jason"}}, {**ON, "listening_sounds": {"for": []}},
    {**ON, "tts_voice": "bf_emma"}, {**ON, "stt_lang": "de"},
])
def test_off_otherwise(get, settings):
    assert get(settings).json() == {}


@pytest.mark.parametrize("mode", ["fireside", "table", "transcript", "call", "text", "", "Conversation", "a-new-one"])
def test_only_modes_on_the_list(get, mode):
    assert listening.MODES == ("conversation",)
    assert get(ON, path=f"?mode={mode}").json() == {}
    assert get(ON, path="").json() == {}


def test_rejected_sounds_stay_out(get):
    r = get({**ON, "listening_sounds": {"for": ["jason"], "without": ["mm-2", "mm-7"]}}).json()
    assert not {"mm-2", "mm-7"} & {s["id"] for s in r["sounds"]} and len(r["sounds"]) == len(listening.USED) - 2


def test_the_script_can_leave_some_out(get, tmp_path):
    """The real script, with an ``ssh`` that runs its commands here, in an empty home."""
    ssh, settings = tmp_path / "bin/ssh", tmp_path / ".config/alice-console/voice.json"
    ssh.parent.mkdir()
    ssh.write_text('#!/bin/sh\nshift\nexec "$@"\n')
    ssh.chmod(0o755)
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps(ON))
    out = [i for i in listening.USED if i.startswith("mm-hm")]
    r = subprocess.run([_ROOT / "apps/alice-console/scripts/listening-sounds.sh", "aimax1", "without", *out],
                       env={"HOME": str(tmp_path), "PATH": f"{ssh.parent}:{os.environ['PATH']}"}, capture_output=True, text=True)
    assert r.returncode == 0 and f"left out: {', '.join(out)}" in r.stdout, r.stdout + r.stderr
    assert {s["kind"] for s in get(json.loads(settings.read_text())).json()["sounds"]} == {"mm"}


def test_the_files(get):
    for s in MADE["sounds"]:
        r = get(ON, path=f"/{s['id']}.wav")
        assert r.status_code == 200 and r.headers["content-type"] == "audio/wav"
        with wave.open(str(listening.FOLDER / f"{s['id']}.wav")) as w:
            assert abs(w.getnframes() / w.getframerate() * 1000 - s["ms"]) <= 1 and s["ms"] <= 650
    assert get(ON, path="/nothing.wav").status_code == 404
    assert get(ON, path="/..%2Fstt-selftest.wav").status_code == 404
    assert len(set(listening.USED)) == len(listening.USED) >= 4      # fewer, and the same one is back all the time


def test_only_what_is_used_is_sent(get, tmp_path, monkeypatch):
    """The others are kept, not played. And one that is used may have no file."""
    assert set(listening.USED) < {s["id"] for s in MADE["sounds"]}
    monkeypatch.setattr(listening, "FOLDER", tmp_path)
    some = [s for s in MADE["sounds"] if s["kind"] != "mm-hm"]
    (tmp_path / "sounds.json").write_text(json.dumps({**MADE, "sounds": some}))
    for s in some:
        (tmp_path / f"{s['id']}.wav").touch()
    assert {s["kind"] for s in get(ON).json()["sounds"]} == {"mm"}
    (tmp_path / "sounds.json").write_text(json.dumps({**MADE, "sounds": []}))
    assert get(ON).json() == {}


def test_as_loud_as_her_speech(monkeypatch):
    """-20.9 dB is a sentence of hers (SPOKEN in the make script); a breath stays well under it. And no
    file begins or ends with a jump, which would click."""
    np = pytest.importorskip("numpy")
    monkeypatch.syspath_prepend(str(_ROOT / "apps/alice-console/scripts"))
    make = importlib.import_module("make_listening_sounds")
    for s in MADE["sounds"]:
        with wave.open(str(listening.FOLDER / f"{s['id']}.wav")) as w:
            x = np.frombuffer(w.readframes(w.getnframes()), "<i2") / 32768
        want = -20.9 + make.LEVEL_DB + (make.BREATH_DB if s["kind"] == "breath" else 0)
        assert abs(make.level(x) - want) < .3 and np.abs(x).max() < .96, s["id"]
        assert np.abs(x[:24]).max() < .005 and np.abs(x[-24:]).max() < .005, s["id"]


def test_an_oh_has_open_lips(monkeypatch):
    """The first "oh-4" and later were "mm" to the person they are for. The limits are for recordings;
    her own "oh" (corpus "kokoro") are darker, and he kept them."""
    own = {s["id"] for s in json.loads((listening.FOLDER / "sources.json").read_text())["sounds"] if s["corpus"] == "kokoro"}
    np = pytest.importorskip("numpy")
    monkeypatch.syspath_prepend(str(_ROOT / "apps/alice-console/scripts"))
    make = importlib.import_module("make_listening_sounds")
    for s in MADE["sounds"]:
        if s["kind"] == "breath":
            continue
        with wave.open(str(listening.FOLDER / f"{s['id']}.wav")) as w:
            x = np.frombuffer(w.readframes(w.getnframes()), "<i2") / 32768
        oh = s["kind"].split(".")[0] == "oh"
        if s["id"] not in own:
            assert make.is_open(x) == oh, (s["id"], make.lips(x))
        if oh:      # the same with the mouth shut: what is over 400 Hz, 20 dB down
            f = np.fft.rfft(x)
            f[np.fft.rfftfreq(len(x), 1 / make.RATE) > 400] /= 10
            assert not make.is_open(np.fft.irfft(f, len(x))), s["id"]


def test_table_and_fireside_mode_have_none():
    """In the browser the one place that makes them is conversation mode's."""
    js = (_ROOT / "web_components/alice_chat/src/alice-chat.js").read_text()
    makers = re.findall(r"^  (?:async )?(_\w+)\([^\n]*\{$|(new ListeningSounds)", js, re.M)
    at = [i for i, m in enumerate(makers) if m[1]]
    assert len(at) == 1 and makers[at[0] - 1][0] == "_convSounds"
    assert js.count("this._convSounds(") == js.count('this._convSounds(c, "conversation");') == 1
    assert listening.MODES == ("conversation",)


def test_every_sound_names_an_open_recording_or_her_own_words():
    src = json.loads((listening.FOLDER / "sources.json").read_text())
    assert [s["id"] for s in src["sounds"]] == [s["id"] for s in MADE["sounds"]]
    assert {p.stem for p in listening.FOLDER.glob("*.wav")} == {s["id"] for s in MADE["sounds"]}
    for s in src["sounds"]:
        assert s["says"] and s["speed"] if s["corpus"] == "kokoro" else s["clip"] and s["end"] > s["start"] >= 0
        assert src["licences"][s["corpus"]]["licence"] in ("CC BY 4.0", "public domain", "Apache 2.0")
    assert set(src["licences"]) == {s["corpus"] for s in src["sounds"]}
