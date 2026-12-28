"""Which addresses go out, and which way the sound goes, for every kind of caller.

    path_test.py <signal-call-tunnel> <empty directory> [command that runs the tunnel elsewhere]

One tunnel is Alice's, the other the caller's phone, and this script is Signal
between them, plus a relay server of its own. With the third argument, such as
"ssh otherhost /tmp/signal-call-tunnel", the phone is on another machine; then only
the direct ways are tried. Nothing else is contacted. Needs aioice.

Signal's WebRTC doesn't use a relay between private addresses, so the relayed calls
need a network that looks public, and the direct ones a private one as well:

    docker network create --internal --subnet 203.0.113.0/24 call-test
    docker create --name call-test --network call-test -v "$PWD:/t:ro" -v <tunnel>:/tunnel:ro \\
        python:3.13-slim-trixie sh -c "pip install -q aioice && mkdir /d && python /t/path_test.py /tunnel /d"
    docker network connect bridge call-test && docker start -a call-test
    docker rm call-test && docker network rm call-test"""
import asyncio, base64, json, os, re, shlex, socket, subprocess, sys, time
from aioice import stun
from aioice.turn import make_integrity_key

BIN, DIR = sys.argv[1], sys.argv[2]
AWAY = shlex.split(sys.argv[3]) if len(sys.argv) > 3 else None
ONLY = os.environ.get("PHONE_ONLY")            # let the phone name only addresses that begin with this
KA, KB = (base64.b64encode(bytes(range(n, n + 32))).decode() for n in (0, 32))
CID = 0xF234567890ABCDEF
OWNER, FRIEND, STRANGER = "+15550100001", "+15550100002", "+15550109999"
POLICY = {"enabled": True, "people": [{"id": "o", "name": "O", "signal": [OWNER], "path": "direct"},
                                      {"id": "f", "name": "F", "signal": [FRIEND], "path": "direct_first"}]}
failed = []


class Relay(asyncio.DatagramProtocol):
    """A relay server, one allocation per client. ``deaf``: like one on the
    internet, it can't reach private addresses."""
    KEY = make_integrity_key("u", "r", "p")

    def __init__(self): self.alloc, self.deaf, self.clients = {}, False, 0
    def connection_made(self, t): self.t = t

    def datagram_received(self, data, addr):
        a = self.alloc.get(addr)
        self.clients += 1
        if data[0] & 0xC0 == 0x40:                                       # channel data
            ch, n = int.from_bytes(data[:2], "big"), int.from_bytes(data[2:4], "big")
            if a and ch in a.channels: a.out(data[4:4 + n], a.channels[ch])
            return
        m = stun.parse_message(data)
        M, C, at = stun.Method, stun.Class, m.attributes
        if m.message_method == M.SEND:
            if a: a.out(at["DATA"], at["XOR-PEER-ADDRESS"])
            return
        r = stun.Message(message_method=m.message_method, message_class=C.RESPONSE, transaction_id=m.transaction_id)
        if m.message_method == M.BINDING:
            r.attributes["XOR-MAPPED-ADDRESS"] = addr
        elif "USERNAME" not in at:
            r.message_class = C.ERROR
            r.attributes.update({"ERROR-CODE": (401, "Unauthorized"), "NONCE": b"n", "REALM": "r"})
        elif m.message_method == M.ALLOCATE:
            asyncio.ensure_future(self.allocate(r, addr)); return
        else:
            if m.message_method == M.CHANNEL_BIND and a: a.channels[at["CHANNEL-NUMBER"]] = at["XOR-PEER-ADDRESS"]
            if m.message_method == M.REFRESH: r.attributes["LIFETIME"] = 600
            r.add_message_integrity(self.KEY)
        self.t.sendto(bytes(r), addr)

    async def allocate(self, r, addr):
        if addr not in self.alloc:
            relay = self

            class Allocation(asyncio.DatagramProtocol):
                channels = {}
                def connection_made(self, t): self.t, self.channels = t, {}
                def out(self, d, peer):
                    if not relay.deaf: self.t.sendto(d, peer)
                def datagram_received(self, d, peer):
                    if relay.deaf: return
                    ch = next((c for c, p in self.channels.items() if p == peer), None)
                    if ch:
                        relay.t.sendto(ch.to_bytes(2, "big") + len(d).to_bytes(2, "big") + d, addr); return
                    i = stun.Message(message_method=stun.Method.DATA, message_class=stun.Class.INDICATION)
                    i.attributes.update({"XOR-PEER-ADDRESS": peer, "DATA": d})
                    relay.t.sendto(bytes(i), addr)
            _, self.alloc[addr] = await asyncio.get_running_loop().create_datagram_endpoint(Allocation, (HOST, 0))
        r.attributes.update({"XOR-RELAYED-ADDRESS": self.alloc[addr].t.get_extra_info("sockname"),
                             "XOR-MAPPED-ADDRESS": addr, "LIFETIME": 600})
        r.add_message_integrity(self.KEY)
        self.t.sendto(bytes(r), addr)


HOST = max(socket.gethostbyname_ex(socket.gethostname())[2], key=lambda ip: ip.startswith("203.0.113."))


def candidates(m):
    return [re.search(rb"candidate:[ -~]*", base64.b64decode(c["opaque"])).group().decode() for c in m["candidates"]]


async def call(relay, peer, *, servers=("phone", "alice"), accept=True, phone_relayed=False, secs=6.0, alice_calls=False):
    """``peer`` calls (or is called). Returns what Alice's side let out, and how it went."""
    sides = {"phone": {}, "alice": {}}
    relay.alloc.clear(); relay.clients = 0
    for n, s in sides.items():
        d = f"{DIR}/{n}"; os.makedirs(d, exist_ok=True)
        if n == "alice": json.dump(POLICY, open(f"{d}/policy.json", "w"))
        env = {"PATH": os.environ["PATH"], "RUST_LOG": "error", "SIGNAL_CALL_TUNNEL_DIR": d,
               **({"SIGNAL_CALL_TUNNEL_DIRECT": "1"} if n == "phone" and not phone_relayed else {})}
        cmd = [BIN]
        if n == "phone" and AWAY:
            cmd = [*AWAY[:-1], f"SIGNAL_CALL_TUNNEL_DIRECT=1 SIGNAL_CALL_TUNNEL_DIR=/tmp RUST_LOG=error {AWAY[-1]}"]
            env = {**os.environ}
        s["p"] = await asyncio.create_subprocess_exec(*cmd, stdin=-1, stdout=-1, stderr=open(f"{DIR}/{n}.log", "a"), env=env)
        s.update(states=[], news=[], raw=[], sent=[], connected=asyncio.Event())
        s["p"].stdin.write((json.dumps({"call_id": CID, "is_outgoing": (n == "alice") == alice_calls, "local_device_id": 1}) + "\n").encode())
        assert json.loads(await s["p"].stdout.readline())["type"] == "ready"
    tell = lambda n, **m: sides[n]["p"].stdin.write((json.dumps(m) + "\n").encode())
    caller, callee = ("alice", "phone") if alice_calls else ("phone", "alice")
    ice = [{"username": "u", "password": "p", "urls": [f"turn:{HOST}:{relay.t.get_extra_info('sockname')[1]}"]}]
    go = lambda n: tell(n, type="proceed", callId=CID, hideIp=False, iceServers=ice if n in servers else [])
    ks, kr = (KA, KB)
    name = {"phone": "alice", "alice": f"RecipientAddress[aci=Optional.empty, number=Optional[{peer}]]"}
    pending = [False]

    async def pump(n):
        other = "alice" if n == "phone" else "phone"
        s = sides[n]
        while line := await s["p"].stdout.readline():
            m = json.loads(line); t = m["type"]
            if t.startswith("send"): s["raw"].append(line + b"".join(base64.b64decode(c["opaque"]) for c in m.get("candidates", [m]) if "opaque" in c))
            if t == "sendOffer":
                tell(callee, type="receivedOffer", callId=CID, peerId=name[callee], senderDeviceId=1, opaque=m["opaque"], age=0, senderIdentityKey=ks, receiverIdentityKey=kr); go(callee)
            elif t == "sendAnswer":
                tell(caller, type="receivedAnswer", opaque=m["opaque"], senderDeviceId=1, senderIdentityKey=kr, receiverIdentityKey=ks)
            elif t == "sendIce":
                got = [(c, x) for c, x in zip(m["candidates"], candidates(m)) if not (ONLY and n == "phone") or x.split()[4].startswith(ONLY)]
                s["sent"] += [x for _, x in got]
                tell(other, type="receivedIce", senderDeviceId=1, candidates=[c["opaque"] for c, _ in got])
            elif t == "stateChange":
                s["states"].append(m["state"])
                if m["state"] == "Path": s["news"].append(m["reason"])
                if m["state"] == "Connected": s["connected"].set()
                if m["state"] == "Ringing" and n == callee and not pending[0] and (n == "phone" or accept):
                    pending[0] = True; tell(n, type="accept")            # like signal-cli: once
    pumps = [asyncio.create_task(pump(n)) for n in sides]
    t0 = time.time()
    tell(caller, type="createOutgoingCall", callId=CID, peerId=name[caller]); go(caller)
    try:
        await asyncio.wait_for(asyncio.gather(*(s["connected"].wait() for s in sides.values())), secs)
        took = time.time() - t0
        await asyncio.sleep(1.5)
    except asyncio.TimeoutError:
        took = None
    a = sides["alice"]
    for n, s in sides.items():
        tell(n, type="hangup"); s["p"].stdin.close()
    await asyncio.wait([asyncio.create_task(s["p"].wait()) for s in sides.values()], timeout=4)
    for s in sides.values():
        if s["p"].returncode is None: s["p"].kill()
    await asyncio.gather(*pumps)
    return {"took": took, "sent": a["sent"], "raw": b"".join(a["raw"]), "news": a["news"], "relay_clients": relay.clients,
            "phone": sides["phone"]["sent"]}


def ours(raw):
    """Addresses of this machine in what Alice's side sent, at any stage."""
    ips = set(re.findall(r"\d+\.\d+\.\d+\.\d+", subprocess.run(["hostname", "-I"], capture_output=True, text=True).stdout))
    return sorted(ip for ip in ips if ip.encode() in raw)


def check(what, ok, r):
    print(f"{'ok  ' if ok else 'FAIL'} {what}: {'connected in %.2f s' % r['took'] if r['took'] else 'not connected'}, "
          f"alice named {len(r['sent'])} addresses, news {r['news']}")
    if not ok:
        failed.append(what); print("     ", r["sent"], ours(r["raw"]))


async def main():
    _, relay = await asyncio.get_running_loop().create_datagram_endpoint(Relay, (HOST, 0))
    direct = lambda r: all(" typ host" in c for c in r["sent"]) and r["sent"] and not any("203.0.113." in c for c in r["sent"])
    r = await call(relay, OWNER, servers=()); check("direct, no servers at all", r["took"] and direct(r) and "path:direct" in r["news"], r)
    r = await call(relay, OWNER, servers=(), alice_calls=True); check("direct, she calls", r["took"] and direct(r) and "path:direct" in r["news"], r)
    if AWAY:
        print("phone named", [c.split()[4] for c in r["phone"]])
        return
    r = await call(relay, OWNER, servers=("alice",)); check("direct, relays on offer aren't even asked", r["took"] and direct(r) and "path:direct" in r["news"] and not r["relay_clients"], r)
    r = await call(relay, OWNER, accept=False, secs=2); check("direct, turned away: no address", not r["sent"] and not ours(r["raw"]), r)
    relay.deaf = True
    r = await call(relay, OWNER, phone_relayed=True); check("direct, the phone has only relays: no call", not r["took"] and r["phone"] and "path:relay" not in r["news"], r)
    relay.deaf = False
    relays = lambda r: all(" typ relay" in c and "raddr 0.0.0.0" in c for c in r["sent"])
    r = await call(relay, STRANGER, secs=3, accept=False); check("stranger, turned away: only the relay's address", relays(r) and r["sent"], r)
    r = await call(relay, STRANGER); check("anybody else: through the relay", r["took"] and relays(r) and "path:relay" in r["news"], r)
    r = await call(relay, STRANGER, servers=(), secs=3); check("anybody else, empty list: nothing, and she hears about it", not r["took"] and not r["sent"] and not ours(r["raw"]) and "no_relays" in r["news"], r)
    r = await call(relay, FRIEND, accept=False, secs=2); check("direct first, turned away: no address", not r["sent"] and not ours(r["raw"]), r)
    r = await call(relay, FRIEND); check("direct first", r["took"] and "path:direct" in r["news"], r)
    r = await call(relay, FRIEND, phone_relayed=True); check("direct first, the phone has only relays", r["took"] and "path:relay" in r["news"], r)

asyncio.run(main())
sys.exit(bool(failed))
