"""Streaming partial STT for conversation mode (backend/stream_stt.py,
WS /api/voice/stream). Fake engines only: FakeSTT.words_of makes one word
per 300 ms of sound, FakeVAD rejects a squeal (spectral centroid > 2.5 kHz),
so "a scream yields no words" is checked without a model."""
from __future__ import annotations

import importlib
import json
import math
import struct
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

np = pytest.importorskip("numpy")

_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))

try:
    main = importlib.import_module("backend.main")
    voice = importlib.import_module("backend.voice")
    vad = importlib.import_module("backend.vad")
    stream = importlib.import_module("backend.stream_stt")
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)

RATE = 16000


def tone(hz, secs, amp=0.3):
    t = np.arange(int(secs * RATE)) / RATE
    return (amp * np.sin(2 * math.pi * hz * t)).astype("float32")


def silence(secs):
    return np.zeros(int(secs * RATE), dtype="float32")


def pcm16(x) -> bytes:
    return struct.pack(f"<{len(x)}h", *[int(max(-1, min(1, v)) * 32767) for v in x])


class CountingSTT(voice.FakeSTT):
    def __init__(self):
        self.calls = 0

    def words_of(self, x):
        self.calls += 1
        return super().words_of(x)


def session(stt=None):
    return stream.StreamSession("s1", stt or CountingSTT(), vad.FakeVAD())


def test_speech_gives_words_timed_on_the_stream():
    s = session()
    s.add_float(np.concatenate([silence(0.5), tone(300, 1.2), silence(1.0)]))
    out = s.partial()
    assert out["type"] == "partial" and out["id"] == "s1" and out["seq"] == 1
    assert out["words"], out
    starts = [w[1] for w in out["words"]]
    ends = [w[2] for w in out["words"]]
    assert min(starts) >= 0.4 and max(ends) <= 1.8   # inside the tone, not the silence
    assert out["audio_ms"] == 2700


def test_scream_and_silence_give_no_words_and_skip_the_model():
    stt = CountingSTT()
    s = session(stt)
    s.add_float(np.concatenate([tone(3200, 2.0), silence(1.0)]))   # a squeal: Silero (fake) says no speech
    out = s.partial()
    assert out["words"] == [] and out["text"] == "" and stt.calls == 0
    s2 = session(stt)
    s2.add_float(silence(2.0))
    assert s2.partial()["words"] == [] and stt.calls == 0


def test_scream_after_speech_adds_no_words():
    s = session()
    s.add_float(np.concatenate([tone(300, 1.2), silence(0.3)]))
    first = s.partial()["words"]
    s.add_float(tone(3200, 3.0))                  # the baby, after he stopped
    after = s.partial()["words"]
    assert after == first


def test_cadence_due_every_step_and_never_while_busy():
    s = session()
    s.add_float(silence(stream.PARTIAL_STEP_S - 0.05))
    assert not s.due()
    s.add_float(silence(0.1))
    assert s.due()
    s.busy = True
    assert not s.due()
    s.busy = False
    s.partial()
    assert not s.due()


def test_rolling_window_keeps_words_before_it():
    s = session()
    s.add_float(np.concatenate([tone(300, 1.5), silence(0.5)]))
    early = s.partial()["words"]
    assert early
    s.add_float(np.concatenate([silence(stream.WINDOW_S + 1), tone(300, 1.0)]))
    out = s.partial()
    assert out["words"][: len(early)] == early          # kept from the earlier partial
    assert out["words"][-1][1] > stream.WINDOW_S        # and the new word, on the stream clock
    assert len(out["text"].split()) == len(out["words"])


class ScriptedSTT:
    """Returns the next scripted word list (times on the array it's given)."""
    def __init__(self, passes):
        self.passes = list(passes)
        self.lens = []

    def words_of(self, x):
        self.lens.append(len(x) / RATE)
        ws = self.passes.pop(0) if self.passes else []
        return " ".join(w for w, _, _ in ws), ws


def feed(s, x):
    """Feed ``x`` the way the socket does: one pass per PARTIAL_STEP_S."""
    step = int(stream.PARTIAL_STEP_S * RATE)
    outs = []
    for i in range(0, len(x), step):
        s.add_float(x[i:i + step])
        if s.due():
            outs.append(s.partial())
    return outs


def test_a_word_commits_only_when_two_passes_agree():
    s = stream.StreamSession("s1", ScriptedSTT([
        [("turn", 0.1, 0.3)],
        [("turn", 0.1, 0.3), ("of", 0.35, 0.5)],
        [("turn", 0.1, 0.3), ("off", 0.35, 0.6)],
        [("turn", 0.1, 0.3), ("off", 0.35, 0.6)],
    ]), None)
    out = feed(s, tone(300, 1.6))
    assert [o["stable"] for o in out] == [0, 1, 1, 2]
    assert [o["text"] for o in out] == ["turn", "turn of", "turn off", "turn off"]
    assert out[-1]["words"] == [["turn", 0.1, 0.3], ["off", 0.35, 0.6]]


def test_a_pause_commits_at_once_what_was_heard():
    s = stream.StreamSession("s1", ScriptedSTT([[("turn", 0.1, 0.3), ("it", 0.35, 0.5)],
                                                [("turn", 0.1, 0.3), ("it", 0.35, 0.5), ("off.", 0.55, 0.7)]]), None)
    s.add_float(tone(300, 0.6))
    assert s.due() and s.partial()["stable"] == 0
    s.add_float(silence(0.3))
    assert not s.due()
    s.settle = True
    assert s.due()
    o = s.partial()
    assert (o["text"], o["stable"], o["stable_ms"], o["settled"]) == ("turn it off.", 3, 900, True) and not s.due()
    # Too little new sound for the recogniser: then what the last pass heard counts.
    s = stream.StreamSession("s1", CountingSTT(), vad.FakeVAD())
    s.add_float(tone(300, 0.7))
    heard = s.partial()
    s.words, s.tail, s.committed = [*s.tail], [("it.", 0.68, 0.7)], [("that", 0.1, 0.65)]
    s.add_float(silence(0.3))
    s.settle = True
    assert heard["stable"] == 0 and s.partial()["text"] == "that it."


def test_a_word_heard_once_more_is_not_a_new_word():
    """With silence after it, the last word is timed a little later than before."""
    def text(*passes):
        s = stream.StreamSession("s1", ScriptedSTT(passes), None)
        return feed(s, tone(300, 0.4 * len(passes)))[-1]["text"]

    a, b = ("again", 0.1, 0.5), ("today.", 0.6, 0.8)
    assert text([a], [a, b], [a, b], [a, ("today.", 0.8, 1.1)], [a, ("today.", 0.8, 1.1)]) == "again today."
    assert text([a], [a, b], [a, b], [a, b, ("today.", 0.85, 1.1)], [a, b, ("today.", 0.85, 1.1)]) == "again today. today."
    assert text([a], [a, b], [a, b], [("today.", 1.2, 1.5)], [("today.", 1.2, 1.5)]) == "again today. today."


def test_a_flickering_noise_word_is_never_committed():
    s = stream.StreamSession("s1", ScriptedSTT([[("yeah", 0.1, 0.3)], [], [("mm", 0.5, 0.7)], []]), None)
    out = feed(s, tone(300, 1.6))
    assert all(o["stable"] == 0 for o in out)
    assert out[-1]["words"] == []


def test_noise_for_10s_after_speech_commits_no_new_words_and_barely_runs_the_model():
    """Required: 10 s of noise (a squeal + hiss, FakeVAD: not speech) after
    his words. The committed words never change and no new word appears."""
    stt = CountingSTT()
    s = session(stt)
    out = feed(s, np.concatenate([tone(300, 1.5), silence(0.4)]))
    out += feed(s, silence(0.8))
    before = out[-1]["words"][: out[-1]["stable"]]
    calls = stt.calls
    rng = np.random.default_rng(0)
    noise = np.concatenate([tone(3200, 5.0), (0.02 * rng.standard_normal(int(5.0 * RATE))).astype("float32")])
    after = feed(s, noise)
    assert len(after) >= 24
    assert all(o["words"][: o["stable"]] == before and o["stable"] == len(before) for o in after)
    assert all(o["words"] == before for o in after[2:])
    assert stt.calls - calls <= 2                     # no speech after the committed words: no model run


def test_each_pass_only_sees_the_uncommitted_tail():
    """CPU bound: in a 30 s turn every pass costs about the same (the tail +
    CONTEXT_S), never the whole utterance or the full rolling window."""
    stt = CountingSTT()
    s = session(stt)
    talk = np.concatenate([np.concatenate([tone(300, 0.9), silence(0.15)]) for _ in range(29)])
    out = feed(s, talk)
    assert len(out) > 60 and out[-1]["stable"] > 40
    longest = max(o["model_s"] for o in out)
    assert longest <= stream.CONTEXT_S + stream.STABLE_FORCE_S + 2 * stream.PARTIAL_STEP_S + 0.5, longest
    assert sum(o["model_s"] for o in out) / len(out) < 3.5


def test_stats_for_the_clip_log():
    s = session()
    s.add_float(np.concatenate([tone(300, 1.2), silence(0.5)]))
    s.partial()
    st = s.stats()
    assert st["partials"] == 1 and st["last_word_ms"] > 0 and "partial_ms" in st


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(voice, "VOICE_BACKEND", "fake")
    monkeypatch.setattr(voice, "_ENGINES", {"stt": voice.FakeSTT(), "tts": voice.FakeTTS()})
    monkeypatch.setattr(vad, "_VAD", {})
    monkeypatch.setattr(stream, "PARTIAL_STEP_S", 0.4)
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    try:
        with TestClient(main.app) as c:
            yield c
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)


def test_looks_in_between_commit_nothing():
    s = stream.StreamSession("a", voice.FakeSTT(), vad.FakeVAD())
    s.eager = True
    s.add(pcm16(tone(300, 0.62)))
    assert s.due() and s.partial()["stable"] == 0               # a pass
    s.add(pcm16(tone(300, 0.05)))
    assert not s.due()
    s.add(pcm16(tone(300, 0.28)))
    before = (list(s.committed), s.tail, s.partial_n)
    assert s.due()
    look = s.partial()
    assert len(look["words"]) > len(before[1]) and look["stable"] == 0 and (s.committed, s.tail, s.partial_n) == before
    s.add(pcm16(tone(300, 0.2)))
    assert s.partial()["stable"] > 0                            # the next pass is on time
    s.add(pcm16(tone(300, 1.2)))
    s.partial()
    s.add(pcm16(tone(300, 0.2)))
    assert not s.due()                                          # only in the first moments


def _recv_until(ws, kind):
    seen = []
    while True:
        m = json.loads(ws.receive_text())
        seen.append(m)
        if m["type"] in (kind, "error"):
            return m, seen


def test_ws_stream_partials_then_final_pass(client):
    with client.websocket_connect("/api/voice/stream") as ws:
        ws.send_text(json.dumps({"type": "start", "id": "a"}))
        audio = np.concatenate([silence(0.3), tone(300, 1.5), silence(0.6)])
        for i in range(0, len(audio), 1600):            # 100 ms frames
            ws.send_bytes(pcm16(audio[i:i + 1600]))
        p, _ = _recv_until(ws, "partial")
        assert p["id"] == "a" and p["seq"] >= 1
        ws.send_text(json.dumps({"type": "final", "id": "a", "meta": {"mode": "conv", "cut": "words"}}))
        f, seen = _recv_until(ws, "final")
        assert f["type"] == "final" and f["id"] == "a"
        r = f["result"]
        # the /transcribe pipeline's own shape: text, ms, speech_s
        assert r["text"] == "hello alice this is a voice test" and "ms" in r and "speech_s" in r
        assert any(m["type"] == "partial" and m["words"] for m in seen + [p])


def test_ws_says_first_what_stops_her(client, monkeypatch, tmp_path):
    monkeypatch.setattr(voice, "SETTINGS_FILE", tmp_path / "voice.json")
    for saved, is_ in ((None, "word"), ('{"interrupt": "voice"}', "voice"), ("{broken", "word")):
        if saved:
            voice.SETTINGS_FILE.write_text(saved)
        with client.websocket_connect("/api/voice/stream") as ws:
            assert json.loads(ws.receive_text()) == {"type": "settings", "interrupt": is_, "quiet_min": 480}


def test_ws_scream_only_stream_has_no_words_and_final_is_noise(client):
    with client.websocket_connect("/api/voice/stream") as ws:
        ws.send_text(json.dumps({"type": "start", "id": "b"}))
        audio = tone(3200, 2.0)
        for i in range(0, len(audio), 1600):
            ws.send_bytes(pcm16(audio[i:i + 1600]))
        p, _ = _recv_until(ws, "partial")
        assert p["words"] == []
        ws.send_text(json.dumps({"type": "final", "id": "b"}))
        f, _ = _recv_until(ws, "final")
        assert f["result"].get("noise") is True and f["result"]["text"] == ""


def test_ws_cancelled_stream_sends_nothing_more(client):
    with client.websocket_connect("/api/voice/stream") as ws:
        ws.send_text(json.dumps({"type": "start", "id": "c"}))
        ws.send_text(json.dumps({"type": "cancel", "id": "c"}))
        ws.send_bytes(pcm16(tone(300, 1.0)))            # no stream open: ignored
        ws.send_text(json.dumps({"type": "start", "id": "d"}))
        ws.send_bytes(pcm16(np.concatenate([tone(300, 1.0), silence(0.2)])))
        p, _ = _recv_until(ws, "partial")
        assert p["id"] == "d"


def test_ws_refused_without_session(monkeypatch):
    monkeypatch.setattr(voice, "VOICE_BACKEND", "fake")
    with TestClient(main.app) as c:
        with pytest.raises(Exception):
            with c.websocket_connect("/api/voice/stream") as ws:
                ws.receive_text()


def test_ws_refused_cross_origin(client):
    with pytest.raises(Exception):
        with client.websocket_connect("/api/voice/stream", headers={"origin": "https://evil.example"}) as ws:
            ws.receive_text()


def test_engines_stream_words_on_the_array_timeline(monkeypatch):
    """Parakeet's words_of: padded like a clip, timestamps back on the array's clock."""
    seen = {}

    class R:
        text = "turn it off"
        tokens = [" turn", " it", " off"]
        timestamps = [0.6, 0.9, 1.1]
        end_timestamps = [0.85, 1.0, 1.4]

    class TS:
        def recognize(self, x, sample_rate):
            seen["n"] = len(x)
            return R()

    class M:
        def with_timestamps(self):
            return TS()

    p = voice.ParakeetSTT()
    monkeypatch.setattr(p, "_load", lambda: M())
    text, words = p.words_of(tone(300, 1.0))
    assert text == "turn it off"
    assert seen["n"] == int(1.0 * RATE) + 2 * int(voice.PAD_S * RATE)
    assert words[0] == ("turn", pytest.approx(0.1), pytest.approx(0.35))
    assert words[-1][2] == pytest.approx(0.9)


def test_healthz_idle_s_tracks_voice_and_chat_activity(client, monkeypatch):
    """deploy.sh restarts only after 60 s with no chat / voice activity."""
    import time as _t

    from fastapi.testclient import TestClient

    host = TestClient(main.app, client=("127.0.0.1", 50000))   # deploy.sh's curl on the host
    monkeypatch.setattr(voice, "_LAST_ACTIVITY", [_t.monotonic() - 100])
    assert host.get("/healthz").json()["idle_s"] >= 100
    with client.websocket_connect("/api/voice/stream") as ws:
        ws.send_text(json.dumps({"type": "start", "id": "z"}))
        ws.send_bytes(pcm16(silence(0.1)))
        ws.send_text(json.dumps({"type": "cancel", "id": "z"}))
    assert host.get("/healthz").json()["idle_s"] < 5
    voice._LAST_ACTIVITY[0] = _t.monotonic() - 100
    client.post("/api/voice/transcribe")                # any voice / chat POST counts, even a bad one
    assert host.get("/healthz").json()["idle_s"] < 5
