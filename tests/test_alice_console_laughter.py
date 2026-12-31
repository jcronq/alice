"""Fireside mode laughter: GPU laugh spans → per-line affect + "(laughs)" in
the transcript, laugh-masked prosody (a laugh is not "upset" / "pitch up,
aroused"), the soft laugh-kind read, and the decider / Speaking prompt text.
Synthetic signals + fake GPU backends only — no session audio."""
from __future__ import annotations

import importlib
import io
import json
import shutil
import subprocess
import sys
import wave
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")

_ROOT = Path(__file__).resolve().parents[1]
_CONSOLE_DIR = _ROOT / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    from fastapi.testclient import TestClient

    main = importlib.import_module("backend.main")
    voice = importlib.import_module("backend.voice")
    speaker = importlib.import_module("backend.speaker")
    diarize = importlib.import_module("backend.diarize")
    clips = importlib.import_module("backend.clips")
    vad = importlib.import_module("backend.vad")
    af = importlib.import_module("backend.affect")
    cz = importlib.import_module("backend.fireside")
    gpu = importlib.import_module("backend.gpu_voice")
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)

R = 16000
P = ["Jordan", "Kim"]


def sig(hz, secs):
    i = np.arange(int(R * secs))
    return (0.3 * np.sin(2 * np.pi * hz * i / R) * (1 + 0.3 * np.sin(2 * np.pi * 3 * i / R)) / 1.3).astype("float32")


def wav(x):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(R)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())
    return buf.getvalue()


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(voice, "VOICE_BACKEND", "fake")
    monkeypatch.setattr(voice, "_ENGINES", {"stt": voice.FakeSTT(), "tts": voice.FakeTTS()})
    monkeypatch.setenv("ALICE_CONSOLE_VOICE_CLIPS_DIR", str(tmp_path / "clips"))
    monkeypatch.setattr(clips, "CLIPS_DIR", tmp_path / "clips")
    monkeypatch.setattr(speaker, "SPEAKERS_FILE", tmp_path / "cfg" / "speakers.json")
    monkeypatch.setattr(speaker, "SCORES_LOG", tmp_path / "cfg" / "speaker-scores.jsonl")
    monkeypatch.setattr(speaker, "_EMB", {})
    monkeypatch.setattr(speaker, "_tokens", {})
    monkeypatch.setattr(vad, "_VAD", {})
    monkeypatch.setattr(diarize, "_D", {})
    monkeypatch.setenv("ALICE_CONSOLE_VOICE_FAKE_TEXT", "turn off the lights and the fan too please")
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    try:
        with TestClient(main.app) as c:
            yield c
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)


def say(client, x, mode="fireside"):
    return client.post("/api/voice/transcribe", files={"audio": ("v.wav", wav(x), "audio/wav")},
                       data={"meta": json.dumps({"mode": mode})}).json()


# speech 0-1.5 s, a gap (where Silero would cut a laugh) 1.5-2.5 s, speech 2.5-4 s
CLIP = np.concatenate([sig(220, 1.5), np.zeros(R, "float32"), sig(220, 1.5)])


# ─── vad: original ↔ trimmed timeline ────────────────────────────────────

def test_trim_map():
    kept = vad.kept_spans(len(CLIP), [(0.0, 1.5), (2.5, 4.0)])
    assert kept == [[0, int(1.8 * R)], [int(2.2 * R), 4 * R]]
    assert len(vad.trim(CLIP, [(0.0, 1.5), (2.5, 4.0)])) == sum(e - s for s, e in kept)
    assert vad.to_trimmed(1.0, kept) == 1.0
    assert vad.to_trimmed(2.0, kept) == 1.8       # in the cut-out: the join
    assert vad.to_trimmed(2.5, kept) == 2.1
    assert vad.to_trimmed(9.0, kept) == 3.6
    assert vad.to_trimmed(2.0, None) == 2.0


# ─── /transcribe in fireside mode ───────────────────────────────────────

def _fake_gpu(monkeypatch, laughs=None, laugh_exc=None):
    seen = {}

    def emotion(wav_b, segs, timeout=None, **kw):
        return [{"a": 0.7, "v": 0.2, "d": 0.5} for _ in segs]

    def laughter(wav_b, timeout=None, **kw):
        with wave.open(io.BytesIO(wav_b)) as w:
            seen["laugh_s"] = w.getnframes() / w.getframerate()
        if laugh_exc:
            raise laugh_exc
        return laughs or []

    monkeypatch.setattr(gpu, "configured", lambda: True)
    monkeypatch.setattr(gpu, "emotion", emotion)
    monkeypatch.setattr(gpu, "laughter", laughter)
    return seen


def test_laugh_in_the_cut_out_marks_transcript_and_affect(client, monkeypatch):
    seen = _fake_gpu(monkeypatch, [{"s": 1.9, "e": 2.1, "p": 0.5, "kind": {"belly": 0.4, "giggle": 0.1}}])
    j = say(client, CLIP)
    assert seen["laugh_s"] == pytest.approx(4.0, abs=0.05)   # the UNtrimmed clip went to the laugh model
    assert j["text"] == "turn off the lights and (laughs) the fan too please"
    (a,) = j["affect"]
    assert a["laugh"] == 0.5 and a["laugh_s"] == 0.2 and a["lk_belly"] == 0.4 and a["a"] == 0.7
    assert "clip_id" not in j        # still private


def test_soft_laugh_is_cue_only_and_laugh_model_down_keeps_the_rest(client, monkeypatch):
    _fake_gpu(monkeypatch, [{"s": 0.2, "e": 0.6, "p": 0.18, "kind": {}}])
    j = say(client, CLIP)
    assert "(laughs)" not in j["text"] and j["affect"][0]["laugh"] == 0.18
    _fake_gpu(monkeypatch, laugh_exc=gpu.GpuVoiceUnavailable("busy", busy=True))
    j = say(client, CLIP)
    assert "laugh" not in j["affect"][0] and j["affect"][0]["a"] == 0.7 and "(laughs)" not in j["text"]


def test_other_modes_never_look_for_laughter(client, monkeypatch):
    seen = _fake_gpu(monkeypatch, [{"s": 1.9, "e": 2.1, "p": 0.9, "kind": {}}])
    j = say(client, CLIP, mode="table")
    assert "affect" not in j and "(laughs)" not in j["text"] and not seen


def test_laugh_marks_and_line_assignment():
    assert voice._laugh_marks("a b c", [(0, 1)]) == "a (laughs) b c"
    assert voice._laugh_marks("a b c", [(0, 0), (0, 9)]) == "(laughs) a b c (laughs)"
    assert voice._laugh_marks("a b", [(0, 1), (0, 1)]) == "a (laughs) b"            # one per spot
    two = "Jordan: so I said fine\nKim: and then what"
    assert voice._laugh_marks(two, [(1, 0)], diarized=True) == "Jordan: so I said fine\nKim: (laughs) and then what"
    assert voice._laugh_marks("Note: x", [(0, 0)]) == "(laughs) Note: x"            # not diarized: no prefix
    spans = [(0.0, 2.0, 4), (2.2, 4.0, 3)]
    assert voice._nearest_span(2.5, 3.0, spans) == 1
    assert voice._nearest_span(2.05, 2.1, spans) == 0   # in the gap: the closer line
    assert voice._words_before(1.0, spans[0], [], 4.0) == 2


# ─── affect: a laugh is not distress ─────────────────────────────────────

def _hist(who, n=6, **v):
    return [{"speaker": who, "affect": dict(v)} for _ in range(n)]


def test_laugh_masks_pitch_arousal_valence():
    """Live 2026-12-20: a laugh read as "pitch +3.4 st, sounds upset" and as
    "pitch up, aroused". With the laugh detected neither shows up."""
    hist = _hist("Jordan", rms_db=-24, f0=115, a=0.45, v=0.5, words=8)
    raw = {"rms_db": -16, "f0": 140, "a": 0.66, "v": 0.3, "words": 7}
    s = af.summarize([{"speaker": "Jordan", "text": "oh come on that is so funny", "affect": raw}], hist, ["Jordan"])
    assert "pitch" in s["text"] and "upset" in s["text"] and s["flags"]["elevated"] == ["Jordan"]   # without
    lf = dict(raw, laugh=0.45, laugh_s=1.8, lk_belly=0.3)
    s = af.summarize([{"speaker": "Jordan", "text": "oh come on that is so funny", "affect": lf}], hist, ["Jordan"])
    assert s["text"] == "Jordan: laughed — sounds genuinely amused"
    assert s["flags"]["elevated"] == [] and s["flags"]["upset"] == [] and s["flags"]["laughed"] == ["Jordan"]


def test_laugh_rows_stay_out_of_the_baseline_and_need_none():
    hist = _hist("Jordan", rms_db=-24, f0=115) + _hist("Jordan", n=5, rms_db=-10, f0=200, laugh=0.6)
    b = af.baselines(hist, ["Jordan"])
    assert b["Jordan"]["rms_db"] == -24 and b["Jordan"]["f0"] == 115   # laughs don't drag it up
    # First laugh of a session, no baseline yet: still reported.
    s = af.summarize([{"speaker": "Kim", "text": "ha", "affect": {"laugh": 0.2, "laugh_s": 0.5}}], [], P)
    assert s["text"] == "Kim: maybe laughed briefly — could be polite"


@pytest.mark.parametrize("text, kinds, before, want", [
    ("I just felt so alone that whole year", {}, "", "while talking about something hard — maybe nervous"),
    ("oh great, typical", {}, "", "maybe wry or sarcastic"),
    ("whatever you say", {"lk_snicker": 0.4}, "", "maybe wry or sarcastic"),
    ("remember when the dog ate the cake", {"lk_chuckle": 0.3}, "", "sounds genuinely amused"),
    ("um I don't know", {}, "", "maybe nervous or awkward"),
    ("okay", {"lk_snicker": 0.48, "lk_chuckle": 0.39}, "", "laughed"),   # snicker not dominant: no guess
    ("okay", {"lk_chuckle": 0.3}, "", "briefly — could be polite"),
    ("okay", {}, "I felt humiliated at that party", "right after Kim said something hard — could land as dismissive"),
])
def test_laugh_kind_read(text, kinds, before, want):
    a = {"laugh": 0.4, "laugh_s": 0.8, **kinds}
    got = af.laugh_read(a, text, before, "Kim" if before else "")
    assert got.startswith("laughed") and want in got
    assert want != "laughed" or got == "laughed"
    assert af.laugh_read({**a, "laugh": 0.2}, text, before, "Kim" if before else "").startswith("maybe laughed")


def test_shared_laughter_is_connection_not_heat(monkeypatch):
    hist = _hist("Jordan", rms_db=-24, f0=115, a=0.45, v=0.5) + _hist("Kim", rms_db=-27, f0=210, a=0.45, v=0.5)
    lines = cz.clean_lines([
        {"speaker": "Jordan", "text": "you put salt in the coffee", "affect": {"rms_db": -14, "f0": 150, "a": 0.7, "v": 0.3}},
        {"speaker": "Kim", "text": "it was so silly", "affect": {"rms_db": -15, "f0": 260, "a": 0.72, "v": 0.3,
                                                                 "laugh": 0.5, "laugh_s": 2.0}},
        {"speaker": "Jordan", "text": "ha I know", "affect": {"rms_db": -13, "f0": 160, "a": 0.75, "v": 0.3,
                                                             "laugh": 0.4, "laugh_s": 1.2, "lk_belly": 0.2}},
    ])
    f = cz.features(lines, 0, P, hist)
    assert f["affect"]["flags"]["shared_laugh"] and f["acoustic"] == 0
    assert "they laughed together" in f["affect"]["text"]
    fake_calls = []

    async def fake(system, user, *, max_tokens, timeout):
        fake_calls.append((system, user))
        return '{"action": "hold"}'

    monkeypatch.setattr(cz._llm, "chat", fake)
    import asyncio
    r = asyncio.run(cz.decide(lines, names=P, history=hist))
    assert r["action"] == "hold" and "laughed" in r["affect"]
    # no cue fired: held without asking the model for more than whether somebody is in danger
    assert [system for system, _ in fake_calls] == [cz._danger.SYSTEM]
    assert "Laughter matters" in cz.DECIDE_SYSTEM and "can land as contempt" in cz.DECIDE_SYSTEM


def test_clean_affect_keeps_laugh_keys():
    assert cz.clean_lines([{"speaker": "J", "text": "x", "affect": {"laugh": "0.4", "lk_giggle": 0.2, "junk": 1}}])[0][
        "affect"] == {"laugh": 0.4, "lk_giggle": 0.2}


def test_warm_loads_both_models(monkeypatch):
    calls = []
    monkeypatch.setattr(gpu, "emotion", lambda w: calls.append("ser") or (_ for _ in ()).throw(
        gpu.GpuVoiceUnavailable("busy", busy=True)))
    monkeypatch.setattr(gpu, "laughter", lambda w: calls.append("laugh") or [])
    monkeypatch.setattr(cz, "_warm_state", {"running": True, "at": 1.0})
    cz._warm_emotion()
    assert calls == ["ser", "laugh"] and cz._warm_state["running"] is False   # one down doesn't stop the other


# ─── Speaking's fireside framing (chat-helpers.js, node) ─────────────────

SCRIPT = r"""
import * as ux from %(mod)s;
const P = ["Jordan", "Kim"];
const jordan = [{speaker: "Jordan", text: "I guess I just felt alone (laughs)", ms: 3000},
               {speaker: "Jordan", text: "anyway", ms: 800}];
const both = [...jordan, {speaker: "Kim", text: "I hear you", ms: 1000}];
const out = {
  group: ux.firesideMessage({action: "reflect", names: P, lines: both, sessionLines: both, mode: "group",
                             voice: "Jordan: laughed — maybe nervous"}),
  solo: ux.firesideMessage({action: "respond", names: ["Jordan"], lines: jordan, sessionLines: jordan, mode: "solo"}),
  openAuto: ux.firesideMessage({action: "open", names: P, mode: "auto"}),
  openGroup: ux.firesideMessage({action: "open", names: P, mode: "group"}),
  closeAutoOne: ux.firesideMessage({action: "closing", names: P, lines: jordan, sessionLines: jordan, mode: "auto"}),
  closeGroupOne: ux.firesideMessage({action: "closing", names: P, lines: jordan, sessionLines: jordan}),
  closeKimOnly: ux.firesideMessage({action: "closing", names: P, lines: [{speaker: "Kim", text: "hi"}],
                                     sessionLines: [{speaker: "Kim", text: "hi"}], mode: "group"}),
  closeBoth: ux.firesideMessage({action: "closing", names: P, lines: both, sessionLines: both, mode: "group"}),
  closeSolo: ux.firesideMessage({action: "closing", names: P, lines: both, sessionLines: both, mode: "solo"}),
  saveOne: ux.firesideMessage({action: "save", names: P, sessionLines: jordan, mode: "group"}),
  saveBoth: ux.firesideMessage({action: "save", names: P, sessionLines: both, mode: "group"}),
  heard: ux.firesideHeard([{speaker: "Kim?", text: "x"}, {speaker: "(overlapping)", text: "y"}], P),
};
process.stdout.write(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def msgs():
    if shutil.which("node") is None:
        pytest.skip("node not installed")
    mod = json.dumps((_ROOT / "web_components" / "alice_chat" / "src" / "chat-helpers.js").as_uri())
    r = subprocess.run(["node", "--input-type=module", "-e", SCRIPT % {"mod": mod}],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_prompt_treats_laughter_as_a_cue(msgs):
    for k in ("group", "solo"):
        assert "Laughter is an important cue" in msgs[k] and "never treat laughter as anger" in msgs[k]
    assert "(laughs)" in msgs["group"] and "Jordan: laughed — maybe nervous" in msgs["group"]


def test_open_does_not_assume_who_is_there_until_heard(msgs):
    o = msgs["openAuto"]
    assert "don't assume they're both here" in o and "without naming anyone" in o
    assert "Jordan and Kim" in o and "Speak to both of them by name" not in o and "never take sides" in o
    assert "Speak to both of them by name" in msgs["openGroup"]      # both were named as here


def test_closing_follows_who_was_actually_there(msgs):
    for k in ("closeAutoOne", "closeGroupOne"):
        assert "Fireside mode, 1:1: you're sitting with Jordan" in msgs[k], k
        assert "Close the talk" in msgs[k] and "each of them" not in msgs[k]
    assert "1:1: you're sitting with Kim" in msgs["closeKimOnly"]
    assert "Speak to both of them by name" in msgs["closeBoth"] and "each of them" in msgs["closeBoth"]
    assert "Fireside mode, 1:1" in msgs["closeSolo"]          # the talk switched to solo
    assert "1:1: you're sitting with Jordan" in msgs["saveOne"] and "Jordan explicitly asked" in msgs["saveOne"]
    assert "Jordan and Kim explicitly asked" in msgs["saveBoth"]
    assert msgs["heard"] == ["Kim"]
