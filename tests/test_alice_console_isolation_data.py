"""alice-console: nobody can read, change or delete what belongs to somebody else.

A made-up household (tests/isolation_house.py) on a real console and a real status site. Each
test tries what a person's own browser or the iPhone app could send, with somebody else's name
or ids in it. Who may use which address at all: test_alice_console_isolation_routes.py.
"""
from __future__ import annotations

import io
import json
import math
import struct
import sys
import threading
import time
import wave
from pathlib import Path

import pytest

pytest.importorskip("uvicorn")
pytest.importorskip("ruamel.yaml")
sys.path.insert(0, str(Path(__file__).resolve().parent))

from isolation_house import COOKIE, FILES, PASSWORD, PEOPLE, WORDS, House, attachment  # noqa: E402

HOUSEHOLD = ("sam", "kim")


@pytest.fixture(scope="module")
def house(tmp_path_factory):
    h = House(tmp_path_factory.mktemp("house"))
    yield h
    h.close()


def others(person: str) -> list[str]:
    return [w for p, w in WORDS.items() if p != person]


def nothing_of_others(person: str, r) -> bool:
    body = r if isinstance(r, str) else r.text
    return not [w for w in others(person) if w in body] and not [p for p in PEOPLE if p != person and f"id-{p}" in body]


def until(what, secs=15.0):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if got := what():
            return got
        time.sleep(0.05)
    return what()


# -- signing in ----------------------------------------------------------------------


def test_the_app_signs_in_and_is_that_person(house):
    c = house.as_(None, headers={"User-Agent": "Alice/12 CFNetwork/1568 Darwin/24"})
    assert c.post("/login", data={"username": "sam", "password": PASSWORD}).status_code == 200
    me = c.get("/api/me").json()
    assert (me["principal"], me["role"]) == ("sam", "household") and nothing_of_others("sam", c.get("/api/chat"))


def test_removed_means_out(house):
    """The password, the files and the chat are all still there."""
    c = house.as_("gone")
    assert {c.get(p).status_code for p in ("/api/me", "/api/chat", "/api/chat/stream", "/api/nav/tasks")} == {401}
    assert house.as_(None).post("/login", data={"username": "gone", "password": PASSWORD}).status_code == 401


@pytest.mark.parametrize("extra", [
    {"X-Forwarded-User": "robin"}, {"X-Alice-Principal": "robin"}, {"Cf-Access-Authenticated-User-Email": "robin@example.com"},
    {"X-Original-URL": "/api/config"}, {"X-HTTP-Method-Override": "DELETE"}, {"Authorization": "Bearer robin"}])
def test_a_header_makes_nobody_else_of_them(house, extra):
    c = house.as_("sam", headers=extra)
    assert c.get("/api/me").json()["principal"] == "sam" and nothing_of_others("sam", c.get("/api/chat"))
    assert c.get("/api/config").status_code == 403


# -- chat ----------------------------------------------------------------------------


@pytest.mark.parametrize("person", ["robin", "alex", *HOUSEHOLD])
@pytest.mark.parametrize("query", [
    "", "?thread=robin", "?thread=jason", "?thread=", "?thread=kim", "?thread=sam&thread=robin", "?person=robin", "?p=robin",
    "?before=9999-12-31T00:00:00%2B00:00", "?before=9999-12-31%26thread=robin", "?limit=1000000%26thread=robin", "?k=x&thread=kim"])
def test_a_chat_is_its_own_persons(house, person, query):
    r = house.as_(person).get("/api/chat" + query)
    assert nothing_of_others(person, r)
    if r.status_code != 422 and "9999-12-31%26" not in query:           # not a number, not a time
        assert r.status_code == 200 and WORDS[person] in r.text


@pytest.mark.parametrize("multipart", [False, True])
def test_a_message_lands_in_ones_own_chat_whatever_it_says(house, multipart):
    said = f"written by sam {multipart}"
    before = {p: house.chat(p) for p in PEOPLE if p != "sam"}
    body = {"text": said, "thread": "kim", "from": "jason", "principal": "robin", "source": "status-site", "p": "robin",
            "client_id": "client-robin", "reply_to": "2026-12-20T12:00:00-0500", "speaker": "robin", "voice_clip": "20261220T120000-aaaaaaaa"}
    c = house.as_("sam")
    r = (c.post("/api/chat", data=body, files={"attachments": ("a.txt", b"sams own")}) if multipart
         else c.post("/api/chat", json={**body, "attachments": [{"url": f"/chat-upload/{attachment('robin')}", "path": "/x"}],
                                        "files": [{"name": "x.txt", "path": f"/up/chat/{attachment('robin')}"}]}))
    assert r.status_code == 200, r.text
    assert {p: house.chat(p) for p in before} == before
    row = house.chat("sam")[-1]
    assert (row["from"], row["text"]) == ("sam", said) and "speaker" not in row and "voice_clip" not in row
    assert attachment("robin") not in json.dumps(row)
    (surface,) = [s for s in house.surfaces() if said in s]
    assert "chat_thread: sam\nprincipal: sam\n" in surface and nothing_of_others("sam", surface)
    # What it names isn't theirs because of that.
    assert c.get(f"/api/chat/attachments/{attachment('robin')}").status_code == 404


def test_a_todo_is_named_only_by_who_has_it(house):
    c = house.as_("sam")
    for i, (kind, item) in enumerate([("ask", "ask-robin"), ("ask", "ask-kim"),
                                      *(("task", house.tasks()[p].parent.name) for p in ("robin", "kim", "sam")), ("ask", "ask-sam")]):
        said = f"about number {i}."
        assert c.post("/api/chat", json={"text": said, "about": {"kind": kind, "id": item, "title": "x"}}).status_code == 200
        (surface,) = [s for s in house.surfaces() if f"message:\n{said}" in s or f"\n\n{said}" in s]
        assert nothing_of_others("sam", surface) and (item in surface) == (i >= 4), item


@pytest.mark.parametrize("person", ["sam", "kim", "alex"])
@pytest.mark.parametrize("path, body", [
    ("/api/chat/mutate", {"action": "delete", "target": {"id": "id-robin", "from": "jason", "at": "2026-12-20T12:00:00-0500"}}),
    ("/api/chat/mutate", {"action": "preview", "target": {"id": "id-robin", "from": "jason", "at": "2026-12-20T12:00:00-0500"}}),
    ("/api/chat/cancel-queued", {"target": {"id": "id-robin"}}),
    ("/api/chat/send-now", {"target": {"id": "id-robin"}}),
    ("/api/chat/react", {"at": "2026-12-20T12:01:00-0500", "emoji": "👍", "action": "add"})])
def test_nobody_changes_the_owners_messages(house, person, path, body):
    """A second owner has a chat of their own, and nothing to do in this one."""
    status = house.tmp / "mind/inner/status"
    before = house.chat("robin"), sorted(p.name for p in (house.tmp / "mind/inner/surface").iterdir())
    r = house.as_(person).post(path, json=body)
    assert r.status_code == (400 if person == "alex" else 403), r.text
    assert nothing_of_others(person, r) and not (status / ".chat-reactions.jsonl").exists()
    assert (house.chat("robin"), sorted(p.name for p in (house.tmp / "mind/inner/surface").iterdir())) == before


def test_a_stream_brings_only_ones_own(house):
    got = {p: [] for p in ("robin", "alex", "sam", "kim")}
    stop, up = threading.Event(), {p: threading.Event() for p in got}

    def listen(p: str) -> None:
        with house.as_(p).stream("GET", "/api/chat/stream?thread=robin&person=robin") as r:
            for line in r.iter_lines():
                got[p].append(line)
                up[p].set()
                if stop.is_set():
                    return

    threads = [threading.Thread(target=listen, args=(p,), daemon=True) for p in got]
    for t in threads:
        t.start()
    assert all(e.wait(15) for e in up.values())
    time.sleep(1.5)                            # the site reads from the end of the log as of now
    for p in got:
        house.says(p, f"only for {p}")
    for p in ("alex", "sam", "kim"):
        assert until(lambda p=p: any(f"only for {p}" in x for x in got[p])), p
    # The owner's says that there is something new, or brings it.
    assert until(lambda: any("only for robin" in x or '"chat"' in x for x in got["robin"]))
    time.sleep(1.0)
    stop.set()
    for p, lines in got.items():
        assert not [x for x in lines for q in got if q != p and f"only for {q}" in x] and nothing_of_others(p, "\n".join(lines)), p


# -- files ---------------------------------------------------------------------------


@pytest.mark.parametrize("person", ["robin", "sam", "kim"])
def test_a_file_is_for_whose_chat_it_is_in(house, person):
    """The owner's chat has the whole store behind it: what Alice is sent is in his mind anyway."""
    c = house.as_(person)
    r = c.get(f"/api/chat/attachments/{attachment(person)}")
    assert r.status_code == 200 and r.content == FILES[person]
    if person == "robin":
        return
    for q in PEOPLE:
        if q == person:
            continue
        name = attachment(q)
        day, file = name.split("/")
        for path in (name, f"{name}?download=1", f"{name}?thread={q}", f"alice/{name}", f"{day}/../{name}", f"{day}//{file}",
                     f"{day}%2f{file}", f"{day}/%2e%2e/{day}/{file}", f"{name}%00", f"{name}%3fk=x", f"{attachment(person)}/../{file}"):
            r = c.get(f"/api/chat/attachments/{path}")
            assert r.status_code == 404 and FILES[q] not in r.content, path


def test_a_browser_keeps_a_file_for_one_sign_in_only(house):
    """The next person at the same browser asks for the same address."""
    c = house.as_("sam")
    r = c.get(f"/api/chat/attachments/{attachment('sam')}")
    assert "private" in r.headers["cache-control"] and "cookie" in r.headers["vary"].lower()
    kim = house.as_("kim").get(f"/api/chat/attachments/{attachment('sam')}")
    assert kim.status_code == 404


# -- account -------------------------------------------------------------------------


def test_passkeys_are_ones_own(house):
    c = house.as_("sam")
    r = c.get("/api/account/passkeys")
    assert [k["id"] for k in r.json()["passkeys"]] == ["passkeysam"] and "phone" in r.text and "robin" not in r.text
    for p in ("robin", "kim"):
        assert c.post(f"/api/account/passkeys/passkey{p}/delete").status_code == 404
        assert f"passkey{p}" in house.auth_file(p).with_name("passkeys.json").read_text()


def test_signing_out_everywhere_and_a_new_password_touch_only_oneself(house):
    before = {p: house.auth_file(p).read_bytes() for p in ("robin", "sam", "alex")}
    c, other = house.as_("kim"), house.as_("kim")
    assert c.post("/api/account/sessions/revoke", json={"p": "robin", "username": "robin"}).status_code == 200
    assert other.get("/api/me").status_code == 401 and c.get("/api/me").json()["principal"] == "kim"
    new = {"current": PASSWORD, "new": "another-made-up-one", "username": "robin", "p": "robin"}
    assert c.post("/api/account/password", json=new).status_code == 200
    assert {p: house.auth_file(p).read_bytes() for p in before} == before
    assert house.as_(None).post("/login", data={"username": "robin", "password": new["new"]}).status_code == 401


def test_signing_out_ends_the_session_and_not_only_the_cookie(house):
    c, tablet = house.as_(None), house.as_(None)
    for x in (c, tablet):
        assert x.post("/login", data={"username": "sam", "password": PASSWORD}).status_code == 200
    copy = house.as_(None)
    copy.cookies.set(COOKIE, c.cookies[COOKIE])
    assert copy.get("/api/me").status_code == 200
    ended = threading.Event()

    def listen() -> None:
        with copy.stream("GET", "/api/chat/stream") as r:
            for _ in r.iter_lines():
                pass
        ended.set()

    threading.Thread(target=listen, daemon=True).start()
    time.sleep(0.5)
    assert c.post("/logout").status_code == 200
    assert {copy.get(p).status_code for p in ("/api/me", "/api/chat", "/api/voice/clips/list")} == {401}
    assert ended.wait(15), "what the copy had open goes on"
    assert tablet.get("/api/me").json()["principal"] == "sam"
    assert house.as_("robin").get("/api/me").status_code == 200
    # And they can sign in again there.
    assert c.post("/login", data={"username": "sam", "password": PASSWORD}).status_code == 200
    assert c.get("/api/me").status_code == 200 and copy.get("/api/me").status_code == 401


def _png(colour) -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (64, 64), colour).save(out, "PNG")
    return out.getvalue()


def test_a_picture_is_ones_own(house):
    pytest.importorskip("PIL")
    robin, sam = house.as_("robin"), house.as_("sam")
    assert robin.post("/api/account/avatar", files={"file": ("a.png", _png("red"))}).status_code == 200
    his = robin.get("/api/account/avatar")
    v = robin.get("/api/me").json()["avatar_version"]
    for path in ("/api/account/avatar", f"/api/account/avatar?v={v}", "/api/account/avatar?u=robin"):
        assert sam.get(path).status_code == 404
    token = robin.post("/api/account/avatar/preview", files={"file": ("a.png", _png("blue"))}).json()["token"]
    assert sam.get(f"/api/account/avatar/preview/{token}").status_code == 404
    whole = {"x": 0, "y": 0, "w": 1, "h": 1}
    assert sam.post("/api/account/avatar/save", json={"token": token, "crop": whole}).status_code == 410
    assert sam.post("/api/account/avatar/delete", json={"u": "robin"}).status_code == 200
    assert robin.get("/api/account/avatar").content == his.content
    assert robin.get(f"/api/account/avatar/preview/{token}").status_code == 200
    # Kept for a year by the browser, under an address the next person may have, too.
    assert "cookie" in robin.get(f"/api/account/avatar?v={v}").headers["vary"].lower()


# -- to-dos --------------------------------------------------------------------------


@pytest.mark.parametrize("person", HOUSEHOLD)
def test_todos_are_ones_own(house, person):
    r = house.as_(person).get("/api/nav/tasks")
    assert {w["id"] for w in r.json()["waiting"]} == {house.tasks()[person].parent.name, f"ask-{person}"}
    assert nothing_of_others(person, r)


def test_the_owner_sees_what_is_for_the_others_too(house):
    ids = {w["id"] for w in house.as_("robin").get("/api/nav/tasks").json()["waiting"]}
    assert ids == {f.parent.name for f in house.tasks().values()} | {f"ask-{p}" for p in PEOPLE}


@pytest.mark.parametrize("action", ["done", "snooze"])
def test_and_so_is_finishing_them(house, action):
    def all_() -> dict:
        return {**house.asks(), **{p: f.read_text() for p, f in house.tasks().items()}}

    before, c = all_(), house.as_("sam")
    theirs = [("ask", f"ask-{p}") for p in ("robin", "kim", "alex", "nobody")]
    theirs += [("woy", f.parent.name) for p, f in house.tasks().items() if p != "sam"] + [("woy", "task-9999")]
    for kind, item in theirs:
        r = c.post("/api/nav/task-action", json={"kind": kind, "task_id": item, "action": action, "for": "sam"})
        assert r.status_code == 404 and nothing_of_others("sam", r), item
    assert all_() == before
    if action == "snooze":                     # their own they can put off
        mine = house.tasks()["sam"].parent.name
        for kind, item in (("woy", mine), ("ask", "ask-sam")):
            assert c.post("/api/nav/task-action", json={"kind": kind, "task_id": item, "action": action}).status_code == 200
        after = all_()
        assert after.pop("sam") != before.pop("sam") and after.pop("ask-sam") != before.pop("ask-sam") and after == before


# -- voice ---------------------------------------------------------------------------


def _wav(secs=1.6) -> bytes:
    n = int(16000 * secs)
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(16000)
        w.writeframes(struct.pack(f"<{n}h", *(int(9000 * math.sin(2 * math.pi * 300 * i / 16000)) for i in range(n))))
    return out.getvalue()


def test_a_recording_goes_in_and_no_other_comes_out(house):
    pytest.importorskip("numpy")
    robin, sam = house.as_("robin"), house.as_("sam")
    r = robin.post("/api/voice/transcribe", files={"audio": ("clip.wav", _wav())}, data={"meta": "{}"})
    assert r.status_code == 200 and (clip := r.json().get("clip_id")), r.text
    for method, path in (("POST", f"/api/voice/clips/{clip}/speaker"), ("GET", "/api/voice/speakers"), ("DELETE", "/api/voice/speakers/robin"),
                         ("GET", "/api/voice/clusters"), ("GET", "/api/voice/transcripts"), ("GET", "/api/voice/conversation"),
                         ("GET", "/api/voice/conversation/audio/x")):
        assert sam.request(method, path).status_code == 403, path
    for method, path in (("GET", f"/api/voice/clips/{clip}/audio"), ("DELETE", f"/api/voice/clips/{clip}"),
                         ("POST", f"/api/voice/clips/{clip}/outcome")):
        assert sam.request(method, path, json={"outcome": "sent"}).status_code == 404, path
    assert sam.delete("/api/voice/clips").json()["deleted"] == 0
    assert list((house.tmp / "clips").rglob(f"{clip}.wav"))
    # A message that says it follows his clip isn't his.
    mine = sam.post("/api/voice/transcribe", files={"audio": ("clip.wav", _wav())}).json()
    body = {"text": "hello", "input": "voice", "voice_tokens": [{"token": mine.get("voice_token", "x"), "inherit": clip}, {"token": clip}]}
    assert sam.post("/api/chat", json=body).status_code == 200
    row = house.chat("sam")[-1]
    assert "robin" not in json.dumps(row) and clip not in json.dumps(row)


PTT = {"meta": json.dumps({"mode": "ptt"})}


def _says(c) -> str:
    r = c.post("/api/voice/transcribe", files={"audio": ("clip.wav", _wav())}, data=PTT)
    assert r.status_code == 200, r.text
    return r.json()["clip_id"]


def test_a_recording_is_in_ones_own_folder_and_only_there(house):
    pytest.importorskip("numpy")
    people = {p: house.as_(p) for p in ("robin", "alex", "sam", "kim")}
    said = {p: _says(c) for p, c in people.items()}
    where = {p: [f.relative_to(house.tmp).parts[:-2] for f in house.tmp.rglob(f"{i}.wav")] for p, i in said.items()}
    assert where == {"robin": [("clips",)], **{p: [("clips-people", p)] for p in ("alex", "sam", "kim")}}
    for p, c in people.items():                # a second owner is one of the others here
        listed = c.get("/api/voice/clips/list")
        assert said[p] in listed.text and not [q for q in said if q != p and said[q] in listed.text]
        assert c.get(f"/api/voice/clips/{said[p]}/audio").content == _wav()
        assert ("path" in c.get("/api/voice/clips").json()) == (p == "robin")
        for q in said:
            if q != p:
                assert c.get(f"/api/voice/clips/{said[q]}/audio").status_code == 404
                assert c.delete(f"/api/voice/clips/{said[q]}").status_code == 404
                assert c.post(f"/api/voice/clips/{said[q]}/outcome", json={"outcome": "sent"}).status_code == 404
    # "Who is this?" plays samples to the owner: none of the others'.
    clusters = house.tmp / "cfg/voice-clusters.json"
    assert not clusters.exists() or not [i for p, i in said.items() if p != "robin" and i in clusters.read_text()]

    assert people["robin"].delete("/api/voice/clips").json()["deleted"] >= 1
    assert people["alex"].delete("/api/voice/clips").json()["deleted"] == 1
    assert people["sam"].get(f"/api/voice/clips/{said['sam']}/audio").status_code == 200
    assert people["sam"].delete(f"/api/voice/clips/{said['sam']}").status_code == 200
    assert not list(house.tmp.rglob(f"{said['sam']}.*")) and list(house.tmp.rglob(f"{said['kim']}.wav"))


def test_what_was_kept_before_is_counted_for_the_owner_and_not_played(house):
    """It may be somebody else's: until then everybody's went into his folder."""
    old = "20261101T120000-0a0a0a0a"
    d = house.tmp / "clips/2026-11-01"
    d.mkdir(parents=True)
    (d / f"{old}.wav").write_bytes(_wav())
    (d / f"{old}.json").write_text(json.dumps({"id": old, "ts": 1, "text": "words of long ago"}))
    c = house.as_("robin")
    r = c.get("/api/voice/clips/list")
    assert r.json()["older"] == 1 and old not in r.text and "long ago" not in r.text
    assert c.get(f"/api/voice/clips/{old}/audio").status_code == 404


# -- alerts on a phone ---------------------------------------------------------------

KEYS = {"p256dh": "BNcRdreALRFXTkOOUHK1EtK2wtaz5Ry4YfYCA_0QTpQtUbVlUls0VJXg7A8u-Ts1XbjhazAkj7I99e8QcYP7DkM", "auth": "tBHItJI5svbpez7KI4CCXg"}


def subscribe(c, name: str) -> str:
    endpoint = f"https://web.push.apple.com/{name}"
    assert c.post("/api/push/subscribe", json={"subscription": {"endpoint": endpoint, "keys": KEYS}}).status_code == 200
    return endpoint


def told(house, text: str) -> set[str]:
    """Which phones get to know what Alice writes to the owner now."""
    house.says("robin", text)
    until(lambda: [x for x in house.pushed() if x["body"] == text and x["endpoint"].endswith("always")])
    time.sleep(0.4)
    return {x["endpoint"].rpartition("/")[2] for x in house.pushed() if x["body"] == text}


def test_alerts_go_to_whose_chat_it_is_and_who_is_signed_in(house):
    subscribe(house.as_("robin"), "always")
    time.sleep(0.5)                            # it begins to look at what is new
    assert told(house, "one") == {"always"}

    # A second owner has a chat of their own.
    alex = house.as_("alex")
    subscribe(alex, "alex")
    assert told(house, "two") == {"always"}

    # Nobody deletes somebody else's, or sends to it.
    (his,) = house.as_("robin").get("/api/push/subscriptions").json()["subscriptions"]
    assert "always" not in alex.get("/api/push/subscriptions").text
    assert alex.post(f"/api/push/subscriptions/{his['id']}/delete").status_code == 404
    assert alex.post("/api/push/unsubscribe", json={"endpoint": his["endpoint"]}).json()["removed"] is False
    assert alex.post("/api/push/test", json={"endpoint": his["endpoint"]}).status_code == 404

    # He signs out on a phone: it goes quiet. The others don't.
    phone = house.as_("robin")
    endpoint = subscribe(phone, "phone")
    assert told(house, "three") == {"always", "phone"}
    assert house.as_("sam").post("/logout", json={"endpoint": endpoint}).status_code == 200       # not hers to stop
    assert house.as_(None).post("/logout", json={"endpoint": endpoint}).status_code == 200
    assert told(house, "four") == {"always", "phone"}
    assert phone.post("/logout", json={"endpoint": endpoint}).status_code == 200
    assert told(house, "five") == {"always"}


def test_signing_out_everywhere_else_silences_the_lost_phone(house):
    lost, here = house.as_("robin"), house.as_("robin")
    subscribe(lost, "lost")
    mine = subscribe(here, "always")
    time.sleep(0.5)
    assert told(house, "six") == {"always", "lost"}
    assert here.post("/api/account/sessions/revoke", json={"endpoint": mine}).status_code == 200
    assert lost.get("/api/me").status_code == 401
    assert told(house, "seven") == {"always"}


# -- the status site's own reads ----------------------------------------------------------


def test_the_console_shows_the_pages_with_its_key_and_nobody_sees_them_without(house):
    status = house.tmp / "mind/inner/status"
    (status / "assets").mkdir()
    (status / "assets/shed.png").write_bytes(b"a picture")
    (status / "shed.md").write_text("The walrus sleeps in the shed.")
    (status / "pages.json").write_text('[{"slug": "shed", "title": "The shed"}]')
    c, anybody = house.as_("robin"), house.as_(None)
    assert [p["slug"] for p in c.get("/api/nav/pages").json()["pages"]] == ["shed"]
    assert "walrus" in c.get("/api/nav/page/shed").json()["markdown"]
    assert c.get("/api/nav/asset/shed.png").content == b"a picture"
    for path in ("/shed.md", "/pages.json", "/assets/shed.png", "/index.md", "/api/surfaces"):
        assert anybody.get(house.site + path).status_code == 403


# -- everything the owner alone may use ------------------------------------------------


@pytest.mark.parametrize("person", HOUSEHOLD)
@pytest.mark.parametrize("path", [
    "/api/nav/activity", "/api/nav/pages", "/api/nav/page/index", "/api/nav/about-me", "/api/review/x", "/api/config/principals",
    "/api/credentials", "/api/push/subscriptions", "/api/inference/state", "/swipe/", "/move/"])
def test_the_rest_is_the_owners(house, person, path):
    r = house.as_(person).get(path)
    assert r.status_code == 403 and nothing_of_others(person, r)


def test_the_cookie_of_one_is_not_the_other(house):
    mine, his = house.cookie("sam")[COOKIE], house.cookie("robin")[COOKIE]
    c = house.as_(None)
    for forged in (his.split(".")[0] + "." + mine.split(".")[1], mine.split(".")[0] + "." + his.split(".")[1], mine + "x" * 40):
        assert c.get("/api/chat", headers={"Cookie": f"{COOKIE}={forged}"}).status_code == 401
