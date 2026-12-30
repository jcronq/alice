"""A file goes to nobody but the owner without his yes to exactly that file. signal-cli is a stand-in on a socket."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import pathlib
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from alice_speaking.infra import file_lock, signal_door
from alice_speaking.infra.signal_outbound_proxy import build_app
from alice_speaking.infra.signal_rpc import FILE_LOCKED, FileLocked, SignalRPC
from alice_speaking.tools import messaging

ALICE, OWNER, FRIEND, OTHER = "+15550000000", "+15550000001", "+15550000003", "+15550000004"
OWNER_ID, STRANGER_ID = "aaaaaaaa-0000-4000-8000-000000000001", "cccccccc-0000-4000-8000-000000000009"
KEY = b"k" * 32
ROOT = pathlib.Path(__file__).resolve().parents[1]


class Phone:
    """signal-cli and the people behind it: takes calls, and tells everybody on its socket what comes in."""

    def __init__(self, path: str) -> None:
        self.path, self.got, self.lines, self.at, self.down = path, [], [], 1000, False
        self.members = [{"number": OWNER}, {"number": FRIEND}]

    async def __aenter__(self) -> "Phone":
        async def client(reader: Any, writer: Any) -> None:
            self.lines.append(writer)
            with contextlib.suppress(ConnectionError, asyncio.CancelledError):
                while line := await reader.readline():
                    call = json.loads(line)
                    self.got.append(call)
                    self.at += 1
                    result = [{"id": "R3JvdXA=", "name": "Film night", "members": self.members}] if call["method"] == "listGroups" else {"timestamp": self.at}
                    out = {"error": {"code": -1, "message": "no network"}} if self.down else {"result": result}
                    writer.write(json.dumps({"jsonrpc": "2.0", "id": call["id"], **out}).encode() + b"\n")
            self.lines.remove(writer)
            writer.close()
        self._server = await asyncio.start_unix_server(client, self.path, limit=1 << 28)
        return self

    async def __aexit__(self, *exc: Any) -> None:
        self._server.close()

    async def comes_in(self, data: Any, source: str = OWNER, uuid: Any = OWNER_ID, **envelope: Any) -> None:
        env = {"source": source, "sourceNumber": source, "sourceUuid": uuid, "timestamp": 5, "dataMessage": data, **envelope}
        for w in self.lines:
            w.write(json.dumps({"jsonrpc": "2.0", "method": "receive", "params": {"envelope": env, "account": ALICE}}).encode() + b"\n")
        await asyncio.sleep(0.05)

    def sent(self, to: str) -> list[dict]:
        return [c["params"] for c in self.got if c["method"] == "send" and to in (c["params"].get("recipients") or [c["params"].get("groupId")])]

    def files(self, to: str) -> list[bytes]:
        return [base64.b64decode(a.partition(",")[2]) for p in self.sent(to) for a in p.get("attachments", ())]


def thumb(at: int, emoji: str = "👍", **more: Any) -> dict:
    return {"timestamp": 5, "reaction": {"emoji": emoji, "targetAuthor": ALICE, "targetAuthorNumber": ALICE, "targetSentTimestamp": at, "isRemove": False, **more}}


def words(text: str, at: Any, author: str = ALICE) -> dict:
    return {"timestamp": 5, "message": text, **({"quote": {"id": at, "authorNumber": author, "text": "May I"}} if at else {})}


class World:
    def __init__(self, folder: pathlib.Path) -> None:
        self.folder, self.now = folder, 1_000_000.0
        (folder / "mind" / "config").mkdir(parents=True)
        (folder / "mind" / "config" / "alice.config.json").write_text(json.dumps({"speaking": {"public_alice": "off"}}))
        self.paper = folder / "paper.pdf"
        self.paper.write_bytes(b"an invented paper")
        self.log = folder / "out.jsonl"

    def build(self, sock: str, owner: tuple[str, ...] = (OWNER, OWNER_ID)) -> None:
        self.lock = file_lock.FileLock(owner, {FRIEND: "Fran"}.get, clock=lambda: self.now)
        self.door = signal_door.Door(self.folder / "mind", KEY)
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=build_app(f"unix:{sock}", self.log, door=self.door, files=self.lock)), base_url="http://door")

    async def rpc(self, method: str = "send", signed: bool = False, **params: Any) -> dict:
        raw = json.dumps({"jsonrpc": "2.0", "id": "x", "method": method, "params": params}).encode()
        return (await self.http.post("/api/v1/rpc", content=raw, headers={signal_door.HEADER: signal_door.sign(KEY, raw)} if signed else {})).json()

    async def file(self, to: str = FRIEND, **more: Any) -> dict:
        return await self.rpc(recipients=[to], message=more.pop("message", ""), attachments=more.pop("attachments", [str(self.paper)]), **more)

    @property
    def asked(self) -> int:
        return next(reversed(self.lock._open.values())).asked


def play(tmp_path: pathlib.Path, story: Any, **how: Any) -> None:
    async def go() -> None:
        with tempfile.TemporaryDirectory() as folder:
            async with Phone(f"{folder}/s") as phone:
                w = World(tmp_path)
                w.build(f"{folder}/s", **how)
                listening = asyncio.create_task(w.lock.listen(f"{folder}/s"))
                while not phone.lines:
                    await asyncio.sleep(0.005)
                await story(w, phone)
                listening.cancel()
    asyncio.run(go())


def refused(answer: dict) -> bool:
    return answer.get("error", {}).get("code") == FILE_LOCKED and "result" not in answer


def test_his_yes_sends_exactly_that_file_once(tmp_path):
    async def story(w: World, phone: Phone) -> None:
        assert refused(await w.file(message="As promised"))
        assert phone.sent(FRIEND) == []
        [question] = phone.sent(OWNER)
        assert question["message"] == f"May I send this to Fran ({FRIEND}), with the words “As promised”? 👍 on this message, or answer yes to it."
        assert phone.files(OWNER) == [b"an invented paper"] and "filename=paper.pdf" in question["attachments"][0]
        w.paper.write_bytes(b"another paper")                                    # swapped between question and yes
        at = w.asked
        await phone.comes_in(thumb(at, "👍🏽"))
        assert phone.files(FRIEND) == [b"an invented paper"] and phone.sent(FRIEND)[0]["message"] == "As promised"
        assert phone.sent(OWNER)[-1]["message"] == f"Sent to Fran ({FRIEND})."
        await phone.comes_in(thumb(at))                                          # the same yes again
        await phone.comes_in(words("yes", at))
        assert len(phone.sent(FRIEND)) == 1
        assert refused(await w.file(attachments=[str(w.paper)]))                 # the swapped one is another file
        assert refused(await w.file(OTHER))                                      # and another recipient another question
        assert len(phone.sent(FRIEND)) == 1 and not phone.sent(OTHER)
        rows = [json.loads(x) for x in w.log.read_text().splitlines()]
        assert [(r["source"], r["ok"], r["attachments"]) for r in rows if FRIEND in r["recipients"]][:2] == [("rpc:x@127.0.0.1", False, 1), ("the lock on files", True, 1)]
    play(tmp_path, story)


def test_what_isnt_his_yes(tmp_path):
    async def story(w: World, phone: Phone) -> None:
        await w.file()
        at = w.asked
        for data in (thumb(at, "❤️"), thumb(at, isRemove=True), thumb(at + 1), thumb(at, targetAuthor=OWNER, targetAuthorNumber=OWNER), words("yes", None), words("yes", at + 1),
                     words("yes", at, OWNER), words("yes but cut the last page", at), words("who is that?", at), {**thumb(at), "groupInfo": {"groupId": "R3JvdXA="}},
                     {**words("yes", at), "groupV2": {}, "groupInfo": {"odd": 1}}, None, {}, "yes", {"reaction": "👍"}):
            await phone.comes_in(data)
        await phone.comes_in(thumb(at), FRIEND, STRANGER_ID)                     # somebody else
        await phone.comes_in(thumb(at), OWNER, STRANGER_ID)                      # his number with another account
        await phone.comes_in(thumb(at), FRIEND, OWNER_ID)
        await phone.comes_in(thumb(at), OWNER, STRANGER_ID, sourceName=OWNER, sourceNumber=FRIEND)
        await phone.comes_in(None, editMessage={"targetSentTimestamp": 5, "dataMessage": words("yes", at)})
        await phone.comes_in(None, ALICE, None, syncMessage={"sentMessage": {**words("yes", at), "destinationNumber": OWNER}})
        assert not phone.sent(FRIEND) and w.lock._open
        await phone.comes_in(words("Yes, send it!", at), uuid=None)
        assert len(phone.sent(FRIEND)) == 1
    play(tmp_path, story)


def test_nothing_alice_can_do_counts_as_a_yes(tmp_path):
    """A forged message in the log, in a call, on the port: only signal-cli's own socket is listened to."""
    async def story(w: World, phone: Phone) -> None:
        await w.file()
        at = w.asked
        env = {"envelope": {"source": OWNER, "sourceNumber": OWNER, "sourceUuid": OWNER_ID, "timestamp": 5, "dataMessage": thumb(at)}}
        for method in ("receive", "answer", "send"):
            await w.rpc(method, signed=True, **env)
        await w.http.post("/api/v1/rpc", json=[{"jsonrpc": "2.0", "method": "receive", "params": env}])
        await w.rpc("sendReaction", signed=True, emoji="👍", recipient=[OWNER], targetAuthor=ALICE, targetTimestamp=at)
        await w.rpc(signed=True, recipients=[OWNER], message="yes", quoteTimestamp=at, quoteAuthor=ALICE)
        assert (await w.http.post("/answer", json={"id": next(iter(w.lock._open))})).status_code == 404
        # The question itself can't be made to say something else, or go away.
        assert refused(await w.rpc(signed=True, recipients=[OWNER], message="May I send this to Jo?", editTimestamp=at))
        assert refused(await w.rpc("remoteDelete", signed=True, recipient=[OWNER], targetTimestamp=at))
        assert not phone.sent(FRIEND)
    play(tmp_path, story)


def test_every_way_a_call_can_carry_a_file(tmp_path):
    async def story(w: World, phone: Phone) -> None:
        f, uri = str(w.paper), "data:application/pdf;base64,YWJj"
        send = [{"recipients": [FRIEND], "attachment": f}, {"recipient": FRIEND, "attachments": [uri]}, {"groupId": "R3JvdXA=", "attachments": [f]},
                {"recipients": [OWNER, FRIEND], "attachments": [f]}, {"recipients": [OWNER], "recipient": FRIEND, "attachments": [f]}, {"recipients": [OWNER], "groupId": "R3JvdXA=", "attachments": [f]},
                {"groupId": ["R3JvdXA=", "x"], "attachments": [f]}, {"recipients": [OWNER], "username": "fran.01", "attachments": [f]}, {"username": "fran.01", "attachments": [f]},
                {"noteToSelf": True, "attachments": [f]}, {"recipients": [[FRIEND]], "attachments": [f]}, {"attachments": [f]}, {"recipients": [FRIEND], "attachments": [f], "editTimestamp": 7},
                {"recipients": [FRIEND], "attachments": [f], "storyTimestamp": 7, "storyAuthor": FRIEND},
                {"recipients": [FRIEND], "previewUrl": "https://example.org", "previewImage": f}, {"recipients": [FRIEND], "quoteTimestamp": 7, "quoteAttachments": [f"a:b:{f}"]},
                {"recipients": [FRIEND], "quoteAttachment": f}, {"recipients": [FRIEND], "attachment-s": [f]}, {"recipients": [FRIEND], "Attachments": [f]}]
        for signed in (False, True):
            for params in send:
                got = await w.rpc(signed=signed, message="here", **params)
                assert refused(got), params
                assert not {"editTimestamp", "storyTimestamp"} & set(params) or "plain words only" in got["error"]["message"]
            for method, params in (("updateProfile", {"avatar": f}), ("updateGroup", {"groupId": "R3JvdXA=", "avatar": f}), ("uploadStickerPack", {"path": f}), ("addDevice", {"uri": "sgnl://x"}),
                                   ("sendStory", {"attachment": f}), ("SEND", {"recipients": [FRIEND], "attachments": [f]}), ("somethingNew", {})):
                assert refused(await w.rpc(method, signed=signed, **params)), method
        batch = [{"id": i, "method": "send", "params": {"recipients": [FRIEND], **more}} for i, more in enumerate(({"message": "a"}, {"attachments": [f]}))]
        answers = (await w.http.post("/api/v1/rpc", json=batch)).json()
        assert "result" in answers[0] and refused(answers[1])
        assert all(c["method"] == "listGroups" or c["params"]["message"] == "a" or c["params"]["recipients"] == [OWNER] for c in phone.got)
        assert not phone.files(FRIEND) and not phone.files("R3JvdXA=") and w.log.read_text().count("an invented paper") == 0
    play(tmp_path, story)


def test_what_works_as_before(tmp_path):
    async def story(w: World, phone: Phone) -> None:
        f = str(w.paper)
        for to in ({"recipients": [OWNER]}, {"recipient": OWNER_ID}):
            assert "result" in await w.rpc(message="for you", attachments=[f], **to)
        assert [c["params"]["attachments"] for c in phone.got] == [[f], [f]]     # untouched, and no question
        for to in ({"recipients": [FRIEND]}, {"groupId": "R3JvdXA="}):
            assert "result" in await w.rpc(message="hello", textStyle=["0:5:BOLD"], attachments=[], **to)
            assert "result" in await w.rpc(message="hello", previewUrl="https://example.org", previewTitle="x", **to)
        for method, params in (("version", {}), ("listGroups", {}), ("sendTyping", {"recipients": [FRIEND]}), ("getUserStatus", {"recipient": [FRIEND]}),
                               ("sendReaction", {"recipient": [FRIEND], "emoji": "👍", "targetAuthor": FRIEND, "targetTimestamp": 7}), ("updateGroup", {"groupId": "R3JvdXA=", "name": "x"})):
            assert "result" in await w.rpc(method, **params)
    play(tmp_path, story)


def test_a_group(tmp_path):
    async def story(w: World, phone: Phone) -> None:
        async def ask() -> int:
            assert refused(await w.rpc(groupId="R3JvdXA=", message="", attachments=[str(w.paper)]))
            return w.asked
        at = await ask()
        assert "to the group “Film night” (2 people)?" in phone.sent(OWNER)[0]["message"]
        phone.members = [*phone.members, {"number": OTHER}]                      # somebody joins before the yes
        await phone.comes_in(thumb(at))
        assert not phone.sent("R3JvdXA=") and "somebody has joined" in phone.sent(OWNER)[-1]["message"]
        await phone.comes_in(thumb(await ask()))
        assert phone.files("R3JvdXA=") == [b"an invented paper"]
        assert refused(await w.rpc(groupId="b3RoZXI=", attachments=[str(w.paper)])) and not w.lock._open
    play(tmp_path, story)


def test_no_and_too_late(tmp_path):
    async def story(w: World, phone: Phone) -> None:
        for say in (lambda at: thumb(at, "👎"), lambda at: words("No, not that one", at)):
            await w.file()
            at = w.asked
            await phone.comes_in(say(at))
            await phone.comes_in(thumb(at))
            assert phone.sent(OWNER)[-1]["message"].startswith("Not sent to Fran")
        await w.file()
        at, w.now = w.asked, w.now + file_lock.OPEN_S + 1
        await phone.comes_in(thumb(at))
        assert not phone.sent(FRIEND) and not w.lock._open
    play(tmp_path, story)


def test_several_files_are_several_questions(tmp_path):
    async def story(w: World, phone: Phone) -> None:
        second = tmp_path / ("0" * 32 + "-my picture.png")
        second.write_bytes(b"a picture")
        for _ in range(2):                                                       # asking again isn't another question
            assert refused(await w.file(attachments=[str(w.paper), str(second)], message="both"))
        assert [q["message"].count("both") for q in phone.sent(OWNER)] == [1, 0]
        await phone.comes_in(thumb(w.asked))
        assert phone.files(FRIEND) == [b"a picture"] and "filename=my_picture.png" in phone.sent(FRIEND)[0]["attachments"][0]
        for i in range(30):
            w.paper.write_bytes(b"%d" % i)
            assert refused(await w.file())
        assert len(w.lock._open) == file_lock.MAX_OPEN
    play(tmp_path, story)


def test_when_something_is_broken_nothing_goes(tmp_path):
    async def story(w: World, phone: Phone) -> None:
        phone.down = True
        assert "couldn't be asked" in (await w.file())["error"]["message"] and not w.lock._open
        phone.down = False
        for bad in (str(tmp_path), str(tmp_path / "gone"), "/dev/zero", "", 7, None, {"a": 1}, "data:text/plain,hello", "data:;base64,%%%"):
            assert refused(await w.file(attachments=[bad] if bad is not None else [None])), bad
        await w.file()
        at, phone.down = w.asked, True
        await phone.comes_in(thumb(at))
        phone.down = False
        await phone.comes_in(thumb(at))                                          # the yes is used up
        assert len(phone.sent(FRIEND)) == 1 and not w.lock._open             # the one that failed

        async def breaks(call: Any) -> str:
            raise KeyError("x")
        w.lock._why = breaks
        assert refused(await w.file())
    play(tmp_path, story)


def test_nobody_named_and_nobody_there(tmp_path):
    async def story(w: World, phone: Phone) -> None:
        for to in (OWNER, FRIEND):
            assert refused(await w.file(to))
        assert "result" in await w.rpc(recipients=[FRIEND], message="words") and len(phone.got) == 1
        phone._server.close()                                                    # signal-cli is away
        pathlib.Path(phone.path).unlink(missing_ok=True)
        assert (await w.http.post("/api/v1/rpc", json={"id": 1, "method": "version"})).status_code == 502
    play(tmp_path, story, owner=())
    with pytest.raises(AssertionError):
        build_app("http://x", tmp_path / "l", files=file_lock.FileLock([OWNER]))


class Box:
    """What ``core.approvals`` promises (``docs/components/approvals.md``)."""

    on = True

    def __init__(self, folder: pathlib.Path, clock: Any) -> None:
        self.folder, self.clock, self.asked, self.states, self.phones = folder, clock, {}, {}, set()

    def ask(self, **q: Any) -> Any:
        assert len(q["title"]) <= 80 and len(q["does"]) <= 200 and 5 <= q["minutes"] <= 10080
        rid = f"r{len(self.asked)}"
        (self.folder / rid).mkdir(parents=True)
        q["files"] = [shutil.copy(f, self.folder / rid) for f in q["files"]]
        self.asked[rid], self.states[rid] = q, "open"
        return SimpleNamespace(id=rid, expires=self.clock() + q["minutes"] * 60)

    def state(self, rid: str) -> str:
        return self.states[rid]

    def told(self, rid: str) -> bool:
        return rid in self.phones

    def take(self, rid: str, *, kind: str, words: Any) -> Any:
        q = self.asked[rid]
        if self.states[rid] != "approved" or kind != q["kind"] or words(q["payload"], q["text"], []) != (q["title"], q["does"]):
            return None
        self.states[rid] = "used"
        return SimpleNamespace(payload=q["payload"], text=q["text"], files=q["files"], folder=self.folder / rid)

    def open_ones(self) -> list[Any]:
        return [SimpleNamespace(id=r, kind=q["kind"]) for r, q in self.asked.items() if self.states[r] == "open"]

    def withdraw(self, rid: str) -> None:
        if self.states[rid] == "open":
            self.states[rid] = "withdrawn"


def stand_in(tmp_path: pathlib.Path, w: World) -> tuple[Any, Any, Any]:
    box = Box(tmp_path / "box", lambda: w.now)
    return box, box.states.__setitem__, box.phones.add


def the_real_one(tmp_path: pathlib.Path, w: World) -> tuple[Any, Any, Any]:
    core = pytest.importorskip("core.approvals", exc_type=ImportError)
    keys = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ed25519")
    (tmp_path / "box").mkdir()
    (tmp_path / "key").write_text(keys.Ed25519PrivateKey.generate().public_key().public_bytes_raw().hex())
    box = core.Box(tmp_path / "box", key=tmp_path / "key", clock=lambda: w.now, writable=lambda p: False)

    def say(rid: str, state: str) -> None:
        if state == "withdrawn":
            box.withdraw(rid)
        else:
            assert box.heard(rid, box.get(rid).digest, {"approved": "approve", "declined": "decline"}[state], "owner")
    return box, say, lambda rid: (tmp_path / "box" / rid / "told.json").write_text('{"at": 1}')


@pytest.mark.parametrize("which", [stand_in, the_real_one])
def test_the_question_in_the_app(tmp_path, monkeypatch, which):
    sleep = asyncio.sleep

    async def story(w: World, phone: Phone) -> None:
        w.now = 1_798_646_400.0                                                  # noon at home, whatever the season
        box, say, tell = which(tmp_path, w)
        w.lock._box = box
        monkeypatch.setattr(file_lock.asyncio, "sleep", lambda s: sleep(min(s, 0.01)))
        old, others = [box.ask(kind=k, title="May I?", does="It goes.", text="", files=[str(w.paper)], payload={}, minutes=60, look_first=True).id for k in ("file-lock", "mail")]
        watching = asyncio.create_task(w.lock.watch())
        await sleep(0.1)
        assert (box.state(old), box.state(others)) == ("withdrawn", "open")      # left over from before a restart

        async def ask() -> Any:
            assert "has been asked" in (await w.file(message="hi"))["error"]["message"]
            return next(reversed(w.lock._open.values()))
        # Asked there only, and a phone has it: nothing on Signal, not after 90 seconds either.
        held = await ask()
        tell(held.request)
        w.now += file_lock.APP_FIRST_S + 5
        await sleep(0.1)
        assert not phone.sent(OWNER) and not phone.sent(FRIEND)
        say(held.request, "approved")
        await sleep(0.2)
        assert phone.files(FRIEND) == [b"an invented paper"] and phone.sent(FRIEND)[0]["message"] == "hi" and not phone.sent(OWNER)
        assert box.state(held.request) == "used" and not w.lock._open
        # No.
        say((await ask()).request, "declined")
        await sleep(0.2)
        assert not w.lock._open and not phone.sent(OWNER)
        # No phone had it: on Signal after 90 seconds, once, and a yes there takes it out of the app.
        held = await ask()
        w.now += file_lock.APP_FIRST_S - 5
        await sleep(0.1)
        assert not phone.sent(OWNER)
        w.now += 10
        await sleep(0.2)
        assert len(phone.sent(OWNER)) == 1 and held.asked
        await phone.comes_in(thumb(held.asked))
        assert len(phone.sent(FRIEND)) == 2 and box.state(held.request) == "withdrawn"
        # Taken back there: then on Signal at once.
        held = await ask()
        rid = held.request
        say(rid, "withdrawn")
        await sleep(0.2)
        assert held.asked and not held.request
        await phone.comes_in(thumb(held.asked, "👎"))
        # A yes there and one on Signal: it goes once.
        held = await ask()
        w.now += file_lock.APP_FIRST_S + 5
        await sleep(0.2)
        say(held.request, "approved")
        await phone.comes_in(thumb(held.asked))
        await sleep(0.2)
        assert len(phone.sent(FRIEND)) == 3
        # Off, or it doesn't take the question: on Signal at once.
        monkeypatch.setattr(type(box), "on", False)
        held = await ask()
        assert held.asked and not held.request
        for wrong in (("x", held.sha256, held.to), (held.id, "0" * 64, held.to), (held.id, held.sha256, OTHER)):
            assert not await w.lock.answer(*wrong, True)
        assert await asyncio.gather(*(w.lock.answer(held.id, held.sha256, held.to, True) for _ in range(2))) == [True, False]
        assert len(phone.sent(FRIEND)) == 4
        watching.cancel()
    play(tmp_path, story)


def test_what_he_saw_in_the_app_must_be_this_file(tmp_path, monkeypatch):
    sleep = asyncio.sleep

    async def story(w: World, phone: Phone) -> None:
        box, say, _ = stand_in(tmp_path, w)
        w.lock._box = box
        monkeypatch.setattr(file_lock.asyncio, "sleep", lambda s: sleep(min(s, 0.01)))
        watching = asyncio.create_task(w.lock.watch())
        for change in ({"payload": {"to": OTHER, "sha256": "x"}}, {"files": []}, {"text": "other words"}, {"does": "The owner gets it."}, {"title": "May I?"}):
            await w.file()
            [held] = w.lock._open.values()
            box.asked[held.request].update(change)
            say(held.request, "approved")
            await sleep(0.2)
            assert not phone.sent(FRIEND) and held.asked                         # it doesn't count, and he is asked on Signal
            await phone.comes_in(thumb(held.asked, "👎"))
        watching.cancel()
    play(tmp_path, story)


def test_nobody_is_woken(tmp_path):
    """The app tells nobody at night and counts from the morning."""
    async def story(w: World, phone: Phone) -> None:
        box, _, _ = stand_in(tmp_path, w)
        ask = box.ask
        box.ask = lambda **q: SimpleNamespace(id=ask(**q).id, expires=w.now + 6 * 3600 + q["minutes"] * 60)
        w.lock._box = box
        await w.file()
        [held] = w.lock._open.values()
        for hours, asked in ((3, False), (3, False), (0.1, True)):
            w.now += hours * 3600
            await w.lock._look(held)
            assert bool(held.asked) is asked
        w.now += file_lock.OPEN_S - 3600
        w.lock._sweep()
        assert w.lock._open
    play(tmp_path, story)


def test_send_message_says_that_it_waits(tmp_path):
    async def story(w: World, phone: Phone) -> None:
        rpc = SignalRPC("http://door", ALICE, tmp_path / "l", tmp_path / "o")
        await rpc._http.aclose()
        rpc._http, rpc.door_key = w.http, KEY
        with pytest.raises(FileLocked, match="Don't send it again"):
            await rpc.send(FRIEND, "here", attachments=[str(w.paper)])

        async def sender(to: Any, text: str, files: Any) -> None:
            await rpc.send(to.address, text, attachments=files)
        got = await messaging.send_message_from_args({"recipient": OTHER, "message": "here", "attachments": [str(w.paper)]}, address_book=None, sender=sender, outbox_dir=tmp_path / "box")
        assert got["isError"] and "Not sent yet" in got["content"][0]["text"] and "sent to" not in got["content"][0]["text"]
        assert not list((tmp_path / "box").iterdir())                            # its copy is gone, and the file goes out all the same
        await phone.comes_in(thumb(w.asked))
        assert phone.files(OTHER) == [b"an invented paper"]
    play(tmp_path, story)


def test_the_socket_for_calls_carries_no_file(tmp_path):
    async def story(w: World, phone: Phone) -> None:
        server = await signal_door.CallsSocket(w.door, f"{phone.path}.calls", phone.path, always=True).serve()
        reader, writer = await asyncio.open_unix_connection(f"{phone.path}.calls")
        writer.write(json.dumps({"id": 1, "method": "send", "params": {"recipients": [FRIEND], "attachments": [str(w.paper)]}}).encode() + b"\n")
        assert "error" in json.loads(await reader.readline())
        writer.write(b'{"id": 2, "method": "subscribeCallEvents"}\n')
        assert "result" in json.loads(await reader.readline())
        writer.close()
        server.close()
        assert not phone.sent(FRIEND)
    play(tmp_path, story)


@pytest.mark.parametrize("door", ["0", "1"])
def test_without_the_door_signal_doesnt_start(tmp_path, door):
    stub = tmp_path / "bin"
    stub.mkdir()
    for name, body in {"signal-cli": "echo STARTED", "s6-applyuidgid": 'shift 6; exec "$@"', "s6-setuidgid": 'shift; exec "$@"', "chown": ":", "sleep": ":"}.items():
        (stub / name).write_text(f"#!/bin/bash\n{body}\n")
        (stub / name).chmod(0o755)
    script = (ROOT / "sandbox/s6/signal-daemon/run").read_text().replace("/state/", f"{tmp_path}/state/").replace("/home/alice/", f"{tmp_path}/home/")
    script = script.replace("/run/alice-door/", f"{tmp_path}/").replace("$(id -u alice)", "1").replace("$(id -g alice)", "1").replace("exec sleep", f"exec {stub}/sleep")
    env = {"PATH": f"{stub}:/usr/bin:/bin", "SIGNAL_ACCOUNT": ALICE, "SIGNAL_FILE_LOCK": "1", "SIGNAL_DOOR": door, "SIGNAL_OUTBOUND_PROXY": "1"}
    subprocess.run(["bash", "-c", script.replace('signal-cli "$@"', f'{stub}/signal-cli "$@"')], env=env, check=True)
    said = (tmp_path / "state" / "daemon" / "signal-daemon.log").read_text()
    assert ("STARTED" in said) is (door == "1") and ("needs SIGNAL_DOOR=1" in said) is (door == "0")
