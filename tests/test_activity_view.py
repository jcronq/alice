"""What each viewer gets to see of the live status line."""

from __future__ import annotations

import asyncio
import json
import os
import time
import urllib.error
import urllib.request

import pytest

from status_site.sources import activity as source
from tests.test_status_site_chat_shim import KEY, live_status_site  # noqa: F401
from web_components.alice_chat import activity_view as av

NOW = 1_766_300_000.0
WORKING = {
    "version": 1, "state": "working", "idle_since": None,
    "turn": {"base": "Answering you on Signal", "step": "Checking the power readings",
             "step_ended_at": None, "since": NOW - 60},
    "jobs": [{"text": "Fixing the MUD take button", "since": NOW - 600}],
}
IDLE = {"version": 1, "state": "idle", "turn": None, "idle_since": NOW - 30, "jobs": []}


def test_owner_sees_the_step_times_and_jobs():
    ev = av.build(WORKING, NOW, detailed=True, now=NOW)
    assert ev == {
        "type": "alice.activity", "state": "working", "text": "Checking the power readings",
        "now": NOW, "since": NOW - 60,
        "jobs": [{"text": "Fixing the MUD take button", "since": NOW - 600}],
    }


@pytest.mark.parametrize("doc,text", [(WORKING, "Working"), (IDLE, "Idle"),
                                      ({**WORKING, "turn": None}, "Working")])
def test_everyone_else_sees_one_word(doc, text):
    ev = av.build(doc, NOW, now=NOW)
    assert ev == {"type": "alice.activity", "state": doc["state"], "text": text, "now": NOW}


def test_finished_step_gives_way_to_the_turn():
    def text(ended):
        doc = {**WORKING, "turn": {**WORKING["turn"], "step_ended_at": ended}}
        return av.build(doc, NOW, detailed=True, now=NOW)["text"]

    assert text(NOW - 1) == "Checking the power readings"
    assert text(NOW - 10) == "Answering you on Signal"


def test_between_turns_the_jobs_are_the_news():
    one = {**WORKING, "turn": None}
    assert av.build(one, NOW, detailed=True, now=NOW)["text"] == "Fixing the MUD take button"
    private = {**one, "jobs": [{"text": "A background job", "since": NOW - 5}]}
    assert av.build(private, NOW, detailed=True, now=NOW)["text"] == "Working on a background job"
    two = {**one, "jobs": one["jobs"] * 2}
    ev = av.build(two, NOW, detailed=True, now=NOW)
    assert ev["text"] == "Working on 2 background jobs" and len(ev["jobs"]) == 2
    idle = av.build(IDLE, NOW, detailed=True, now=NOW)
    assert (idle["text"], idle["since"]) == ("Idle", NOW - 30)


@pytest.mark.parametrize("detailed", [True, False])
def test_stale_file_never_shows_old_activity(detailed):
    ev = av.build(WORKING, NOW, detailed=detailed, now=NOW + av.STALE_S + 1)
    assert (ev["state"], ev["text"]) == ("offline", "Alice isn't responding")
    assert "jobs" not in ev and "power" not in json.dumps(ev)
    assert ("since" in ev) is detailed


def test_clean_stop_reads_as_a_restart_first():
    doc = {**IDLE, "state": "stopped"}
    assert av.build(doc, NOW, detailed=True, now=NOW + 5)["text"] == "Alice is restarting"
    assert av.build(doc, NOW, detailed=True, now=NOW + 300)["text"] == "Alice isn't responding"


def test_missing_or_broken_file(tmp_path):
    path = tmp_path / "activity.json"
    assert av.read(path, detailed=True)["text"] == av.NOT_YET
    assert av.read(path)["text"] == ""
    for junk in ("{", "[]", '{"state": "??"}'):
        path.write_text(junk)
        for detailed in (True, False):
            assert av.read(path, detailed=detailed)["state"] == "unknown"


def test_feed_sends_changes_and_a_heartbeat(tmp_path, monkeypatch):
    path = tmp_path / "activity.json"
    path.write_text(json.dumps(IDLE))
    feed = av.Feed(path, detailed=True)
    assert feed.poll()["text"] == "Idle"
    assert feed.poll() is None
    path.write_text(json.dumps(WORKING))
    assert feed.poll()["text"] == "Checking the power readings"
    monkeypatch.setattr(av, "RESEND_S", 0.0)
    assert feed.poll()["text"] == "Checking the power readings"


# ── status site ──────────────────────────────────────────────────────


@pytest.fixture
def activity_file(tmp_path, monkeypatch):
    path = tmp_path / "state" / "activity.json"
    path.parent.mkdir()
    path.write_text(json.dumps(WORKING))
    monkeypatch.setenv("ALICE_WORKERS_FILE", str(path.with_name("workers.json")))
    assert source.file_path() == path
    return path


def _get(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, {}


def test_status_site_endpoint(live_status_site, activity_file):  # noqa: F811
    base, _ = live_status_site
    assert _get(f"{base}/api/activity")[0] == 403
    assert _get(f"{base}/api/activity?view=full")[0] == 403
    assert _get(f"{base}/api/activity?k=wrong&view=full")[0] == 403
    code, ev = _get(f"{base}/api/activity?k={KEY}")
    assert (code, ev["text"]) == (200, "Working") and "jobs" not in ev
    assert _get(f"{base}/api/activity?k={KEY}&view=full")[1]["text"] == "Checking the power readings"


def test_status_site_page_stream_is_generic(live_status_site, activity_file):  # noqa: F811
    base, _ = live_status_site
    with urllib.request.urlopen(f"{base}/api/chat/stream?k={KEY}", timeout=5) as r:
        line = b""
        while not line.startswith(b"data: "):
            line = r.readline()
    ev = json.loads(line[6:])
    assert (ev["type"], ev["text"]) == ("alice.activity", "Working")
    assert "power" not in line.decode() and "jobs" not in ev


# ── alice-console: per signed-in person ──────────────────────────────


@pytest.fixture
def console(tmp_path, monkeypatch):
    from tests.test_alice_console_chat_backends import main

    path = tmp_path / "inner" / "state" / "activity.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(WORKING))
    monkeypatch.setattr(main, "ALICE_MIND", tmp_path)
    monkeypatch.setattr(main, "_alice_alive", lambda: True)
    monkeypatch.setattr(main, "ACTIVITY_POLL_S", 0.02)
    P = main._principals.Principal
    people = {
        "jason": P("jason", "owner", "Jason", True),
        "katie": P("katie", "household", "Katie", False),
        "other": P("other", "owner", "Other", False),
    }
    monkeypatch.setattr(main, "_principals_map", lambda: people)
    main.activity_file = path
    return main


async def _frames(main, who, *, until, upstream_frames=()):
    async def upstream():
        yield b": hi\n\n"
        for f in upstream_frames:
            yield f
        await asyncio.sleep(30)

    out = []
    agen = main._with_link(upstream(), main._activity_feed({"p": who}))
    try:
        async with asyncio.timeout(5):
            async for f in agen:
                out.append(f)
                if until(out):
                    break
    finally:
        await agen.aclose()
    return [json.loads(f[6:]) for f in out if f.startswith(b"data: ")]


def _one(out):
    return b"alice.activity" in out[-1]


def _activity(evs):
    return [e for e in evs if e["type"] == "alice.activity"]


def test_console_owner_gets_detail_and_live_changes(console):
    def until(out):
        lines = [f for f in out if b"alice.activity" in f]
        if len(lines) == 1:
            console.activity_file.write_text(json.dumps(IDLE))
        return len(lines) >= 2

    evs = _activity(asyncio.run(_frames(console, "jason", until=until)))
    assert [e["text"] for e in evs] == ["Checking the power readings", "Idle"]


@pytest.mark.parametrize("who", ["katie", "other"])
def test_console_everyone_else_gets_one_word(console, who):
    evs = _activity(asyncio.run(_frames(console, who, until=_one)))
    assert [set(e) for e in evs] == [{"type", "state", "text", "now"}]
    assert evs[0]["text"] == "Working"


def test_console_drops_the_status_sites_own_line(console):
    foreign = b'data: {"type": "alice.activity", "state": "idle", "text": "Idle", "now": 1}\n\n'
    evs = asyncio.run(_frames(
        console, "jason", upstream_frames=(foreign, b'data: {"type": "chat.reset"}\n\n'),
        until=lambda out: b"chat.reset" in out[-1]))
    assert [e["type"] for e in evs] == ["console.link", "alice.activity", "chat.reset"]
    assert evs[1]["text"] == "Checking the power readings"


def test_console_says_when_the_daemon_is_gone(console):
    old = time.time() - 300
    os.utime(console.activity_file, (old, old))
    evs = _activity(asyncio.run(_frames(console, "jason", until=_one)))
    assert evs[0]["state"] == "offline" and "jobs" not in evs[0]
