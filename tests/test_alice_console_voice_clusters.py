"""Unrecognized-voice clusters, "Who is this?", spoken introductions, refinement.

Fake embedder (spectral fingerprint): tones at different pitches are
different people. Clip log + speaker store + clusters all in tmp_path.
"""
from __future__ import annotations

import importlib
import json
import stat
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

pytest.importorskip("numpy")
_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    main = importlib.import_module("backend.main")
    voice = importlib.import_module("backend.voice")
    speaker = importlib.import_module("backend.speaker")
    clusters = importlib.import_module("backend.clusters")
    clips = importlib.import_module("backend.clips")
    vad = importlib.import_module("backend.vad")
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)

from test_alice_console_speaker import tone  # noqa: E402


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(voice, "VOICE_BACKEND", "fake")
    monkeypatch.setattr(voice, "_ENGINES", {"stt": voice.FakeSTT(), "tts": voice.FakeTTS()})
    monkeypatch.setenv("ALICE_CONSOLE_VOICE_CLIPS_DIR", str(tmp_path / "clips"))
    monkeypatch.setattr(clips, "CLIPS_DIR", tmp_path / "clips")
    monkeypatch.setattr(speaker, "SPEAKERS_FILE", tmp_path / "cfg" / "speakers.json")
    monkeypatch.setattr(speaker, "SCORES_LOG", tmp_path / "cfg" / "speaker-scores.jsonl")
    monkeypatch.setattr(speaker, "_EMB", {})
    monkeypatch.setattr(speaker, "_tokens", {})
    monkeypatch.setattr(vad, "_VAD", {})
    return tmp_path


@pytest.fixture
def client(env):
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    try:
        with TestClient(main.app) as c:
            yield c
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)


def say(client, hz, secs=2.5, mode="conv"):
    return client.post("/api/voice/transcribe", files={"audio": ("v.wav", tone(hz, secs=secs), "audio/wav")},
                       data={"meta": json.dumps({"mode": mode})}).json()


def enroll(client, name, hz):
    files = [("clips", (f"c{i}.wav", tone(hz * (1 + 0.004 * i)), "audio/wav")) for i in range(5)]
    assert client.put(f"/api/voice/speakers/{name}", files=files).status_code == 200


@pytest.mark.parametrize("text,name", [
    ("I'm Junie.", "Junie"), ("It's Grandma.", "Grandma"), ("My name is carol", "Carol"),
    ("Junie.", "Junie"), ("Junie here", "Junie"), ("this is Ralph, hi", "Ralph"),
    ("Yes.", None), ("I'm not sure", None), ("Turn off the lights", None), ("", None), ("Hi", None),
])
def test_parse_name(text, name):
    assert clusters.parse_name(text) == name


def test_routes_require_session(env):
    with TestClient(main.app) as c:
        assert c.get("/api/voice/clusters").status_code == 401
        assert c.post("/api/voice/clusters/c00000000/confirm", json={"display": "X"}).status_code == 401
        assert c.get("/api/voice/clusters/c00000000/sample").status_code == 401


def test_clusters_form_even_with_id_off(client, env):
    for hz in (1500, 1505, 1498):
        j = say(client, hz)
        assert "speaker" not in j          # nobody enrolled: no verdict, nothing held
    j = say(client, 420)
    rows = client.get("/api/voice/clusters").json()["clusters"]
    assert sorted(r["n"] for r in rows) == [1, 3]
    assert "centroid" not in json.dumps(rows)
    f = clusters.path()
    assert f.parent == env / "cfg" and stat.S_IMODE(f.stat().st_mode) == 0o600
    rec = json.loads(next((env / "clips").glob(f"*/{j['clip_id']}.json")).read_text())
    assert len(rec["emb"]) == 48


def test_name_a_cluster_in_config_then_recognised(client):
    say(client, 1500)
    say(client, 1502)
    cid = client.get("/api/voice/clusters").json()["clusters"][0]["cid"]
    s = client.get(f"/api/voice/clusters/{cid}/sample")
    assert s.status_code == 200 and s.headers["content-type"] == "audio/wav" and s.content[:4] == b"RIFF"
    r = client.post(f"/api/voice/clusters/{cid}/confirm", json={"display": "Junie"})
    assert r.json() == {"ok": True, "name": "junie", "display": "Junie", "merged": False}
    assert client.get("/api/voice/clusters").json()["clusters"] == []
    j = say(client, 1501)
    assert j["speaker"]["speaker"] == "junie" and j["speaker"]["display"] == "Junie"


def test_confirm_into_existing_person_merges(client):
    enroll(client, "katie", 220)
    say(client, 1500)
    cid = client.get("/api/voice/clusters").json()["clusters"][0]["cid"]
    assert client.post(f"/api/voice/clusters/{cid}/confirm", json={"display": "Katie"}).json()["merged"] is True
    assert speaker.load_store()["speakers"]["katie"]["clips"] == 6
    assert client.post(f"/api/voice/clusters/{cid}/confirm", json={"display": "Z"}).status_code == 404
    assert client.post("/api/voice/clusters/c12345678/confirm", json={"display": "<b>"}).status_code == 400


def test_ask_once_then_claim_unconfirmed(client):
    enroll(client, "jason", 220)
    first = say(client, 1500)["speaker"]
    assert first["speaker"] == "unknown" and first["ask"] is True
    again = say(client, 1501)
    assert "ask" not in again["speaker"]                 # cooldown: asked once
    cid = first["cluster"]
    answer = say(client, 1499)                            # "I'm Junie." from the same voice
    assert answer["speaker"]["cluster"] == cid
    r = client.post(f"/api/voice/clusters/{cid}/claim", json={"text": "I'm Junie.", "voice_token": answer["voice_token"]})
    assert r.json()["ok"] is True and r.json()["reply"] == "Nice to meet you, Junie."
    # The token was used up: replaying it can't claim again.
    assert client.post(f"/api/voice/clusters/{cid}/claim",
                       json={"text": "I'm Bob", "voice_token": answer["voice_token"]}).status_code == 403
    # From now on that voice is "Junie (unconfirmed)", and Speaking is told so.
    nxt = say(client, 1500)
    assert nxt["speaker"]["speaker"] == "unconfirmed:junie"
    assert speaker.chat_speaker(True, nxt["voice_token"]) == "unconfirmed:junie"
    note = main.speaker_note("unconfirmed:junie")
    assert "says they're Junie" in note and "Unconfirmed" in note
    # Config shows it as unconfirmed; confirming makes her a known speaker.
    row = client.get("/api/voice/clusters").json()["clusters"][0]
    assert row["label"]["status"] == "unconfirmed" and row["label"]["display"] == "Junie"
    client.post(f"/api/voice/clusters/{cid}/confirm", json={"display": "Junie"})
    assert say(client, 1500)["speaker"]["speaker"] == "junie"


def test_claiming_an_enrolled_name_is_refused(client):
    enroll(client, "jason", 220)
    cid = say(client, 1500)["speaker"]["cluster"]
    ans = say(client, 1500)
    r = client.post(f"/api/voice/clusters/{cid}/claim", json={"text": "I'm Jason.", "voice_token": ans["voice_token"]}).json()
    assert r["ok"] is False and r["reason"] == "enrolled-name" and "Jason" in r["reply"]
    assert say(client, 1500)["speaker"]["speaker"] == "unknown"


def test_claim_needs_a_token_from_that_voice(client):
    enroll(client, "jason", 220)
    cid = say(client, 1500)["speaker"]["cluster"]
    other = say(client, 3000 - 600)                 # a different voice
    assert other["speaker"]["cluster"] != cid
    r = client.post(f"/api/voice/clusters/{cid}/claim", json={"text": "I'm Junie", "voice_token": other["voice_token"]})
    assert r.status_code == 403
    r = client.post(f"/api/voice/clusters/{cid}/claim", json={"text": "I'm Junie"})
    assert r.status_code == 403


def test_not_a_person(client):
    enroll(client, "jason", 220)
    cid = say(client, 1500)["speaker"]["cluster"]
    assert client.post(f"/api/voice/clusters/{cid}/ignore").status_code == 200
    j = say(client, 1500)
    assert j["speaker"]["ignored"] is True and "ask" not in j["speaker"]
    assert client.get("/api/voice/clusters").json()["clusters"] == []


def test_refine_tracks_confident_clips_only(client):
    enroll(client, "jason", 220)
    before = list(speaker.load_store()["speakers"]["jason"]["embedding"])
    say(client, 222, secs=3.0)          # clearly Jason, long enough → refines
    p = speaker.load_store()["speakers"]["jason"]
    assert p["refined"] == 1 and p["embedding"] != before
    say(client, 222, secs=1.2)          # too short to refine
    assert speaker.load_store()["speakers"]["jason"]["refined"] == 1


def test_delete_all_clips_clears_clusters(client):
    say(client, 1500)
    assert client.get("/api/voice/clusters").json()["clusters"]
    client.delete("/api/voice/clips")
    assert client.get("/api/voice/clusters").json()["clusters"] == []


def test_status_site_accepts_unconfirmed_speaker():
    import types

    ss = importlib.import_module("status_site.server")
    assert ss.chat_speaker("unconfirmed:junie") == "unconfirmed:junie"
    assert ss.chat_speaker("unconfirmed:<x>") is None
    doc = ss.render_chat_surface(types.SimpleNamespace(page_url=lambda page="": f"http://s/?p={page}"), text="hi", prior=[],
                                 voice=True, speaker="unconfirmed:junie")
    assert "speaker: unconfirmed:junie" in doc and "says they're Junie" in doc


# ─── calibration: length-dependent bar + "probably" band ────────────────

def test_threshold_depends_on_length():
    assert speaker.threshold_for(1.7) == speaker.THRESHOLD_SHORT == 0.55
    assert speaker.threshold_for(3.6) == speaker.THRESHOLD == 0.62
    # Jason's real clips (aimax1 speaker-scores.jsonl)
    assert speaker.decide({"jason": 0.5945}, 1.71) == "jason"
    assert speaker.decide({"jason": 0.5703}, 1.2) == "jason"
    assert speaker.decide({"jason": 0.729}, 3.63) == "jason"
    # long clip below the long bar but in the band: ask, don't guess
    assert speaker.decide({"jason": 0.58}, 4.0) == "probably:jason"
    assert speaker.decide({"jason": 0.52}, 1.5) == "probably:jason"
    assert speaker.decide({"jason": 0.45}, 1.5) == "unknown"
    assert speaker.decide({"jason": 0.9}, 0.6) == "short"


def test_probable_note_and_chip():
    assert "probably Jason" in main.speaker_note("probably:jason")
    ss = importlib.import_module("status_site.server")
    assert ss.chat_speaker("probably:jason") == "probably:jason"
    assert "probably Jason" in ss.chat_speaker_note("probably:jason")


# ─── "Who was this?" relabel ─────────────────────────────────────────────

def test_relabel_merges_into_person_and_shows_in_history(client, monkeypatch):
    enroll(client, "jason", 220)
    j = say(client, 1500)                      # someone else... actually Jason, he says
    assert j["speaker"]["speaker"] == "unknown"
    before = speaker.load_store()["speakers"]["jason"]["clips"]
    r = client.post(f"/api/voice/clips/{j['clip_id']}/speaker", json={"display": "Jason"})
    assert r.json() == {"ok": True, "speaker": "jason", "display": "Jason", "merged": True}
    assert speaker.load_store()["speakers"]["jason"]["clips"] == before + 1
    assert stat.S_IMODE(clusters.relabels_path().stat().st_mode) == 0o600
    # The chat row recorded the clip; history now shows the confirmed name.
    monkeypatch.setattr(main, "CHAT_MODE", "podman-exec")
    rows = [{"from": "jason", "at": "2026-12-19T22:00:00+00:00", "text": "hm", "input": "voice",
             "speaker": "unknown", "voice_clip": j["clip_id"]}]
    monkeypatch.setattr(main, "_chat_podman_read", lambda limit=200: [dict(r) for r in rows])
    got = client.get("/api/chat").json()["messages"][0]
    assert got["speaker"] == "jason" and got["speaker_confirmed"] is True


def test_relabel_new_person_and_clip_without_stored_embedding(client, env):
    j = say(client, 1500)
    rec_path = next((env / "clips").glob(f"*/{j['clip_id']}.json"))
    rec = json.loads(rec_path.read_text())
    rec.pop("emb", None)                       # a clip kept before embeddings were stored
    rec_path.write_text(json.dumps(rec))
    r = client.post(f"/api/voice/clips/{j['clip_id']}/speaker", json={"display": "Junie"}).json()
    assert r["merged"] is False and speaker.load_store()["speakers"]["junie"]["display"] == "Junie"
    assert say(client, 1500)["speaker"]["speaker"] == "junie"
    assert client.post("/api/voice/clips/20261220T000000-deadbeef/speaker", json={"display": "X"}).status_code == 404
    assert client.post(f"/api/voice/clips/{j['clip_id']}/speaker", json={"display": "<b>"}).status_code == 400


def test_chat_row_records_voice_clip(client, monkeypatch):
    enroll(client, "katie", 220)
    j = say(client, 221)
    sent = []

    class R:
        status_code = 200
        content = b"{}"

    class C:
        async def post(self, url, json=None, **kw):
            sent.append(json)
            return R()

    async def cl():
        return C()

    monkeypatch.setattr(main, "CHAT_MODE", "statussite")
    monkeypatch.setattr(main, "_status_key", lambda: "k")
    monkeypatch.setattr(main, "_chat_client", cl)
    client.post("/api/chat", json={"text": "hi", "input": "voice", "voice_token": j["voice_token"]})
    assert sent[0]["voice_clip"] == j["clip_id"] and sent[0]["speaker"] == "katie"


def test_push_to_talk_never_uses_up_the_ask(client):
    enroll(client, "jason", 220)
    assert "ask" not in say(client, 1500, mode="ptt")["speaker"]
    assert say(client, 1500)["speaker"]["ask"] is True      # conversation mode still gets it


def test_unenrolled_household_name_cannot_be_claimed(client):
    enroll(client, "jason", 220)                    # Katie hasn't enrolled yet
    cid = say(client, 1500)["speaker"]["cluster"]
    ans = say(client, 1500)
    r = client.post(f"/api/voice/clusters/{cid}/claim", json={"text": "I'm Katie.", "voice_token": ans["voice_token"]}).json()
    assert r["ok"] is False and r["reason"] == "enrolled-name"
    assert say(client, 1500)["speaker"]["speaker"] == "unknown"
    assert clusters.parse_name("I'm Jason's daughter") == "Jason"


def test_tap_confirm_before_send_reaches_speaking_as_confirmed(client):
    enroll(client, "jason", 220)
    j = say(client, 1500)
    assert j["speaker"]["speaker"] == "unknown"
    client.post(f"/api/voice/clips/{j['clip_id']}/speaker", json={"display": "Jason"})
    assert speaker.chat_voice(True, j["voice_token"]) == ("jason", j["clip_id"])
    # No tap: the voice verdict stands.
    k = say(client, 1500)
    assert speaker.chat_voice(True, k["voice_token"])[0] == "unknown"
