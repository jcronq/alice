"""The words of private calls (apps/alice-console/backend/calls/kept.py): who gets them back, and that
nobody else gets a word, a number or a hint. Everything said here is invented.

``ORCHID`` and ``HARBOUR`` are in what was private."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.test_alice_console_principals import (  # noqa: F401
    JASON_PW, LAN, _add_katie, _client, _cookie_for, _FakeStatusSite, _katie_session, _login, home, main, pr)
from backend.calls import kept  # noqa: E402
from backend.calls.private import SAID  # noqa: E402

HIS = "Please put the orchid seeds next to the harbour map."
HERS = "The orchid seeds are next to the harbour map now."
TALK = "talk-" + "ab" * 16
AT = "2026-12-21T01:00:00+0000"
SCRIPT = Path(main.__file__).resolve().parents[1] / "scripts" / "import_private_call.py"


def words_in(what) -> bool:
    text = (what if isinstance(what, str) else json.dumps(what)).lower()
    return "orchid" in text or "harbour" in text


def rows(person="jason", **more):
    return [{"id": "r1", "client_id": "call-1", "from": person, "at": AT, "text": SAID, "voice_mode": "call", "input": "voice", **more},
            {"id": "r2", "from": "alice", "at": AT, "text": SAID, "kind": "reply", "in_reply_to": AT, "by": "quick"},
            {"id": "r3", "from": person, "at": AT, "text": "Typed as ever."}]


@pytest.fixture
def store(tmp_path):
    k = kept.Kept(tmp_path / "share" / "private-calls")
    k.put("jason", TALK, "call-1", HIS, "them")
    k.put("jason", TALK, "r2", HERS, "alice")
    return k


# -- the store ---------------------------------------------------------------------


def test_only_this_user_can_open_it(store, tmp_path):
    os.chmod(tmp_path / "share/private-calls", 0o755)           # somebody has opened it up
    store.put("jason", TALK, "x", "More.", "them")
    for p in (tmp_path / "share/private-calls").rglob("*"):
        assert p.stat().st_mode & 0o777 == (0o700 if p.is_dir() else 0o600), p
    assert (tmp_path / "share/private-calls").stat().st_mode & 0o777 == 0o700


def test_a_password_said_in_private_is_kept_nowhere(tmp_path):
    """These words don't pass the status site, which cuts it out of every other message. What Alice says stays."""
    from core import secret_net

    value = "made-up-Zq7vT4nK9wX2"
    k = kept.Kept(tmp_path / "words", clean=secret_net.clean)
    k.put("jason", TALK, "call-1", f"the nas password is {value} thanks", "them")
    k.put("jason", TALK, "r2", "the wifi password is Sunflower-42", "alice")
    k.owe("jason", TALK, "call-1", {"text": f"the nas password is {value}", "theirs": True, "before": [f"password: {value}"], "heard": "Yes."})
    files = [p.read_text() for p in (tmp_path / "words").rglob("*.jsonl")]
    assert files and not any(value in f for f in files) and any("Sunflower-42" in f for f in files)
    real = k.owed("jason", "call-1")
    assert real["text"] == f"the nas password is {secret_net.MARK}" and real["theirs"] is True and value not in str(real)
    (in_memory := kept.Kept(None, clean=secret_net.clean)).owe("jason", TALK, "x", {"text": f"password: {value}"})
    assert value not in str(in_memory.owed("jason", "x"))


def test_the_console_cuts_them_unless_it_is_switched_off(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "STATUS_KEY_FILE", tmp_path / "key")
    said = "the nas password is made-up-Zq7vT4nK9wX2"
    assert main._KEPT._clean == main._without_secrets and "made-up" not in main._without_secrets({"text": said})["text"]
    (tmp_path / "secret-net").write_text("off")
    assert main._without_secrets(said) == said


def test_the_words_go_back_in_place_for_their_owner(store):
    mine, hers = rows(), rows()
    assert store.fill("jason", mine) and [r["text"] for r in mine] == [HIS, HERS, "Typed as ever."]
    assert [r.get("private_call") for r in mine] == [TALK, TALK, None] and mine[0]["private"] and "private" not in mine[2]
    assert not store.fill("katie", hers) and [r["text"] for r in hers] == [SAID, SAID, "Typed as ever."]
    assert not any("private_call" in r for r in hers)


def test_nothing_but_the_marker_is_replaced(store):
    changed = [{**r, "text": r["text"] + "!"} for r in rows()]
    before = json.dumps(changed)
    assert not store.fill("jason", changed) and json.dumps(changed) == before
    odd = [None, 3, "x", {}, {"text": None}, {"text": SAID}]
    assert not store.fill("jason", odd)


def test_a_quote_of_it_is_filled_like_the_message(store):
    r = [*rows(), {"id": "r4", "from": "jason", "at": "later", "text": "Which ones?", "reply_to": AT, "reply_quote": SAID}]
    store.fill("jason", r)
    assert words_in(r[-1]["reply_quote"])
    long = kept.Kept(store._folder)
    long.put("jason", TALK, "r2", "word " * 100, "alice")
    long.fill("jason", r2 := [*rows()[1:2], {"at": "l", "text": "?", "reply_to": AT, "reply_quote": SAID}])
    assert len(r2[-1]["reply_quote"]) <= kept.QUOTE and r2[-1]["reply_quote"].endswith("…")


@pytest.mark.parametrize("person", ["../jason", "jason/..", "", ".", "..", "/etc", "ja son", "jason\n"])
def test_a_name_is_no_path(store, person):
    r = rows()
    assert not store.fill(person, r) and store.calls(person) == [] and store.owed(person, "call-1") is None
    store.put(person, TALK, "k", HIS, "them")
    assert not any(p.name != "jason" for p in store._folder.iterdir())


@pytest.mark.parametrize("call", ["../../x", "talk-", "TALK-abcdefab", "talk-abcdefab/../y", ""])
def test_nor_is_a_call(store, call):
    store.put("jason", call, "k", "Something.", "them")
    assert store.delete("jason", call) and len(store.calls("jason")) == 1


@pytest.mark.parametrize("trouble", ["not set", "in the mind", "not a folder", "somebody else's", "link"])
def test_without_a_folder_the_marker_stays_and_calls_go_on(tmp_path, monkeypatch, caplog, trouble):
    folder, never = tmp_path / "words", ()
    if trouble == "not set":
        folder = None
    elif trouble == "in the mind":
        never, folder = (tmp_path / "mind",), tmp_path / "mind/inner/words"
        folder.mkdir(parents=True)
    elif trouble == "not a folder":
        folder.write_text("")
    elif trouble == "link":
        (tmp_path / "elsewhere").mkdir()
        folder.symlink_to(tmp_path / "elsewhere")
    else:
        monkeypatch.setattr(kept.os, "getuid", lambda: 4242)
    k = kept.Kept(folder, never_in=never)
    k.put("jason", TALK, "call-1", HIS, "them")
    k.owe("jason", TALK, "call-1", {"text": HIS})
    r = rows()
    assert not k.fill("jason", r) and r[0]["text"] == SAID and k.calls("jason") == []
    assert k.owed("jason", "call-1") == {"text": HIS}           # she still hears it: from memory
    k.told("jason", "call-1")
    assert k.owed("jason", "call-1") is None
    assert not any(words_in(p.read_text()) for p in tmp_path.rglob("*") if p.is_file())
    assert not words_in(caplog.text) and "jason" not in caplog.text


def test_a_broken_line_costs_only_itself(store):
    path = store._folder / "jason" / f"{TALK}.jsonl"
    with path.open("ab") as fh:
        fh.write(b'{"id": "r9", "te\xff')
    store.put("jason", TALK, "r3", "After the crash.", "alice")
    store.fill("jason", r := [*rows()[:2], {"id": "r3", "text": SAID}])
    assert [x["text"] for x in r] == [HIS, HERS, "After the crash."]


def test_she_gets_the_words_of_a_message_until_she_is_done_with_it(store, monkeypatch):
    store.owe("jason", TALK, "call-1", {"text": HIS})
    again = kept.Kept(store._folder)                            # the console was restarted
    assert again.owed("jason", "call-1") == {"text": HIS} and again.owed("katie", "call-1") is None
    now = time.time()
    monkeypatch.setattr(kept.time, "time", lambda: now + kept.OWED_S + 5)
    assert again.owed("jason", "call-1") is None and again.of_calls("jason", [TALK]) == {}
    monkeypatch.undo()
    again.told("jason", "call-1")
    assert store.owed("jason", "call-1") is None and store.fill("jason", rows())      # he sees it as before


def test_and_those_of_a_call_until_its_minutes_are_written(store):
    assert store.of_calls("jason", [TALK, "talk-00000000"]) == {"call-1": HIS, "r2": HERS} and store.of_calls("katie", [TALK]) == {}
    store.done("jason", [TALK])
    assert store.of_calls("jason", [TALK]) == {} and store.fill("jason", rows())


def test_deleting(store):
    other = "talk-" + "cd" * 16
    store.put("jason", other, "r7", HERS, "alice")
    store.put("katie", TALK, "r1", "Hers alone.", "them")
    assert [(c["id"], c["messages"]) for c in store.calls("jason")] == [(other, 1), (TALK, 2)] and not words_in(store.calls("jason"))
    store.forget("jason", "r2")
    r = rows()
    store.fill("jason", r)
    assert [x["text"] for x in r[:2]] == [HIS, SAID]
    assert store.delete("jason", TALK)
    assert not store.fill("jason", rows()) and [c["id"] for c in store.calls("jason")] == [other]
    assert store.delete("jason") and store.calls("jason") == [] and store.calls("katie")
    assert not any(words_in(p.read_text()) for p in store._folder.rglob("*") if p.is_file())


# -- the console: who is signed in ---------------------------------------------------


class Site(_FakeStatusSite):
    """Every chat there is has a private call in it, under the very same ids."""

    async def get(self, path, params=None, headers=None, **kw):
        self.headers = headers or {}
        r = await super().get(path, params, **kw)
        person = (params or {}).get("thread") or "jason"
        r.json = lambda: {"messages": rows(person)}
        return r


@pytest.fixture
def site(home, store, monkeypatch, tmp_path):  # noqa: F811
    from unittest.mock import AsyncMock

    s = Site()
    monkeypatch.setattr(main, "_chat_client", AsyncMock(return_value=s))
    monkeypatch.setattr(main, "_status_key", lambda: "test-key")
    monkeypatch.setattr(main, "CHAT_MODE", "statussite")
    monkeypatch.setattr(main, "CHAT_STATUS_DIR", tmp_path)
    monkeypatch.setattr(main, "_KEPT", store)
    main._HISTORY_INFLIGHT.clear()
    for name, who in ((".chat.jsonl", "jason"), (".chat-katie.jsonl", "katie")):
        (tmp_path / name).write_text("".join(json.dumps(r) + "\n" for r in rows(who)))
    return s


def jason(home, **kw):  # noqa: F811
    c = _client(**kw)
    assert _login(c, "jason", JASON_PW).status_code == 200
    return c


def texts(r):
    assert r.status_code == 200, r.text
    return [m["text"] for m in r.json()["messages"]]


def test_he_sees_the_whole_call(home, site):  # noqa: F811
    c = jason(home)
    assert texts(c.get("/api/chat")) == texts(c.get("/api/chat?private=1&limit=40")) == [HIS, HERS, "Typed as ever."]
    assert texts(c.get("/api/chat?before=2027-01-01T00:00:00Z")) == [HIS, HERS, "Typed as ever."]
    assert site.headers == {"X-Status-Key": "test-key"} and "test-key" not in c.get("/api/chat").text


def test_another_login_gets_nothing(home, site):  # noqa: F811
    _add_katie(home["dir"])
    k = _katie_session(home)
    for path in ("/api/chat", "/api/chat?private=1", "/api/chat?thread=jason&private=1", "/api/chat?thread=&private=1", "/api/calls/private"):
        r = k.get(path)
        assert r.status_code == 200 and not words_in(r.text) and TALK not in r.text and "private_call" not in r.text, path
    assert k.get("/api/calls/private").json() == {"calls": []}
    for body in ({"id": TALK}, {"all": True}, {"id": TALK, "person": "jason"}):
        assert k.post("/api/calls/private/delete", json=body).status_code == 200
    assert texts(jason(home).get("/api/chat"))[:2] == [HIS, HERS]          # nothing of his was deleted


def test_nor_does_another_owner(home, site):  # noqa: F811
    """There is no view for administrators."""
    _add_katie(home["dir"])
    (home["dir"] / "principals.yaml").write_text(
        "principals:\n  jason: {role: owner, primary: true}\n  katie: {role: owner}\n")
    pr.REGISTRY.clear()
    c = _client()
    c.cookies.set(main.SESSION_COOKIE, _cookie_for(home["dir"], "katie"))
    assert c.get("/api/me").json()["role"] == "owner"
    for path in ("/api/chat?private=1", "/api/calls/private", "/api/config", "/api/nav/activity", "/api/voice/clips"):
        assert not words_in(c.get(path).text), path


def test_and_whoever_isnt_signed_in(home, site):  # noqa: F811
    c = _client()
    for m, path in (("GET", "/api/chat"), ("GET", "/api/chat?private=1"), ("GET", "/api/chat/stream?private=1"),
                    ("GET", "/api/calls/private"), ("POST", "/api/calls/private/delete")):
        r = c.request(m, path, json={"all": True} if m == "POST" else None)
        assert r.status_code == 401 and not words_in(r.text) and len(r.text) < 100, path
    assert not words_in(c.get("/healthz").text)
    assert site.calls == []


def test_a_page_from_before_this_gets_the_marker(home, site):  # noqa: F811
    """With its loudspeaker on it would read the words aloud, like any new answer."""
    c = jason(home)
    browser = {"User-Agent": "Mozilla/5.0 (iPhone)"}
    assert texts(c.get("/api/chat", headers=browser)) == [SAID, SAID, "Typed as ever."]
    assert texts(c.get("/api/chat?private=1", headers=browser))[:2] == [HIS, HERS]
    assert texts(c.get("/api/chat?limit=40", headers={"User-Agent": "Alice/1 CFNetwork/1 Darwin/25"}))[:2] == [HIS, HERS]


def test_the_chat_is_there_whatever_happens_to_the_words(home, site, monkeypatch):  # noqa: F811
    monkeypatch.setattr(main._KEPT, "_all", lambda _p: 1 / 0)
    assert texts(jason(home).get("/api/chat")) == [SAID, SAID, "Typed as ever."]


@pytest.mark.parametrize("person", ["jason", "katie"])
def test_the_stream(home, site, monkeypatch, person):  # noqa: F811
    """The same frames for both, in his own stream and in hers."""
    _add_katie(home["dir"])
    s = {"p": person, "u": person}
    frame = b"data: " + json.dumps({"type": "chat.message", "row": rows(person)[1]}).encode() + b"\n\n"

    class R:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            pass

        async def aiter_bytes(self):
            yield b": hello\n\n" + frame

    class C:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            pass

        def stream(self, *_a, **_kw):
            return R()

    async def go(request=None):
        r = await main.chat_stream(_s=s, request=request)
        return b"".join([x async for x in r.body_iterator]).decode()

    monkeypatch.setattr(main.httpx, "AsyncClient", C)
    monkeypatch.setattr(main, "CHAT_TRACE", False)
    out = asyncio.run(go())
    assert words_in(out) is (person == "jason") and '"chat.message"' in out

    class Old:
        query_params, headers = {}, {"user-agent": "Mozilla/5.0"}

    assert not words_in(asyncio.run(go(Old())))


def test_an_answer_to_a_private_message_quotes_only_the_marker(home, site):  # noqa: F811
    c = jason(home)
    for reply_to, quote, kept_out in ((AT, HERS[:30] + "…", True), ("2020-01-01T00:00:00+0000", HERS[:30] + "…", True),
                                      ("2020-01-01T00:00:00+0000", "Something else", False)):
        assert c.post("/api/chat", json={"text": "Which?", "reply_to": reply_to, "reply_quote": quote,
                                         "reply_label": "Alice, 8:00 PM"}).status_code == 200
        body = site.calls[-1][2]
        assert not words_in(body) and body["reply_quote"] == (SAID if kept_out else quote)


@pytest.mark.parametrize("target", [{"id": "r2"}, {"client_id": "call-1"}, {"id": "r1", "client_id": "call-1"}])
def test_its_words_dont_go_out_as_something_typed(home, site, monkeypatch, target):  # noqa: F811
    c, asked = jason(home), []
    monkeypatch.setattr("web_components.alice_chat.history_ops.run", lambda **kw: asked.append(kw["body"]) or {"ok": True})
    for body in ({"action": "edit", "text": HIS}, {"action": "rewind"}, {"action": "preview", "op": "edit"}, {"action": "preview"},
                 {"action": "rewind", "op": "delete"}):
        r = c.post("/api/chat/mutate", json={**body, "target": {**target, "from": "jason", "at": AT, "text": HIS}})
        assert r.status_code == 409 and not words_in(r.text) and asked == []
    assert c.post("/api/chat/mutate", json={"action": "delete", "target": target}).status_code == 200
    assert len([t for t in texts(c.get("/api/chat")) if words_in(t)]) == 1           # that one is gone for good


def test_he_deletes_one_call_or_all(home, site):  # noqa: F811
    c, other = jason(home), "talk-" + "cd" * 16
    main._KEPT.put("jason", other, "x", HIS, "them")
    assert {x["id"] for x in c.get("/api/calls/private").json()["calls"]} == {TALK, other}
    for wrong in ({}, {"all": "yes"}, {"id": 3}, [], None):
        assert c.post("/api/calls/private/delete", json=wrong).status_code == 400
    assert c.post("/api/calls/private/delete", json={"id": TALK}).status_code == 200
    assert texts(c.get("/api/chat")) == [SAID, SAID, "Typed as ever."]
    assert [x["id"] for x in c.get("/api/calls/private").json()["calls"]] == [other]
    assert c.post("/api/calls/private/delete", json={"all": True}).status_code == 200
    assert c.get("/api/calls/private").json() == {"calls": []}


# -- one call from before ------------------------------------------------------------


def imported(tmp_path, chat, hers, *more, to="words"):
    (tmp_path / "chat.jsonl").write_text("".join(json.dumps(r) + "\n" for r in chat))
    (tmp_path / "hers.json").write_text(json.dumps(hers))
    r = subprocess.run([sys.executable, str(SCRIPT), "--person", "jason", "--chat", str(tmp_path / "chat.jsonl"),
                        "--hers", str(tmp_path / "hers.json"), "--to", str(tmp_path / to), *more], capture_output=True, text=True, timeout=60)
    assert not words_in(r.stdout + r.stderr)
    return r


def originals():
    return [{"id": "a1", "client_id": "call-a1", "from": "jason", "at": "2026-12-21T20:00:00-0500", "text": HIS, "voice_mode": "call"},
            {"id": "a2", "from": "alice", "at": "2026-12-21T20:00:05-05:00", "text": SAID, "in_reply_to": "x"},
            {"id": "a3", "from": "jason", "at": "2026-12-21T20:00:09-0500", "text": "And the other one?", "voice_mode": "call"},
            {"id": "a4", "from": "alice", "at": "2026-12-21T20:00:10-05:00", "text": "…"},
            {"id": "a5", "from": "alice", "at": "2026-12-21T20:00:15-05:00", "text": SAID, "cut": True}]


def test_the_import(tmp_path):
    live = [{**r, "text": SAID if r["text"] != "…" else "…"} for r in originals()]
    (tmp_path / "live.jsonl").write_text("".join(json.dumps(r) + "\n" for r in live))
    args = originals(), [HERS, "By the harbour …"], "--log", str(tmp_path / "live.jsonl")
    r = imported(tmp_path, *args)
    assert r.returncode == 0 and "Nothing was written" in r.stdout and not (tmp_path / "words").exists()
    assert "5 messages: 2 of theirs, 3 of hers" in r.stdout and "5 of them, 4 with the marker" in r.stdout
    for _ in range(2):                                          # a second time changes nothing
        assert imported(tmp_path, *args, "--write").returncode == 0
        k = kept.Kept(tmp_path / "words")
        assert k.fill("jason", shown := json.loads(json.dumps(live)))
        assert [x["text"] for x in shown] == [HIS, HERS, "And the other one?", "…", "By the harbour …"]
        [call] = k.calls("jason")
        assert time.strftime("%Y-%m-%d %H:%M", time.gmtime(call["began"])) == "2026-12-22 01:00"
        assert k.of_calls("jason", [call["id"]]) == {}          # not for her
        assert not k.fill("katie", json.loads(json.dumps(live)))
    assert {p.stat().st_mode & 0o777 for p in (tmp_path / "words").rglob("*.jsonl")} == {0o600}


@pytest.mark.parametrize("chat, hers", [
    (originals(), [HERS]), (originals(), [HERS] * 3), (originals(), []), (originals(), {"a": HERS}), (originals(), [HERS, ""]),
    (originals(), [HERS, 3]), ([], []), ([{"from": "jason", "text": HIS}], []), ([{**originals()[0], "text": SAID}], [])])
def test_an_import_that_doesnt_fit_writes_nothing(tmp_path, chat, hers):
    r = imported(tmp_path, chat, hers, "--write")
    assert r.returncode == 1 and "Nothing was written" in r.stderr and not (tmp_path / "words").exists()
