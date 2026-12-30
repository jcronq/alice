"""What people say to Alice, kept for good (apps/alice-console/backend/kept_audio.py): what is,
what never is, and what happens when the NAS isn't there. A folder stands in for the NAS;
everything said is invented."""
from __future__ import annotations

import asyncio
import collections
import dataclasses
import functools
import json
import logging
import os
import stat
import threading
import time
import types
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("ruamel.yaml")       # the console's own libraries: not in the plain test run

from tests import simulated_time  # noqa: E402
from tests.test_alice_console_calls import (  # noqa: E402,F401
    KATES, NOBODYS, ROBIN, ROBINS, SAM, enrolled, hears, house, in_real_time, no_fillers, run, session, tone, until, voice)
from tests.test_console_conversation import Desk  # noqa: E402
from tests.test_conversation_waiting import SECRET  # noqa: E402
from backend import clips, clusters, kept_audio as kept, main  # noqa: E402
from backend.calls import audio, keep, learn, phrases  # noqa: E402
from backend.conversation import waiting  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

LATER = 10 ** 7              # old enough to be moved


@pytest.fixture
def nas(monkeypatch, tmp_path, house):  # noqa: F811
    """The NAS, and the switch on for Robin."""
    folder = tmp_path / "nas"
    folder.mkdir(mode=0o700)
    (folder / kept.MARKER).touch()
    monkeypatch.setattr(kept, "BUFFER", tmp_path / "buffer")
    monkeypatch.setattr(kept, "_state", {"away": None, "full": False})
    monkeypatch.setattr(kept, "_gone", collections.deque(maxlen=50))
    monkeypatch.setattr(kept, "MIN_FREE", 0)
    monkeypatch.setattr(kept, "DELETE_WAIT_S", 0.05)
    monkeypatch.setattr(kept, "FETCH_S", 0.5)
    monkeypatch.delenv("ALICE_CONSOLE_PRINCIPALS", raising=False)
    voice.SETTINGS_FILE.with_name("auth.json").write_text('{"username": "robin"}')     # he signs in under that name
    monkeypatch.setattr(session, "Deps", functools.partial(session.Deps, whose=lambda thread: kept.signed_in(thread or "")))
    switch(folder)
    return folder


def switch(folder, people=("robin",), **more):
    try:
        doc = json.loads(voice.SETTINGS_FILE.read_text())
    except OSError:
        doc = {}
    voice.SETTINGS_FILE.write_text(json.dumps(
        {**doc, "keep_audio": {"for": list(people), "folder": str(folder), **more}}))


@pytest.fixture
def console(house):  # noqa: F811
    """The page, signed in as ``console.person``."""
    def signed_in(request: main.HTTPConnection):
        request.state.person = c.person
        return {"p": c.person, "u": "t", "exp": 9 ** 12}

    def whose(request: main.HTTPConnection):
        request.state.recordings_of = "" if c.person == "robin" else c.person

    main.app.dependency_overrides[main.require_session] = signed_in
    main.app.dependency_overrides[main._whose_recordings] = whose
    try:
        with TestClient(main.app, headers={"origin": "http://testserver"}) as c:
            c.person = "robin"
            yield c
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)
        main.app.dependency_overrides.pop(main._whose_recordings, None)


def pcm(secs=2.0, hz=ROBINS):
    return audio.to_stt(tone(secs, hz))


def say(c, mode="conv", x=None, **meta):
    r = c.post("/api/voice/transcribe", data={"meta": json.dumps({"mode": mode, **meta})},
               files={"audio": ("voice.wav", kept.wav((pcm() if x is None else x).tobytes(), 16000), "audio/wav")})
    assert r.status_code == 200 and r.json()["text"]
    return r.json()


def here():
    return sorted(p.name for p in buffered())


def buffered():
    return [p for one in kept._people_here() for p in kept._files(kept.BUFFER / one)]


def there(folder):
    return sorted(p.name for p in folder.rglob("*") if p.is_file() and p.name != kept.MARKER)


def records(root=None, by=None):
    """Theirs; ``by="alice"``: hers (test_kept_audio_hers.py)."""
    rows = (json.loads(p.read_text()) for p in (root or kept.BUFFER).glob("*/*/*.json"))
    return sorted((r for r in rows if r.get("by") == by), key=lambda r: r["ts"])


def samples(path):
    if path.suffix == ".wav":
        return path.read_bytes()[44:]
    return kept._unflac(path.read_bytes())[0]


def sound_of(rec, root=None):
    [p] = [p for p in (root or kept.BUFFER).glob(f"*/*/{rec['id']}.*") if p.suffix != ".json"]
    return p


# ── what is kept ──

def test_flac_is_the_same_to_the_last_sample():
    pytest.importorskip("av")
    rng = np.random.default_rng(3)
    for n in (1, 4096, 5000, 100_001):
        x = np.clip(rng.normal(0, 9000, n), -32768, 32767).astype("<i2").tobytes()
        data, suffix = kept.pack(kept.wav(x, 16000), ".wav")
        assert suffix == ".flac" and kept._unflac(data) == (x, 16000)
    assert kept.pack(b"something else", ".webm") == (b"something else", ".webm")
    assert kept.pack(b"x", "/../..")[1] == ".bin"


def test_a_clip_from_the_page(nas, console, enrolled):  # noqa: F811
    x = pcm()
    j = say(console, "ptt", x)
    [rec] = records()
    assert rec["id"] == j["clip_id"] and rec["text"] == j["text"] and rec["speaker"]["speaker"] == "robin"
    assert (rec["client"], rec["person"], rec["mode"]) == ("web", "robin", "ptt") and abs(rec["ts"] - time.time()) < 60
    assert samples(sound_of(rec)) == x.tobytes()
    assert not clips._all_wavs()                                      # not in the log that throws the oldest out
    for p in (kept.BUFFER, kept.BUFFER / "robin", sound_of(rec).parent):
        assert stat.S_IMODE(p.stat().st_mode) == 0o700
    for p in buffered():
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert console.post(f"/api/voice/clips/{j['clip_id']}/outcome", json={"outcome": "sent"}).status_code == 200
    assert records()[0]["outcome"] == "sent"


def test_streamed_and_without_an_origin(nas, console):
    with console.websocket_connect("/api/voice/stream", headers={"origin": "http://testserver"}) as ws:
        ws.send_json({"type": "start", "id": "a"})
        ws.send_bytes(pcm().tobytes())
        ws.send_json({"type": "final", "id": "a", "meta": {"mode": "conv"}})
        while ws.receive_json()["type"] != "final":
            pass
    del console.headers["origin"]
    say(console)
    assert [r["client"] for r in records()] == ["web", "app"]


def test_everything_is_off_by_default(nas, console, caplog):
    for doc in (None, {}, {"for": ["robin"]}, {"for": "robin", "folder": str(nas)}, {"for": ["robin"], "folder": "nas"},
                {"for": [], "folder": str(nas)}, {"for": ["sam"], "folder": str(nas)}, "on", ["robin"]):
        voice.SETTINGS_FILE.write_text(json.dumps({} if doc is None else {"keep_audio": doc}))
        assert not kept.on_for("robin") and not kept.on_for("") and not kept.on_with_notice("sam")
        n = len(clips._all_wavs())
        say(console)
        assert len(clips._all_wavs()) == n + 1 and not here()         # as before
    assert "can't be used" in caplog.text


# ── what never is ──

@pytest.mark.parametrize("mode", ["fireside", "table", "unheardof", "call"])
def test_not_in_these_modes(nas, console, enrolled, mode):  # noqa: F811
    """Also when it is switched on, and by nobody's setting: neither for good nor in the clip log."""
    assert "clip_id" not in say(console, mode)
    voice.SETTINGS_FILE.write_text("{}")
    assert "clip_id" not in say(console, mode)
    assert not here() and not clips.CLIPS_DIR.exists()
    assert mode not in kept.MODES and mode not in voice.KEPT_MODES


def test_without_words_or_a_mode_it_stays_as_it_was(nas, console):
    quiet = kept.wav(bytes(64000), 16000)
    for data, sound in (({"meta": '{"mode": "conv"}'}, quiet), ({}, kept.wav(pcm().tobytes(), 16000)),
                        ({"meta": '{"mode": "fires'}, kept.wav(pcm().tobytes(), 16000))):
        r = console.post("/api/voice/transcribe", data=data, files={"audio": ("voice.wav", sound, "audio/wav")})
        assert r.status_code == 200
    assert not here() and len(clips._all_wavs()) == 3


def test_other_people_and_transcripts_stay_as_they_were(nas, console, enrolled):  # noqa: F811
    console.person = "kate"
    say(console, "ptt", pcm(hz=KATES))
    console.person = "robin"
    assert len(clips._all_wavs("kate")) == 1
    say(console, "transcript")
    say(console, "conv", pcm(hz=KATES))                               # a voice she knows, on Robin's page
    assert not here() and len(clips._all_wavs()) == 2
    say(console, "conv", pcm(hz=NOBODYS))                             # may be Robin with a cold
    assert len(records()) == 1


@pytest.mark.parametrize("verdict,yes", [
    ({"speaker": "robin"}, False), ({"speaker": "probably:robin"}, False), ({"speaker": "unknown"}, False),
    ({"speaker": "short"}, False), ({}, False), (None, False), ({"speaker": "kate"}, True), ({"speaker": "probably:kate"}, True),
    ({"speaker": "multiple", "turns": [{"speaker": "robin"}, {"speaker": "kate"}]}, True),
    ({"speaker": "multiple", "turns": [{"speaker": "robin"}, {"speaker": "unknown"}]}, False)])
def test_somebody_else(enrolled, verdict, yes):  # noqa: F811
    assert kept.somebody_else(verdict, "robin") is yes


# ── to the NAS ──

def test_it_moves_to_the_nas(nas, console, enrolled):  # noqa: F811
    x = pcm()
    cid = say(console, x=x)["clip_id"]
    assert kept.sweep() == 0 and len(here()) == 2                     # it may still be told what became of it
    assert kept.sweep(time.time() + LATER) == 1
    [rec] = records(nas)
    assert not here() and rec["id"] == cid and samples(sound_of(rec, nas)) == x.tobytes() and rec["text"]
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in nas.glob("*/*/*"))
    kept.look_after()
    k = console.get("/api/voice/clips").json()["kept"]
    assert (k["on"], k["count"], k["there"], k["away"], k["missed"]) == (True, 0, 1, False, 0) and k["there_bytes"] > 1000
    # It can still be named, from its record there.
    assert console.post(f"/api/voice/clips/{cid}/speaker", json={"display": "Robin"}).json()["ok"]


def test_the_sample_of_a_voice_is_played_from_wherever_it_is(nas, console, enrolled):  # noqa: F811
    x = pcm(hz=NOBODYS)
    say(console, x=x)
    [c] = clusters.listing()
    for _ in range(2):
        r = console.get(f"/api/voice/clusters/{c['cid']}/sample")
        assert r.status_code == 200 and len(r.content) > 1000
        kept.sweep(time.time() + LATER)
    (nas / kept.MARKER).unlink()
    assert console.get(f"/api/voice/clusters/{c['cid']}/sample").status_code == 503


def test_an_unmounted_folder_is_left_alone(nas, console, caplog):
    (nas / kept.MARKER).unlink()
    say(console)
    with pytest.raises(kept.Away):
        kept.sweep(time.time() + LATER)
    kept.look_after()
    assert len(here()) == 2 and not list(nas.iterdir()) and "clips wait on this machine" in caplog.text
    assert console.get("/api/voice/clips").json()["kept"]["away"] is True
    os.rmdir(nas)
    kept.look_after()
    assert len(here()) == 2 and not nas.exists()


@pytest.mark.parametrize("at", ["half a file", "between the files", "unmounted", "misread"])
def test_it_disappears_in_the_middle(nas, console, monkeypatch, at):
    x = [pcm(1.5 + n / 4) for n in range(3)]
    for y in x:
        say(console, x=y)
    before = {p.name: p.read_bytes() for p in buffered()}
    real, n = os.write, [0]

    def write(fd, data):
        n[0] += 1
        if n[0] == (3 if at == "half a file" else 4):                 # the second clip: its sound, its record
            if at == "half a file":
                real(fd, bytes(data)[:len(data) // 2])
            if at == "unmounted":                                     # what is seen under the name is another folder now
                nas.rename(nas.with_name("gone"))
                nas.mkdir()
            elif at == "misread":
                return real(fd, bytes(len(data)))
            raise OSError(5, "Input/output error")
        return real(fd, data)

    monkeypatch.setattr(kept.os, "write", write)
    if at == "misread":
        monkeypatch.setattr(kept.time, "time", lambda t=time.time(): t + LATER)
        kept.look_after()
    else:
        with pytest.raises(OSError):
            kept.sweep(time.time() + LATER)
    monkeypatch.setattr(kept.os, "write", real)
    assert len(here()) == 4 and {k: before[k] for k in here()} == {p.name: p.read_bytes() for p in buffered()}
    if at == "unmounted":
        assert not list(nas.iterdir())
        nas.rmdir()
        nas.with_name("gone").rename(nas)
    assert kept.sweep(time.time() + LATER) == 2                       # back: the rest, once each and whole
    assert not here() and {p.name: p.read_bytes() for p in nas.glob("*/*/*")} == before


def test_nobody_waits_for_it(nas, console, monkeypatch):
    """The folder hangs, as a dead NAS does. Talking, the settings page and "Delete all" go on."""
    cid = say(console)["clip_id"]
    kept.sweep(time.time() + LATER)
    hangs, real = threading.Event(), kept._open_folder

    def stuck(folder):
        hangs.wait(20)
        return real(folder)

    monkeypatch.setattr(kept, "_open_folder", stuck)
    t = threading.Thread(target=kept.look_after)
    t.start()
    try:
        t0 = time.monotonic()
        assert say(console)["clip_id"] and len(records()) == 1
        assert console.get("/api/voice/clips").json()["kept"]["count"] == 1
        assert console.post(f"/api/voice/clips/{cid}/speaker", json={"display": "Robin"}).status_code == 503
        assert console.delete("/api/voice/clips").json()["later"] is True
        assert time.monotonic() - t0 < 5
    finally:
        hangs.set()
        t.join()


def test_a_full_buffer_takes_nothing_more_and_loses_nothing(nas, console, caplog):
    say(console)
    before = here()
    switch(nas, buffer_gb=0.0000001)
    for _ in range(2):
        j = say(console)                                              # the words come as always
        assert "clip_id" not in j
    k = console.get("/api/voice/clips").json()["kept"]
    assert here() == before and k["missed"] == 2 and not clips._all_wavs()
    assert caplog.text.count("buffer is full") == 1
    kept.sweep(time.time() + LATER)
    switch(nas)
    assert say(console)["clip_id"]                                    # and there is room again


def test_the_last_of_the_disk_is_not_taken(nas, console, monkeypatch):
    monkeypatch.setattr(kept, "MIN_FREE", 10 ** 18)
    assert "clip_id" not in say(console) and not here()


def test_a_broken_buffer_costs_nobody_a_word(nas, console, monkeypatch):
    kept.BUFFER.parent.joinpath("buffer").write_text("a file, not a folder")
    assert "clip_id" not in say(console)


def test_what_was_kept_before_is_not_thrown_out_any_more(nas, console, monkeypatch):
    old = [clips.save(b"x" * 1000, {"text": "old"}) for _ in range(3)]
    for p in clips._all_wavs():                                       # from before anything said whose it is
        (rec := p.with_suffix(".json")).write_text(json.dumps({**json.loads(rec.read_text()), "of": None}))
    monkeypatch.setattr(clips, "CAP_BYTES", 1500)
    clips._enforce_cap()
    for _ in range(2):
        say(console, "transcript")
    left = {p.stem for p in clips._all_wavs()}
    assert left >= set(old) and len(left) <= 4                        # only what was said since then, and isn't kept for good
    switch(nas, people=())
    clips._enforce_cap()
    assert len(clips._all_wavs()) <= 1                                # off: as it was


# ── a private call is deleted ──

CALL, OTHER = "talk-" + "ab" * 16, "talk-" + "cd" * 16


def clip(call=CALL, *, whose="robin", private=True, ts=None, text="plum"):
    assert kept.save(kept.wav(pcm().tobytes(), 16000), ".wav", {
        "text": text, "mode": "call", "person": "robin", "call": call, "whose": whose, "private": private,
        "ts": ts or time.time()}, cid := clips.new_id())
    return cid


def left(*roots):
    return {n.partition(".")[0] for r in roots for n in (here() if r == kept.BUFFER else there(r))}


@pytest.fixture
def words(monkeypatch, tmp_path):
    from backend.calls.kept import Kept

    k = Kept(tmp_path / "words")
    monkeypatch.setattr(main, "_KEPT", k)
    monkeypatch.setattr(main, "_chat_changed", lambda _t: None)
    monkeypatch.setattr(main, "_session_principal", lambda s: types.SimpleNamespace(id=s["p"], chat_thread=""))
    for call in (CALL, OTHER):
        k.put("robin", call, "x", "plum", "them")
    return k


def forget(console, **which):
    r = console.post("/api/calls/private/delete", json=which)
    assert r.status_code == 200
    return r.json()


def test_a_deleted_call_takes_its_sound_and_words_with_it(nas, console, words, monkeypatch):
    """In the buffer and on the NAS, and nothing else: no other call, nobody else's, no voice message."""
    monkeypatch.setattr(kept._wake, "set", kept.look_after)           # the thread, at once
    gone = [clip(), clip(private=False)]                              # somebody had come in: it is the same call
    stay = [clip(OTHER), clip(whose="kate"), say(console)["clip_id"]]
    kept.sweep(time.time() + LATER)
    gone += [clip(), clip()]
    assert left(kept.BUFFER) == set(gone[2:]) and left(nas) == {*gone[:2], *stay}
    console.person = "kate"                                           # she knows its name, and it isn't hers
    forget(console, id=CALL)
    assert left(kept.BUFFER, nas) == {*gone, *stay[:1], *stay[2:]} and stay[1] not in left(nas)
    console.person = "robin"
    assert forget(console, id=CALL) == {"ok": True, "later": False}
    assert left(kept.BUFFER) == set() and left(nas) == {stay[0], stay[2]}
    assert [c["id"] for c in words.calls("robin")] == [OTHER]
    assert kept.stats("robin")["there"] == 2


def test_all_private_calls(nas, console, words, monkeypatch):
    monkeypatch.setattr(kept._wake, "set", kept.look_after)
    clip(), clip(OTHER, private=False), clip("talk-" + "ef" * 16)     # …and one whose words nobody has any more
    stay = {clip("talk-" + "12" * 16, private=False), say(console)["clip_id"]}
    kept.sweep(time.time() + LATER)
    assert forget(console, all=True)["later"] is False
    assert left(kept.BUFFER, nas) == stay and not words.calls("robin")


def test_a_call_is_deleted_while_the_nas_is_away(nas, console, words):
    old = clip()
    kept.sweep(time.time() + LATER)
    (nas / kept.MARKER).rename(nas / "x")
    clip()
    assert forget(console, id=CALL)["later"] is True and not here()
    assert "plum" not in (kept.BUFFER / "robin/state.json").read_text()
    kept._gone.clear()                                                # the console is restarted
    new = clip()                                                      # the call goes on
    assert left(nas) >= {old}
    (nas / "x").rename(nas / kept.MARKER)
    kept.sweep(time.time() + LATER)
    assert left(kept.BUFFER, nas) == {new} and kept._note("robin")["gone"] == []


def test_a_clip_that_is_on_its_way_when_the_call_is_deleted(nas, console, words, monkeypatch):
    """It is being copied to the NAS, or still made ready."""
    cid, write, asked = clip(), kept._write, []

    def and_he_deletes(data, name, day):
        write(data, name, day)
        if not asked:
            asked.append(1)
            assert forget(console, id=CALL)["later"] is True

    monkeypatch.setattr(kept, "_write", and_he_deletes)
    monkeypatch.setattr(kept._wake, "set", lambda: None)              # its thread is the one that is copying
    before = time.time()
    kept.sweep(time.time() + LATER)
    kept.sweep(time.time() + LATER)
    assert asked and not left(kept.BUFFER, nas)
    assert not kept.save(kept.wav(pcm().tobytes(), 16000), ".wav", {"call": CALL, "whose": "robin", "private": True, "ts": before}, cid)
    assert not here()


def test_a_clip_whose_record_never_arrived(nas, console, words):
    """The NAS went away between the sound and its record."""
    cid = clip()
    [sound] = [p for p in buffered() if p.suffix != ".json"]       # .wav where av is missing
    there = nas / sound.relative_to(kept.BUFFER)
    there.parent.mkdir(parents=True, mode=0o700)
    there.write_bytes(sound.read_bytes())
    forget(console, id=CALL)
    kept.sweep()
    assert cid not in left(kept.BUFFER, nas)


def test_without_kept_sound_deleting_writes_nothing(nas, console, words):
    voice.SETTINGS_FILE.write_text("{}")
    assert forget(console, id=CALL)["later"] is False and not kept.BUFFER.exists()


def test_the_words_stay_if_the_sound_cannot_be_deleted(nas, console, words, monkeypatch):
    """Else the call would be gone from the list, and its sound could never be deleted."""
    clip()

    def broken(*_a, **_change):
        raise PermissionError

    monkeypatch.setattr(kept, "_note", broken)
    assert console.post("/api/calls/private/delete", json={"id": CALL}).status_code == 500
    assert {c["id"] for c in words.calls("robin")} == {CALL, OTHER}


# ── "Delete all clips" ──

def test_delete_all_covers_the_nas(nas, console, monkeypatch):
    say(console)
    kept.sweep(time.time() + LATER)
    say(console)
    console.person = "kate"
    say(console)
    console.person = "robin"
    [day] = nas.glob("robin/*")
    (day / "somebody's notes.txt").write_text("not ours")
    monkeypatch.setattr(kept._wake, "set", kept.look_after)           # the thread, at once
    assert console.delete("/api/voice/clips").json() == {"ok": True, "deleted": 2, "later": False}
    assert not here() and not clips._all_wavs() and len(clips._all_wavs("kate")) == 1 and there(nas) == ["somebody's notes.txt"]
    k = console.get("/api/voice/clips").json()["kept"]
    assert (k["there"], k["count"], k["deleting"]) == (0, 0, False)


def test_delete_all_while_the_nas_is_away(nas, console):
    say(console)
    kept.sweep(time.time() + LATER)
    (nas / kept.MARKER).rename(nas / "x")
    say(console)
    assert console.delete("/api/voice/clips").json()["later"] is True
    kept.look_after()
    assert not here() and len(there(nas)) == 3 and console.get("/api/voice/clips").json()["kept"]["deleting"] is True
    new = say(console)["clip_id"]                                     # said after that
    (nas / "x").rename(nas / kept.MARKER)
    kept.sweep(time.time() + LATER)
    assert {n.partition(".")[0] for n in there(nas)} == {new} and not here()
    assert console.get("/api/voice/clips").json()["kept"]["deleting"] is False


# ── everybody has their own ──

def mine(console, who):
    console.person = who
    r = console.get("/api/voice/clips/list")
    assert r.status_code == 200
    return {c["id"] for c in r.json()["clips"]}


@pytest.fixture
def three(nas, console, monkeypatch):
    """Robin, Kate and Sam each have one clip on the NAS and one that isn't there yet."""
    switch(nas, people=("robin", "kate", "sam"))
    said = collections.defaultdict(set)
    for old in (True, False):
        for who in ("robin", "kate", "sam"):
            console.person = who
            said[who].add(say(console)["clip_id"])
        if old:
            kept.sweep(time.time() + LATER)
    kept.look_after()
    monkeypatch.setattr(kept._wake, "set", kept.look_after)           # the thread, at once
    return said


def test_a_folder_per_person_here_and_there(nas, three):
    for root in (kept.BUFFER, nas):
        assert {p.name for p in root.iterdir() if p.is_dir()} == {"robin", "kate", "sam"}
        for who, said in three.items():
            files = [p for p in (root / who).glob("*/*")]
            assert len(files) == 2 and {p.name.partition(".")[0] for p in files} < said
            assert stat.S_IMODE((root / who).stat().st_mode) == 0o700


def test_only_they_can_list_hear_or_delete_it(nas, console, three):
    for who, said in three.items():
        assert mine(console, who) == said
        for whose, ids in three.items():
            for cid in ids if whose != who else ():
                assert console.get(f"/api/voice/clips/{cid}/audio").status_code == 404
                assert console.delete(f"/api/voice/clips/{cid}").status_code == 404
                assert console.post(f"/api/voice/clips/{cid}/outcome", json={"outcome": "sent"}).status_code == 404
                assert console.post(f"/api/voice/clips/{cid}/speaker", json={"display": "Pat"}).status_code == 404
        for cid in said:
            got = console.get(f"/api/voice/clips/{cid}/audio")
            assert got.status_code == 200 and got.headers["content-type"] in ("audio/flac", "audio/wav") and len(got.content) > 1000
    for who, said in three.items():                                   # one, there and here
        console.person = who
        for cid in list(said):
            assert console.delete(f"/api/voice/clips/{cid}").json() == {"ok": True, "later": False}
            said.discard(cid)
            assert {w: mine(console, w) for w in three} == three
            console.person = who
    assert not there(nas) and not here() and not [p for p in nas.iterdir() if p.is_dir()]


def test_deleting_all_is_about_ones_own(nas, console, three):
    for who in ("kate", "robin"):
        console.person = who
        assert console.delete("/api/voice/clips").json() == {"ok": True, "deleted": 2, "later": False}
        three[who] = set()
        assert {w: mine(console, w) for w in three} == three
    assert left(nas, kept.BUFFER) == three["sam"]


def test_the_owner_sees_how_many_the_others_have_and_nobody_else_does(nas, console, three):
    console.person = "robin"
    k = console.get("/api/voice/clips").json()["kept"]
    assert (k["count"], k["there"], k["others"]) == (1, 1, 4)
    console.person = "kate"
    r = console.get("/api/voice/clips").json()
    assert "others" not in r["kept"] and "path" not in r and (r["kept"]["count"], r["kept"]["there"]) == (1, 1)


def test_the_list_while_the_nas_is_away(nas, console, three):
    [old] = left(nas) & three["kate"]
    (nas / kept.MARKER).rename(nas / "x")
    console.person = "kate"
    j = console.get("/api/voice/clips/list").json()
    assert {c["id"] for c in j["clips"]} == three["kate"] - {old} and (j["away"], j["more"], j["on"]) == (True, 1, True)
    assert console.get(f"/api/voice/clips/{old}/audio").status_code == 503
    assert console.delete(f"/api/voice/clips/{old}").json()["later"] is True
    (nas / "x").rename(nas / kept.MARKER)
    assert mine(console, "kate") == three["kate"] - {old}             # gone at once, for her
    assert console.get(f"/api/voice/clips/{old}/audio").status_code == 404
    kept.look_after()
    assert old not in left(nas) and mine(console, "sam") == three["sam"]


def test_a_long_list_is_cut_and_says_so(nas, console, three, monkeypatch):
    monkeypatch.setattr(clips, "LIST_MAX", 1)
    console.person = "sam"
    j = console.get("/api/voice/clips/list").json()
    assert [c["id"] for c in j["clips"]] == [max(three["sam"])] and j["more"] == 1


def test_a_clip_of_nobody_is_not_kept(nas):
    for who in ("", "../robin", "Robin", "a/b"):
        assert not kept.save(b"x", ".wav", {"person": who}, clips.new_id())
    assert not here() and not there(nas)


# ── calls ──

async def on_the_phone(h, number, *sentences, first=None):
    line = await h.signal.ring(7, number=number)
    await h.answered(line)
    if first is not None:
        await first(h.bridge.call, line)
    for x in sentences:
        n = len(h.posts)
        line.say(x)
        await until(lambda n=n: len(h.posts) > n, 20)
        await until(lambda: line.loud)
        await until(lambda: not line.loud)
    line.close()
    h.bridge.call.over("signal:ended")
    await h.over()
    await until(lambda: not keep._jobs)


def test_his_own_call(nas, house, enrolled, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)

    async def go():
        async with house as h:
            await on_the_phone(h, ROBIN, tone(1.8, ROBINS), tone(1.8, KATES), tone(2.4, ROBINS))

    run(go())
    a, b = records()                                                  # not what Kate said into his phone
    assert (a["client"], a["person"], a["mode"], a["speaker"]["speaker"]) == ("call", "robin", "call", "robin")
    assert a["text"] == b["text"] == house.posts[0][0] and a["text"] not in caplog.text
    # Who deletes that call deletes these.
    assert a["call"] == b["call"] != "" and a["whose"] == "robin" and a["private"] is False
    x = np.frombuffer(samples(sound_of(a)), "<i2")
    assert abs(len(x) / 16000 - a["secs"]) < 0.01 and a["secs"] > 1.8 and np.abs(x).max() > 5000
    assert not clips.CLIPS_DIR.exists()


def test_a_private_sentence_says_so_and_goes_with_the_words_of_its_call(nas, house, console, words, enrolled):  # noqa: F811
    async def private(call, _line):
        call.words = words.call("robin", call.words.id)
        call._keep._of["whose"] = "robin"
        policy = json.loads((house.folder / "policy.json").read_text())
        house.policy({**policy, "people": [{**x, "private": True} for x in policy["people"]]})
        call.who = dataclasses.replace(call.who, private=True)
        await until(lambda: house.bridge._policy.people[call.who.id].private)
        assert call.go_private() == "" and call.private

    async def go():
        async with house as h:
            await on_the_phone(h, ROBIN, tone(1.8, ROBINS), first=private)

    in_real_time(go())                                                # it is deleted after that, by the same clock
    [rec] = records()
    assert rec["private"] is True and rec["text"] and rec["call"] in {c["id"] for c in words.calls("robin")}
    forget(console, id=rec["call"])
    assert not here() and rec["call"] not in {c["id"] for c in words.calls("robin")}


def test_the_very_samples_are_kept(nas, house):  # noqa: F811
    from backend import stream_stt

    x = np.random.default_rng(1).integers(-32768, 32768, 20_000).astype("<i2")
    s = stream_stt.StreamSession("a", None)
    s.add(x.tobytes())

    async def go():
        keep.Keep("robin", own=True).sentence(s.audio(), {"text": "hello"}, "")
        await until(lambda: not keep._jobs)

    run(go())
    assert samples(sound_of(records()[0])) == x.tobytes()


@pytest.mark.parametrize("on", [("robin",), ("robin", "sam")])
def test_calls_with_anybody_else(nas, house, on):  # noqa: F811
    """Also if somebody puts them on the list for the page and the app."""
    switch(nas, people=on)

    async def go():
        async with house as h:
            await on_the_phone(h, SAM, tone(1.8))

    run(go())
    assert house.posts and not here()


@pytest.mark.parametrize("calls", ["they call", "she calls"])
def test_with_a_notice_first(nas, house, monkeypatch, calls):  # noqa: F811
    switch(nas, calls_with_notice=["sam"])
    spoken = []
    real = session.Call.say
    monkeypatch.setattr(session.Call, "say", lambda self, t, *a: (spoken.append(t), real(self, t, *a))[1])
    monkeypatch.setattr(keep, "HEARD_S", 0.5)
    monkeypatch.setattr(phrases, "hellos", lambda _hour: ("x" * 200, "y" * 200))    # long: they talk over this, not over the notice
    during = tone(1.8, ROBINS)

    async def go():
        async with house as h:
            if calls == "they call":
                line = await h.signal.ring(7, number=SAM)
            else:
                assert (await h.request(op="call", to="sam", opening="The parcel is here."))[0]["ok"]
                line = h.signal.lines[900]
            await until(lambda: h.bridge.call and h.bridge.call._audio)
            call = h.bridge.call
            await until(lambda: line.loud if calls == "they call" else len(line.heard) > 30)
            assert not call._keep.from_here()
            line.say(during)                                          # before they have heard it
            await until(lambda: h.posts, 20)
            await until(lambda: call._keep._heard_at, 20)
            await until(lambda: not call._speaking and not call._finals, 20)
            await asyncio.sleep(0.8)
            assert not keep._jobs and not records()
            n = len(h.posts)
            line.say(tone(2.2, ROBINS))
            await until(lambda: len(h.posts) > n, 20)
            await until(lambda: records())
            line.close()

    run(go())
    assert spoken.count(keep.NOTICE) == 1 and [r["person"] for r in records()] == ["sam"]


def test_a_notice_nobody_heard_out(nas, house):  # noqa: F811
    from backend.calls.answer import Speech

    switch(nas, calls_with_notice=["sam"])
    k, sp = keep.Keep("sam", own=False), Speech(keep.NOTICE, made=True, length=100, done=60, dropped=True)
    k.announce(lambda _t: sp)
    k._notice = sp
    k.mind()
    assert not k.from_here()
    sp.dropped, sp.done = False, 100
    k.mind()
    assert not k.from_here()                                          # what began while she still said it
    k._heard_at -= keep.HEARD_S + 0.1
    assert k.from_here()
    assert not keep.Keep("kate", own=False).from_here()


def test_no_recording_of_a_voice_lesson(nas, house, enrolled, monkeypatch):  # noqa: F811
    """She says "I've kept a voiceprint, no recording"."""
    assert "no recording" in learn.LEARNED
    monkeypatch.setattr(voice.FakeSTT, "transcribe", lambda *_a: "Alice please learn my voice", raising=False)
    monkeypatch.setattr(learn, "ENOUGH_S", 3.0)
    monkeypatch.setattr(learn, "ENOUGH", 2)

    async def go():
        async with house as h:
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            call = h.bridge.call
            line.say(tone(1.8, ROBINS))
            await until(lambda: h.posts and h.at in call._ours)
            await until(lambda: here())
            asked = here()
            assert (await h.request(op="learn_voice", at=h.at))[0]["ok"]
            await until(lambda: call._voices._lesson._began, 20)
            for _ in range(2):
                n = len(h.posts)
                line.say(tone(2.0, ROBINS))
                await until(lambda n=n: len(h.posts) > n, 20)
            await until(lambda: call._voices._lesson.outcome == learn.LEARNED, 20)
            assert here() == asked
            line.close()

    run(go())


# ── the app, and waiting for her name ──

def test_the_app(nas, house, enrolled, monkeypatch):  # noqa: F811
    async def go():
        async with Desk(house) as d:
            switch(nas)
            c = await d.client()
            c.say(tone(1.8, ROBINS)[::3].tobytes())
            await until(lambda: d.h.posts and here())
            sam = await d.client("sam")                               # it isn't on for him
            sam.say(tone(1.8, ROBINS)[::3].tobytes())
            await until(lambda: any(thread == "sam" for _, thread in d.h.posts))
            await until(lambda: not keep._jobs)

    run(go())
    # In real time a busy machine can hear a pause in it, and make two of it.
    assert {(r["client"], r["person"], r["mode"], r["text"]) for r in records()} == {
        ("app", "robin", "conversation", house.posts[0][0])}


def test_the_app_as_it_is_on_the_phone(nas, console, enrolled):  # noqa: F811
    """It sends its sentences to /api/voice/stream and calls them "conversation" (alice-ios, Wire.final)."""
    def says(hz=ROBINS, mode="conversation"):
        with console.websocket_connect("/api/voice/stream") as ws:
            assert ws.receive_json()["type"] == "settings"
            ws.send_json({"type": "start", "id": "a"})
            ws.send_bytes(pcm(hz=hz).tobytes())
            ws.send_json({"type": "final", "id": "a", "meta": {"mode": mode, "cut": "words"}})
            while (got := ws.receive_json())["type"] != "final":
                assert got["type"] == "partial"
        return got["result"]

    del console.headers["origin"]
    assert says()["text"]
    [rec] = records()
    assert (rec["client"], rec["person"], rec["mode"]) == ("app", "robin", "conversation")
    got = np.frombuffer(samples(sound_of(rec)), "<i2").astype(int)
    assert np.abs(got - pcm()).max() <= 1
    for not_kept in (dict(mode="fireside"), dict(mode="table"), dict(hz=KATES)):
        says(**not_kept)
    console.person = "kate"                                           # signed in herself: it isn't on for her
    says(hz=KATES)
    console.person = "robin"
    switch(nas, people=())
    says()
    # And where it isn't kept for good, nothing is, as before: not in the clip log either.
    assert len(records()) == 1 and not clips.CLIPS_DIR.exists() and not clips.people_dir().exists()


def test_while_she_waits_for_her_name(nas, house, enrolled, monkeypatch, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(waiting, "after_s", lambda _p: (1.0, ("robin",)))
    written = []
    real = clips._write_600
    monkeypatch.setattr(clips, "_write_600", lambda p, data: (written.append(data), real(p, data))[1])

    async def go():
        async with Desk(house, "It's three.", quick=True) as d:
            switch(nas)
            c = await d.client()
            talk = d.talk()

            async def they_say(text, secs=2.5, hz=ROBINS):
                monkeypatch.setenv("ALICE_CONSOLE_VOICE_FAKE_TEXT", text)
                c.say(tone(secs, hz)[::3].tobytes())
                await until(lambda: not c.mic)
                await asyncio.sleep(2.0)
                await until(lambda: not talk._finals and not keep._jobs)

            await until(lambda: c.states[-1] == "waiting")
            await they_say(SECRET)
            await they_say("Alice told me about " + SECRET)
            await they_say("Alice what is the time", hz=KATES)        # not hers to be called by
            await they_say("Alice are you listening")                 # an answer, but it stays asleep
            assert talk.waiting and not kept.BUFFER.exists() and not written and not talk._unsure
            await they_say("Alice what is the time")
            await until(lambda: d.h.posts and here())
            assert [r["text"] for r in records()] == ["Alice what is the time"]
            talk._after_s = 60
            await c.tell(type="wake")
            await until(lambda: not talk.waiting)
            await they_say("and tomorrow")                            # awake: a conversation like any other
            await until(lambda: len(records()) == 2)
            talk._after_s = 1.0
            await until(lambda: c.states[-1] == "waiting", 20)
            await they_say(SECRET)
            assert len(records()) == 2 and not talk._unsure

    simulated_time.run(go(), 120)
    assert not any(b"birthday" in x for x in written) and "birthday" not in caplog.text


# ── what people are told ──

def test_the_places_that_say_nothing_is_kept_still_say_so():
    """If one of these changes, look again at what is kept (docs/components/kept_audio.md lists them)."""
    root = Path(main.__file__).resolve().parents[3]
    for file, words in (("apps/alice-console/backend/conversation/waiting.py", "I don't keep anything else you say."),
                        ("apps/alice-console/backend/calls/learn.py", "I've kept a voiceprint, no recording."),
                        ("web_components/alice_chat/src/alice-chat.js", "and no audio is kept.")):
        assert words in (root / file).read_text()
