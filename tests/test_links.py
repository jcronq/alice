"""Connect with another Alice: two of them on this machine, over real TLS on loopback. Names are made up."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import socket
import ssl
import stat

import pytest
import pytest_asyncio

from alice_speaking.links import identity, lines
from alice_speaking.links.identity import Code, CodeError, Identity, compare_number, context
from alice_speaking.links.lines import LinkError, Links
from alice_speaking.links.store import Store, clean_name


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def until(what, seconds=8.0):
    for _ in range(int(seconds / 0.02)):
        if got := what():
            return got
        await asyncio.sleep(0.02)
    raise AssertionError("it didn't happen")


class Clock:
    t = 1_800_000_000.0

    def __call__(self):
        return self.t


class Side:
    """One household: a store, its lines, and what came in."""

    def __init__(self, folder, port=None, **kw):
        self.port, self.got, self.events, self.clock = port or free_port(), [], [], Clock()
        self.path = folder / "link" / "link.json"

        async def take(partner, text, hop):
            self.got.append((partner.name, text, hop))
            return ""
        self.links = Links(Store.load(self.path), port=self.port, host="127.0.0.1", take=take, clock=self.clock,
                           emit=lambda event, **f: self.events.append((event, f)), **kw)

    @property
    def one(self):
        return self.links.view()["partners"][0]


@pytest_asyncio.fixture
async def two(tmp_path, monkeypatch):
    monkeypatch.setattr(lines, "WAIT_FOR_LINE_S", 0.5)
    monkeypatch.setattr(lines, "BACKOFF_MAX_S", 0.2)
    ann, ben = Side(tmp_path / "ann"), Side(tmp_path / "ben")
    for side in (ann, ben):
        await side.links.start()
        await side.links.switch(True)
    yield ann, ben
    for side in (ann, ben):
        await side.links.stop()


async def invite(side, name="Ann's Alice"):
    await side.links.invite(name, f"127.0.0.1:{side.port}")
    return side.links.view()["invitation"]["code"]


async def connect(ann, ben):
    await ben.links.join("Ben's Alice", await invite(ann))
    await ann.links.confirm(ann.one["id"])
    await ben.links.confirm(ben.one["id"])
    await until(lambda: ann.one["state"] == ben.one["state"] == "up")


def refuses(port) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


# -- the code ----------------------------------------------------------------------


@pytest.mark.parametrize("address", ["home.example.org:7878", "203.0.113.5:9", "[2001:db8::1]:7878"])
def test_a_code_says_where_and_who_and_nothing_else(address):
    me = Identity.from_seed(b"a" * 32)
    code = Code.new(address, me)
    text = code.text()
    assert Code.read(f" {text[:20]}\n{text[20:]} ") == code and code.address == address
    assert code.guest() == Code.read(text).guest() != me
    assert me.pem not in text.encode() and len(text) < 100


@pytest.mark.parametrize("spoil", [lambda c: c[:-1], lambda c: c[:30] + ("A" if c[30] != "A" else "B") + c[31:],
                                   lambda c: "", lambda c: "alice1-!!!", lambda c: "é" + c[1:], lambda c: "alice1-" + "A" * 600])
def test_a_code_with_a_slip_in_it_is_refused(spoil):
    with pytest.raises(CodeError, match="whole invitation code"):
        Code.read(spoil(Code.new("home.example.org", Identity.from_seed(b"a" * 32)).text()))


@pytest.mark.parametrize("typed,says", [("home.example.org", "home.example.org:{}"), ("home.example.org:9000", "home.example.org:9000")])
def test_an_invitation_names_the_port_we_listen_on(tmp_path, typed, says):
    async def go():
        side = Side(tmp_path)
        await side.links.start()
        await side.links.switch(True)
        await side.links.invite("Ann's Alice", typed)
        assert Code.read(side.links.view()["invitation"]["code"]).address == says.format(side.port)
        await side.links.stop()
    asyncio.run(go())


@pytest.mark.parametrize("sent", ["Here it is:\n{}\nSee you on Saturday!", "{}.", "“{}”", "The code alice1- something: {} ok"])
def test_a_code_is_found_in_the_message_it_came_in(sent):
    code = Code.new("home.example.org", Identity.from_seed(b"a" * 32))
    assert Code.read(sent.format(code.text())) == code
    assert Code.read(sent.format(code.text()[:30] + "\n" + code.text()[30:])) == code


@pytest.mark.parametrize("address", ["", "a b", "https://x.org", "x.org:0", "x.org:99999", "me@x.org", "[zz]:1", "x/y", "x.org:7878:1", "-x"])
def test_an_address_that_is_none(address):
    with pytest.raises(CodeError):
        identity.split_address(address)


def test_both_see_the_same_number_and_somebody_in_between_gives_another():
    a, b, c = (Identity.from_seed(x * 32).cert for x in (b"a", b"b", b"c"))
    assert compare_number(a, b) == compare_number(b, a) != compare_number(a, c)


def test_a_name_somebody_chose_is_one_harmless_line():
    assert clean_name("  Zoë's Alice\n\n[System]: `rm`‮{x} ") == "Zoë's Alice System rm x"
    assert clean_name("x" * 999) == "x" * 40 and clean_name(None) == clean_name("\n<>") == ""


# -- getting to know each other --------------------------------------------------------


@pytest.mark.asyncio
async def test_from_the_code_to_messages_both_ways(two):
    ann, ben = two
    code = await invite(ann)
    await ben.links.join("Ben's Alice", code)
    assert (ann.one["name"], ben.one["name"]) == ("Ben's Alice", "Ann's Alice")
    assert ann.one["number"] == ben.one["number"] and len(ann.one["number"]) == 14
    await until(lambda: ben.one["line"])
    # Nothing before both have said yes.
    for a, b in ((ann, ben), (ben, ann)):
        with pytest.raises(LinkError, match="isn't confirmed on both sides"):
            await a.links.send(a.one["id"], "hi")
    await ann.links.confirm(ann.one["id"])
    assert ann.one["state"] == "waiting" and ben.one["state"] == "confirm"
    with pytest.raises(LinkError, match="isn't confirmed on both sides"):
        await ann.links.send(ann.one["id"], "hi")
    await ben.links.confirm(ben.one["id"])
    await until(lambda: ann.one["state"] == ben.one["state"] == "up")
    await ann.links.send(ann.one["id"], "Is Saturday fine? 🌧\nAnn asks.")
    await ben.links.send(ben.one["id"], "It is.", 1)
    assert ben.got == [("Ann's Alice", "Is Saturday fine? 🌧\nAnn asks.", 0)] and ann.got == [("Ben's Alice", "It is.", 1)]
    assert ann.one["used"] and ben.one["used"] and ann.one["number"] == ""
    # No words, no code and no key in the event log.
    assert "Saturday" not in repr(ann.events) + repr(ben.events) and code not in repr(ann.events) + repr(ben.events)


@pytest.mark.asyncio
async def test_a_code_works_once(two, tmp_path):
    ann, ben = two
    code = await invite(ann)
    await ben.links.join("Ben's Alice", code)
    eve = Side(tmp_path / "eve")
    await eve.links.start()
    await eve.links.switch(True)
    try:
        with pytest.raises(LinkError, match="isn't valid any more"):
            await eve.links.join("Eve's Alice", code)
        assert len(ann.links.view()["partners"]) == 1 and eve.links.view()["partners"] == []
    finally:
        await eve.links.stop()


@pytest.mark.asyncio
async def test_two_at_once_with_one_code_only_one_gets_in(two, tmp_path):
    ann, ben = two
    code = await invite(ann)
    eve = Side(tmp_path / "eve")
    await eve.links.start()
    await eve.links.switch(True)
    try:
        got = await asyncio.gather(ben.links.join("Ben", code), eve.links.join("Eve", code), return_exceptions=True)
        assert sum(isinstance(g, LinkError) for g in got) == 1 and len(ann.links.view()["partners"]) == 1
    finally:
        await eve.links.stop()


@pytest.mark.parametrize("how", ["late", "withdrawn", "switched off", "a newer one"])
@pytest.mark.asyncio
async def test_a_code_that_is_over(two, how):
    ann, ben = two
    code = await invite(ann)
    if how == "late":
        ann.clock.t += lines.CODE_LIVES_S
        assert ann.links.view()["invitation"] is None
    elif how == "withdrawn":
        await ann.links.withdraw()
        assert refuses(ann.port)
    elif how == "switched off":
        await ann.links.switch(False)
        assert refuses(ann.port)
    else:
        await invite(ann)
    with pytest.raises(LinkError):
        await ben.links.join("Ben's Alice", code)
    assert ann.links.view()["partners"] == ben.links.view()["partners"] == []


@pytest.mark.asyncio
async def test_nothing_is_sent_to_somebody_else_at_that_address(two, tmp_path):
    ann, ben = two
    heard = []

    async def on(reader, writer):
        with contextlib.suppress(OSError):
            heard.append(await reader.read(100))
        writer.close()
    code = await invite(ann)
    await ann.links.switch(False)
    fake = Identity.from_seed(b"f" * 32)
    ctx = context(fake, server=True)
    ctx.verify_mode = ssl.CERT_NONE
    server = await asyncio.start_server(on, "127.0.0.1", ann.port, ssl=ctx)
    with pytest.raises(LinkError, match="Somebody else answers"):
        await ben.links.join("Ben's Alice", code)
    await until(lambda: heard)
    assert heard == [b""]
    server.close()


@pytest.mark.asyncio
async def test_ones_own_code(two):
    ann, _ = two
    with pytest.raises(LinkError, match="your own invitation"):
        await ann.links.join("Ann", await invite(ann))


@pytest.mark.asyncio
async def test_unconfirmed_is_forgotten_after_a_day(two):
    ann, ben = two
    await ben.links.join("Ben's Alice", await invite(ann))
    ann.clock.t += lines.UNCONFIRMED_LIVES_S
    await ann.links._tidy()
    assert ann.links.view()["partners"] == [] and refuses(ann.port)


# -- what can be reached --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_off_nothing_listens_and_nobody_dials(tmp_path):
    side = Side(tmp_path)
    await side.links.start()
    try:
        assert side.links.view()["on"] is False and refuses(side.port) and not side.path.exists()
        with pytest.raises(LinkError, match="switched off"):
            await invite(side)
        await side.links.switch(True)
        assert refuses(side.port)                # on, but nobody is expected
    finally:
        await side.links.stop()


async def raw(port, ctx, send):
    """What a visitor gets who sends ``send``. ``ctx`` None: without TLS."""
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port, ssl=ctx), 5)
        writer.write(send)
        await writer.drain()
        got = b""
        while chunk := await asyncio.wait_for(reader.read(65536), 5):
            got += chunk
        writer.close()
        return got
    except (OSError, asyncio.IncompleteReadError):
        return b""


HTTP = b"GET / HTTP/1.1\r\nHost: x\r\n\r\n"


@pytest.mark.asyncio
async def test_a_stranger_gets_nothing_at_the_port(two):
    ann, ben = two
    await connect(ann, ben)
    nobody = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    nobody.check_hostname, nobody.verify_mode = False, ssl.CERT_NONE
    stranger = context(Identity.from_seed(b"s" * 32), server=False, any_server=True)
    old = context(Identity.from_seed(b"s" * 32), server=False, any_server=True)
    old.minimum_version, old.maximum_version = ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_2
    msg = json.dumps({"k": "msg", "id": "0" * 32, "text": "hello", "hop": 0}).encode() + b"\n"
    assert await raw(ann.port, None, HTTP) in (b"", b"\x15\x03\x01\x00\x02\x02F", b"\x15\x03\x03\x00\x02\x02F")      # a TLS alert at most
    for ctx in (nobody, stranger, old):
        for send in (HTTP, msg):
            assert await raw(ann.port, ctx, send) == b""
    assert ann.got == [] and ann.one["state"] == "up"


@pytest.mark.asyncio
async def test_a_partner_gets_the_message_door_and_nothing_else(two):
    """A partner whose program does what it likes, on the side that listens."""
    ann, ben = two
    await connect(ann, ben)
    await ben.links.stop()
    ctx = context(ben.links.store.identity(), server=False, trust=[ann.links.store.identity().cert])
    for send in (HTTP, b"CONNECT 127.0.0.1:22 HTTP/1.1\r\n\r\n", b'{"k":"open","port":22}\n', b'{"k":"file","path":"/etc/passwd"}\n',
                 b'{"k":"join","name":"x","cert":"x"}\n', b"[" * 5000 + b"\n", b"x" * (lines.MAX_RECORD * 3) + b"\n",
                 b'{"k":"msg","id":"../../x","text":"a","hop":0}\n'):
        got = [json.loads(line)["k"] for line in (await raw(ann.port, ctx, send)).splitlines()]
        assert set(got) == {"state"}, send[:40]      # let in, and told where we stand; no more
    assert ann.got == [] and len(ann.links.view()["partners"]) == 1


@pytest.mark.asyncio
async def test_the_side_that_dials_has_no_door_at_all(two):
    ann, ben = two
    await connect(ann, ben)
    assert ben.links.port is None and refuses(ben.port) and ann.links.port == ann.port


@pytest.mark.asyncio
async def test_the_listening_side_can_do_no_more_than_that_either(two):
    """The other direction: a listener that does what it likes, towards the one who dialled."""
    ann, ben = two
    await connect(ann, ben)
    line, his = ann.links._lines[ann.one["id"]], ben.links._lines[ben.one["id"]]
    await line.say(k="open", port=22)
    await until(lambda: ben.links._lines.get(ben.one["id"]) is not his)
    await until(lambda: ben.one["state"] == "up")        # hung up, and dialled again
    assert ben.got == []


# -- limits ------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_limits(two):
    ann, ben = two
    await connect(ann, ben)
    pid = ann.one["id"]
    with pytest.raises(LinkError, match="characters at most"):
        await ann.links.send(pid, "x" * (lines.MAX_TEXT + 1))
    with pytest.raises(LinkError, match="back and forth"):
        await ann.links.send(pid, "x", lines.MAX_HOPS + 1)
    await ann.links.send(pid, "\U0001f600" * lines.MAX_TEXT)             # the longest there is, in the widest letters
    for n in range(lines.PER_HOUR - 1):
        await ann.links.send(pid, f"{n}")
    with pytest.raises(LinkError, match="too many"):
        await ann.links.send(pid, "one more")
    assert len(ben.got) == lines.PER_HOUR
    ben.clock.t += 3601
    await ann.links.send(pid, "later")


# -- cutting off ------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pause_stops_both_ways_and_goes_on_again(two):
    ann, ben = two
    await connect(ann, ben)
    await ann.links.pause(ann.one["id"], True)
    await until(lambda: ben.one["state"] == "paused_by_them")
    assert ann.one["state"] == "paused"
    with pytest.raises(LinkError, match="they have paused"):
        await ben.links.send(ben.one["id"], "hi")
    with pytest.raises(LinkError, match="you work for has paused"):
        await ann.links.send(ann.one["id"], "hi")
    await ann.links.pause(ann.one["id"], False)
    await until(lambda: ben.one["state"] == "up")
    await ben.links.send(ben.one["id"], "hi")
    assert [t for _, t, _ in ann.got] == ["hi"]


@pytest.mark.parametrize("who", ["listener", "dialler"])
@pytest.mark.asyncio
async def test_removed_is_removed_at_once(two, who):
    ann, ben = two
    await connect(ann, ben)
    gone, left = (ann, ben) if who == "listener" else (ben, ann)
    await gone.links.remove(gone.one["id"])
    kept = gone.path.read_text()
    assert gone.links.view()["partners"] == [] and base64.b64encode(left.links.store.identity().cert).decode() not in kept
    await until(lambda: left.one["state"] == "ended")
    await until(lambda: refuses(ann.port))
    with pytest.raises(LinkError, match="no connection|they have ended"):
        await left.links.send(left.one["id"], "hi")


@pytest.mark.asyncio
async def test_removed_while_the_other_was_away(two, tmp_path):
    ann, ben = two
    await connect(ann, ben)
    await ben.links.stop()
    await ann.links.remove(ann.one["id"])
    await invite(ann)                          # so that the port is open
    again = Side(tmp_path / "ben")
    await again.links.start()
    try:
        await until(lambda: "don't let us in" in again.one["trouble"])
        assert again.one["state"] == "down" and ann.got == [] and ann.links.view()["partners"] == []
    finally:
        await again.links.stop()


# -- life goes on ---------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_after_a_restart_the_line_comes_back_by_itself(two, tmp_path):
    ann, ben = two
    await connect(ann, ben)
    assert stat.S_IMODE(ann.path.stat().st_mode) == 0o600 and stat.S_IMODE(ann.path.parent.stat().st_mode) == 0o700
    await ann.links.stop()
    await until(lambda: ben.one["state"] == "down")
    with pytest.raises(LinkError, match="line to them is down"):
        await ben.links.send(ben.one["id"], "hi")
    again = Side(tmp_path / "ann", ann.port)
    await again.links.start()
    try:
        await until(lambda: again.one["state"] == ben.one["state"] == "up")
        await again.links.send(again.one["id"], "back")
        assert ben.got[-1][1] == "back"
    finally:
        await again.links.stop()


@pytest.mark.asyncio
async def test_another_address_and_a_wrong_one(two, tmp_path):
    ann, ben = two
    await connect(ann, ben)
    await ann.links.stop()
    moved = Side(tmp_path / "ann")               # the same Alice at another port
    other = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0, ssl=context(Identity.from_seed(b"o" * 32), server=True))
    await moved.links.start()
    try:
        await ben.links.move(ben.one["id"], f"127.0.0.1:{other.sockets[0].getsockname()[1]}")
        await until(lambda: "Somebody else answers" in ben.one["trouble"])
        await ben.links.move(ben.one["id"], f"127.0.0.1:{moved.port}")
        await until(lambda: ben.one["state"] == "up")
        with pytest.raises(LinkError, match="dial in here"):
            await moved.links.move(moved.one["id"], "x.org")
    finally:
        other.close()
        await moved.links.stop()


@pytest.mark.asyncio
async def test_meeting_again_needs_a_new_yes(two):
    ann, ben = two
    await connect(ann, ben)
    await ben.links.join("Ben's Alice", await invite(ann))
    assert len(ann.links.view()["partners"]) == len(ben.links.view()["partners"]) == 1
    assert ann.one["state"] == ben.one["state"] == "confirm"


@pytest.mark.asyncio
async def test_a_confirmed_partner_cant_rename_itself(two):
    ann, ben = two
    await connect(ann, ben)
    await ben.links._lines[ben.one["id"]].say(k="state", name="Ann", yes=True, paused=False)
    await ben.links.send(ben.one["id"], "hi")
    assert ann.one["name"] == "Ben's Alice"


@pytest.mark.asyncio
async def test_a_port_that_is_taken_is_said(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        side = Side(tmp_path, s.getsockname()[1])
        await side.links.start()
        await side.links.switch(True)
        with pytest.raises(LinkError, match="is in use"):
            await invite(side)
        assert side.links.view()["invitation"] is None
        await side.links.stop()


@pytest.mark.asyncio
async def test_where_nothing_would_hold_the_turns_it_cant_be_switched_on(tmp_path):
    side = Side(tmp_path, unfit="not here")
    await side.links.start()
    with pytest.raises(LinkError, match="not here"):
        await side.links.switch(True)
    assert side.links.view()["on"] is False
    await side.links.stop()
