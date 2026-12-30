"""Private mode on a call (alice_speaking/call_private.py), her daemon with a pretended console
and kernel: what a private turn may see, and that no log, status or chat has words of it.
Everything here is invented; ``SECRET`` is what must not get out."""
from __future__ import annotations

import asyncio
import json
import time
import types

import pytest

from alice_speaking import _dispatch as dispatch
from alice_speaking import call_private, soul
from alice_speaking.call_answer import SAID
from alice_speaking.infra.signal_rpc import SignalEnvelope
from alice_speaking.internal.chat_inject import ChatInject
from alice_speaking.transports.signal import SignalEvent, SignalTransport
from core.events import CapturingEmitter
from status_site import chat_status
from tests.test_signal_calls import (  # noqa: F401
    AT, OLIVE, PAT, Console, alice, book, folder, make, person, phone, settings, site, write)

SECRET = "The spare key hangs behind the blue marzipan barrel in the shed."
THEIRS = "Please remember that I want the fence painted green before the summer party."
CALL = "voice_mode: call\n"


class Alone(Console):
    """The console says that they are alone. ``real``: the words it hasn't written down."""

    def __init__(self, folder, taken=None, **kw):
        super().__init__(folder, **kw)
        self.taken = {"private": True, "real": {}} if taken is None else taken

    async def __aenter__(self):
        self.path.parent.mkdir(exist_ok=True)

        async def serve(r, w):
            self.asked.append(json.loads(await r.readline()))
            w.write(json.dumps({"ok": True, **self.taken}).encode() + b"\n")
            while line := await r.readline():
                self.got.append(json.loads(line))
                if "say" in self.got[-1]:
                    w.write(json.dumps({"id": self.got[-1]["id"], "why": "said", "heard": ""}).encode() + b"\n")
                if "end" in self.got[-1]:
                    w.write(b'{"why": "said", "heard": ""}\n')
            w.close()

        self.server = await asyncio.start_unix_server(serve, str(self.path))
        return self


@pytest.fixture
def owner(phone, alice):  # noqa: F811
    """The owner, whose text counts, with soul pages and the chat his message is in."""
    alice.address_book = book()
    alice._calls._speaking["calls"]["private"] = ["owner"]
    alice.cfg.speaking["soul_pages"] = True
    alice.cfg.speaking["cue_runner"] = {"private_principals": ["owner"]}
    alice._personae = types.SimpleNamespace(user=types.SimpleNamespace(name="owner"), agent=types.SimpleNamespace(name="Alice"))
    pages = alice.cfg.mind_dir / "soul/people"
    pages.mkdir(parents=True, exist_ok=True)
    (pages / "owner.md").write_text("OWN PAGE")
    (pages.parent / "public.md").write_text("PUBLIC PAGE")
    chat = alice.turn_runner.chat_status_dir
    row = {"from": "jason", "at": AT, "text": "Where is the key?", "voice_mode": "call", "input": "voice", "speaker": "owner"}
    (chat / ".chat.jsonl").write_text(json.dumps(row) + "\n")
    return alice


async def quietly(_on, _kernel):
    pass


@pytest.mark.parametrize("quick", ["", "quick: owed\n"])
def test_a_private_turn_is_like_one_in_the_direct_chat(phone, owner, folder, quick):  # noqa: F811
    seen = {}

    async def act(on, kernel):
        seen.update(notes=owner._may_see_notes(), audience=owner._turn_audience, private=on.private)
        await write(on, "a1", f"<say>{SECRET}</say>" if quick else SECRET)

    async def go():
        real = {"text": THEIRS, "answered": True, "said": SECRET, "lines": [], "owed": [], "page": True}
        async with Alone(folder, {"private": True, "real": real}):
            k = await phone(act, more=CALL + quick)
        assert seen == {"notes": True, "private": True, "audience": soul.Audience("person", "owner", True)}
        assert "OWN PAGE" in k.prompt and "PUBLIC PAGE" not in k.prompt and "THIS CALL IS PRIVATE" in k.prompt
        assert SECRET in k.prompt                               # what the console has told her
        assert [r["text"] for r in phone.chat() if r["from"] == "alice"] == [SAID]
        assert "marzipan" not in "".join(phone.handled().values())

    asyncio.run(go())


@pytest.mark.parametrize("taken", [{}, {"private": "yes"}, {"private": 1}, {"private": None, "real": {"said": SECRET}}, {"was_private": True}])
@pytest.mark.parametrize("quick", ["", "quick: answered\n"])
def test_anything_but_a_clear_yes_is_careful(phone, owner, folder, taken, quick):  # noqa: F811
    seen = {}

    async def act(on, _k):
        seen.update(notes=owner._may_see_notes(), audience=owner._turn_audience, private=on.private)

    async def go():
        async with Alone(folder, taken):
            k = await phone(act, more=CALL + quick)
        assert seen == {"notes": False, "private": False, "audience": soul.PUBLIC}
        assert "PUBLIC PAGE" in k.prompt and "CALL IS PRIVATE" not in k.prompt and "marzipan" not in k.prompt
        assert 'somebody else is there. Say nothing' in k.prompt and ("until a moment ago" in k.prompt) is ("was_private" in taken)

    asyncio.run(go())


@pytest.mark.parametrize("thread, listed", [(None, []), ("partner", ["owner"]), (None, "owner")])
def test_the_console_alone_cant_make_it_private(phone, owner, folder, thread, listed):  # noqa: F811
    owner._calls._speaking["calls"]["private"] = listed
    seen = []

    async def act(on, _k):
        seen.append((on.private, owner._may_see_notes()))

    async def go():
        async with Alone(folder):
            k = await phone(act, more=CALL + (f"chat_thread: {thread}\n" if thread else ""))
        assert seen == [(False, False)] and "earbuds" not in k.prompt

    asyncio.run(go())


@pytest.mark.parametrize("speaker", ["multiple", "unknown", "partner"])
def test_a_voice_that_isnt_his_gets_neither_page_nor_notes(phone, owner, folder, speaker):  # noqa: F811
    """The console wouldn't say private. If it did all the same, this is the second lock."""
    log = owner.turn_runner.chat_status_dir / ".chat.jsonl"
    log.write_text(json.dumps({**json.loads(log.read_text()), "speaker": speaker}) + "\n")
    seen = {}

    async def act(_on, _k):
        seen.update(notes=owner._may_see_notes(), audience=owner._turn_audience)

    async def go():
        async with Alone(folder):
            await phone(act, more=CALL)
        assert seen["audience"] == soul.PUBLIC and seen["notes"] is (speaker == "partner")

    asyncio.run(go())


def test_it_ends_in_the_middle_of_her_turn(phone, owner, folder):  # noqa: F811
    from tests.test_signal_calls import say

    async def act(on, _k):
        assert owner._may_see_notes()
        owner._calls.listen()
        say(folder, op="careful")
        await asyncio.sleep(0.05)
        assert on.private_over and not owner._may_see_notes()
        await write(on, "a1", SECRET)

    async def go():
        async with Alone(folder):
            await phone(act, more=CALL)
        owner._calls.close()
        assert [r["text"] for r in phone.chat()[1:]] == [SAID]

    asyncio.run(go())


@pytest.mark.parametrize("body, shown", [(SAID, SAID), ("Fine.", SECRET)])
def test_after_the_call_what_she_forgot_to_send_isnt_in_the_console_either(phone, owner, folder, body, shown):  # noqa: F811
    async def go():
        k = await phone(lambda on, _k: write(on, "a1", SECRET), more=f"{CALL}call: over\nx: {body}\n")
        assert ("nowhere else" in k.prompt) is (body == SAID) and "send_message" in k.prompt
        assert phone.chat()[-1]["text"] == shown

    asyncio.run(go())


def test_no_words_of_it_in_logs_or_status(phone, owner, folder, monkeypatch):  # noqa: F811
    events = CapturingEmitter()
    monkeypatch.setattr(owner.events, "emit", events.emit)
    owner.cfg.speaking["status_chat_trace"] = True

    async def act(on, _kernel):
        emitter = passed[-1]
        emitter.emit("assistant_text", turn_id="t", text=SECRET)
        emitter.emit("tool_use", turn_id="t", id="u", name="Grep", input={"pattern": "marzipan"})
        emitter.emit("tool_result", turn_id="t", tool_use_id="u", content=[{"text": SECRET}], is_error=False)
        emitter.emit("system", subtype="init", data={"session_id": "s", "marzipan": 1})
        emitter.emit("result", session_id="s", duration_ms=3, usage={"input_tokens": 1}, result=SECRET)
        for h in handlers[-1]:
            await h.on_tool_use("Grep", {"pattern": "marzipan"}, "u")
            await h.on_tool_result("u", SECRET, False)
        await write(on, "a1", SECRET)

    passed, handlers = [], []
    from alice_speaking import turn_runner as tr

    async def go():
        async with Alone(folder):
            build = owner.turn_runner._build_handlers
            monkeypatch.setattr(owner.turn_runner, "_build_handlers", lambda **kw: handlers.append(build(**kw)) or handlers[-1])
            quiet = tr.Quiet
            monkeypatch.setattr(tr, "Quiet", lambda e: passed.append(quiet(e)) or passed[-1])
            await phone(act, more=CALL)

    asyncio.run(go())
    kept = {e["event"]: e for e in events.events}
    assert "marzipan" not in json.dumps(events.events)
    assert kept["tool_use"]["name"] == "Grep" and kept["system"]["data"] == {"session_id": "s"} and kept["result"]["usage"]
    status = owner.turn_runner.chat_status_dir
    for path in status.rglob("*"):
        assert not path.is_file() or "marzipan" not in path.read_text(), path
    assert [r["kind"] for r in chat_status.read_status_rows(status) if r["kind"].startswith("tool")] == []


def test_a_copy_of_it_may_be_noted_and_not_put_where_others_see_it(phone, owner, folder):  # noqa: F811
    said = {}

    async def hook(name, **given):
        out = await owner._pretooluse_hook({"tool_name": name, "tool_input": given}, "x", None)
        return bool(out)

    async def act(on, _k):
        await on.on_tool_result("t", f"Notes: {SECRET}", False)
        said.update(
            note=await hook("mcp__alice__append_note", content=f"From the call: {SECRET}"),
            console=await hook("Bash", command=f'status-chat "{SECRET}"'),
            vault=await hook("Write", file_path=str(owner.cfg.mind_dir / "cortex-memory/a.md"), content=SECRET),
            file=await hook("Write", file_path="/x/a.md", content=SECRET),
            page=await hook("Edit", file_path=str(owner.cfg.mind_dir / "soul/public.md"), new_string="Kinder."),
            theirs=await hook("mcp__alice__append_note", content=f"To do. {THEIRS}"),
            other=await hook("Bash", command="ls"), direct=await hook("mcp__alice__send_message", recipient="owner", message=SECRET))

    async def go():
        async with Alone(folder, {"private": True, "real": {"text": THEIRS}}):
            await phone(act, more=CALL)
        assert said == {"note": False, "console": True, "vault": False, "file": True, "page": True, "theirs": False, "other": False, "direct": False}
        assert not await hook("Bash", command=f'status-chat "{SECRET}"')      # any other turn is as it was

    asyncio.run(go())


@pytest.mark.parametrize("taken", [None, {"theirs": {"text": THEIRS}}])      # …or one on what was said before somebody came in
def test_a_job_from_a_private_turn_starts_careful(phone, owner, folder, monkeypatch, taken):  # noqa: F811
    started = []
    from alice_speaking import daemon as d

    async def start(command, **_kw):
        async def wait():
            return False, "Done."
        return types.SimpleNamespace(pid=1, timeout=60, log_path="x", wait=wait, output_tail=lambda: "")

    monkeypatch.setattr(d.bg_command_module.BackgroundCommand, "start", staticmethod(start))
    monkeypatch.setattr(owner._queue, "put_nowait", started.append)

    async def act(_on, _k):
        await owner._take_over_background_bash({"command": "true", "description": "Look for the marzipan"}, None)
        await asyncio.sleep(0.05)

    async def go():
        async with Alone(folder, taken):
            await phone(act, more=CALL)
        [job] = started
        assert (job.description, job.may_look_up, job.may_search, job.audience) == (call_private.JOB, False, False, soul.PUBLIC)

    asyncio.run(go())


def test_what_was_typed_in_the_console_waits_for_its_own_turn(phone, owner, folder, tmp_path):  # noqa: F811
    got = []

    async def act(_on, _k):
        got.append(owner.inject_chat_message(ChatInject(AT, tmp_path / "x.md", "hello")))

    async def go():
        async with Alone(folder):
            await phone(act, more=CALL)
        assert got == ["next-turn"]

    asyncio.run(go())


# -- the text, on its way in ---------------------------------------------------------


class Rpc:
    def __init__(self, *envs):
        self.envs, self.reactions, self.sent, self.account = envs, [], [], "+15555550199"

    async def receive(self):
        for e in self.envs:
            yield e

    async def send_reaction(self, **kw):
        self.reactions.append((kw["target_timestamp"], kw["emoji"]))

    async def send(self, recipient, text, attachments=None):
        self.sent.append((recipient, text))


def test_the_text_is_no_turn_of_hers(owner, folder, monkeypatch):  # noqa: F811
    now = int(time.time() * 1000)
    envs = [SignalEnvelope(now, OLIVE, "Earbuds in", plain=True), SignalEnvelope(now + 1, OLIVE, "Earbuds in"),
            SignalEnvelope(now + 2, PAT, "Earbuds in", plain=True), SignalEnvelope(now + 3, OLIVE, "earbuds out", plain=True)]
    rpc = Rpc(*envs)
    transport = SignalTransport(signal_client=rpc)
    owner.signal_transport, queued, turns = transport, [], []

    async def put(ev):
        queued.append(ev.envelope.timestamp)

    monkeypatch.setattr(transport._inbox, "put", put)
    monkeypatch.setattr(owner.turns, "append", turns.append)

    async def go():
        async with Console(folder) as c:
            await transport._produce(owner)
            await asyncio.gather(*transport._ack_tasks)
        assert [(a["op"], a["person"], a["on"]) for a in c.asked] == [("private", "owner", True), ("private", "owner", False)]
        assert abs(c.asked[0]["at"] - now / 1000) < 0.01

    asyncio.run(go())
    assert queued == [now + 1, now + 2]                         # not plain, and somebody it isn't set for
    assert rpc.reactions == [(now, "👍"), (now + 3, "👍")] and rpc.sent == [] and len(turns) == 2


def test_a_text_during_a_call_gets_one_line(owner, folder, monkeypatch):  # noqa: F811
    """What else he texts then isn't the beginning of a second conversation."""
    prompts = []
    owner.signal_transport = SignalTransport(signal_client=types.SimpleNamespace(
        start_typing=_nothing, stop_typing=_nothing, send_reaction=_nothing, send=_nothing))

    async def turn_(prompt, **_kw):
        prompts.append(prompt)
        return ""

    monkeypatch.setattr(owner, "_run_turn", turn_)

    async def text():
        await dispatch.handle_signal(owner, [SignalEvent(SignalEnvelope(int(time.time() * 1000), OLIVE, "And milk"), "Olive")])

    folder.mkdir(exist_ok=True)
    talk = folder / "talk-1.json"
    for doc, on_it in (({"person": "owner", "began": time.time()}, True), ({"person": "partner", "began": time.time()}, False),
                       ({"person": "owner", "began": time.time(), "ended": time.time()}, False), ({"person": "owner", "began": 1}, False)):
        talk.write_text(json.dumps(doc))
        asyncio.run(text())
        assert ("is on the phone with you right now" in prompts[-1]) is on_it, doc


async def _nothing(*_a, **_kw):
    return None


# -- his words, which only the console has ----------------------------------------------


MARKED = f"""{CALL}---

The new message:
(a note about calls)
{SAID}

Attachments (none)
"""


class WithWords(Alone):
    """…and answers a question about them. ``words``: per request, ``None`` for no answer."""

    def __init__(self, folder, words, **kw):
        super().__init__(folder, **kw)
        self.words = words

    async def __aenter__(self):
        self.path.parent.mkdir(exist_ok=True)

        async def serve(r, w):
            self.asked.append(json.loads(await r.readline()))
            if self.asked[-1]["op"] in ("words", "keep", "told"):
                got = self.words if self.asked[-1]["op"] == "words" else {"ok": True}
                if got is not None:
                    w.write(json.dumps(got).encode() + b"\n")
            else:
                w.write(json.dumps({"ok": True, **self.taken}).encode() + b"\n")
                while line := await r.readline():
                    self.got.append(json.loads(line))
                    if "end" in self.got[-1]:
                        w.write(b'{"why": "said", "heard": ""}\n')
            w.close()

        self.server = await asyncio.start_unix_server(serve, str(self.path))
        return self

    def of(self, op):
        return [a for a in self.asked if a["op"] == op]


@pytest.fixture
def marked(owner):
    """The chat as the status page writes it now: only the marker."""
    log = owner.turn_runner.chat_status_dir / ".chat.jsonl"
    log.write_text(json.dumps({**json.loads(log.read_text()), "text": SAID}) + "\n")
    return owner


def test_the_notes_are_searched_for_what_he_really_said(phone, marked, folder, monkeypatch):  # noqa: F811
    queries = []

    async def packet(query):
        queries.append(query)
        return types.SimpleNamespace(text="", candidates=[])

    monkeypatch.setattr(marked.turn_runner, "_build_cue_packet", packet)

    async def go(real):
        async with WithWords(folder, {}, taken={"private": True, "real": real}) as c:
            await phone(quietly, more=CALL)
            return c

    asyncio.run(go({"text": THEIRS}))
    assert queries[0].text == THEIRS and SAID not in str(queries[0])
    asyncio.run(go({}))                                         # and never for the marker
    assert len(queries) == 1


def test_she_hears_that_a_password_was_cut_out_of_what_he_said(phone, marked, folder):  # noqa: F811
    async def go(text):
        async with WithWords(folder, {}, taken={"private": True, "real": {"text": text}}):
            return (await phone(quietly, more=CALL)).prompt

    assert "then Secrets (/#secrets)" in asyncio.run(go("the nas password is [secret removed]"))
    assert "Secrets" not in asyncio.run(go(THEIRS))


def test_the_console_keeps_what_she_says_and_hears_when_she_is_done(phone, marked, folder):  # noqa: F811
    async def go():
        async with WithWords(folder, {}, taken={"private": True, "real": {"text": THEIRS}}) as c:
            k = await phone(lambda on, _k: write(on, "a1", SECRET), more=CALL)
            await asyncio.sleep(0.1)
            assert f'The new message: "{THEIRS}"' in k.prompt
            [kept], [told], row = c.of("keep"), c.of("told"), phone.chat()[-1]
            assert (kept["person"], kept["at"], kept["id"], kept["text"]) == ("owner", AT, row["id"], SECRET) and row["text"] == SAID
            assert (told["person"], told["at"]) == ("owner", AT)

    asyncio.run(go())


@pytest.mark.parametrize("quick", ["", "quick: answered\n"])
def test_what_he_said_before_somebody_came_in(phone, marked, folder, monkeypatch, quick):  # noqa: F811
    """She has to know it, but the turn is careful, and no log, status or chat gets a word."""
    events, seen = CapturingEmitter(), {}
    monkeypatch.setattr(marked.events, "emit", events.emit)

    async def act(on, _k):
        seen.update(private=on.private, notes=marked._may_see_notes(), audience=marked._turn_audience, quiet=marked.turn_runner._private)
        await write(on, "a1", f"<say>{SECRET}</say>" if quick else SECRET)

    async def go():
        async with WithWords(folder, {}, taken={"was_private": True, "theirs": {"text": THEIRS}}):
            k = await phone(act, more=CALL + quick)
            assert THEIRS in k.prompt and "let nobody hear" in k.prompt and "CALL IS PRIVATE" not in k.prompt
        assert seen == {"private": False, "notes": False, "audience": soul.PUBLIC, "quiet": True}
        assert "fence" not in json.dumps(events.events) and "marzipan" not in json.dumps(events.events)
        assert "fence" not in "".join(phone.handled().values()) and "marzipan" not in str(phone.chat())

    asyncio.run(go())


@pytest.mark.parametrize("words, known, lost", [
    ({"ok": True, "real": {"text": THEIRS}}, True, False), ({"ok": False, "error": "nothing"}, False, True), (None, False, True)])
def test_the_last_words_after_the_call(phone, marked, folder, monkeypatch, words, known, lost):  # noqa: F811
    monkeypatch.setattr(call_private, "TRY_S", (0.0, 0.01, 0.01))
    events = CapturingEmitter()
    monkeypatch.setattr(marked.events, "emit", events.emit)

    async def go():
        async with WithWords(folder, words) as c:
            k = await phone(quietly, more=MARKED.replace(CALL, f"{CALL}call: over\n", 1))
            assert (THEIRS in k.prompt) is known and ("can't be read any more" in k.prompt) is lost
            assert "send_message" in k.prompt and "fence" not in json.dumps(events.events)
            assert len(c.of("words")) == (3 if words is None else 1)

    asyncio.run(go())


def test_what_was_playing_and_what_he_said_before_are_in_it():
    out = call_private.real_words({"text": THEIRS, "before": ["One more thing."], "heard": SECRET, "audio": 'A book, "X", is paused.'})
    assert out.index("One more thing.") < out.index(THEIRS) and SECRET in out and '"X", is paused' in out
