"""Two tunnels call each other; this script stands in for Signal. No network beyond this machine."""
import asyncio, base64, json, os, sys, time, glob
import numpy as np
BIN, DIR, WAVOUT = sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv)>3 else None
KA, KB = base64.b64encode(bytes(range(32))).decode(), base64.b64encode(bytes(range(32,64))).decode()
CID = 0xF234567890ABCDEF
async def main():
    env = dict(PATH=os.environ["PATH"], SIGNAL_CALL_TUNNEL_DIRECT="1", RUST_LOG="warn")
    P, S, state = {}, {}, {"a":[], "b":[]}
    for n in "ab":
        d=f"{DIR}/{n}"; os.makedirs(d, exist_ok=True)
        P[n]=await asyncio.create_subprocess_exec(BIN, stdin=-1, stdout=-1, stderr=open(f"{DIR}/{n}.log","w"), env={**env,"SIGNAL_CALL_TUNNEL_DIR":d})
        P[n].stdin.write((json.dumps({"call_id":CID,"is_outgoing":n=="a","local_device_id":1})+"\n").encode())
        r=json.loads(await P[n].stdout.readline()); assert r["type"]=="ready", r
        S[n]=r["inputDeviceName"][5:]
    print("sockets", S, oct(os.stat(S["a"]).st_mode))
    def tell(n, **m): P[n].stdin.write((json.dumps(m)+"\n").encode())
    conn={n:asyncio.Event() for n in "ab"}
    proceed=dict(type="proceed",callId=CID,hideIp=False,iceServers=[])
    async def relay(n):
        o="b" if n=="a" else "a"; mine,theirs=(KA,KB) if n=="a" else (KB,KA)
        while line:=await P[n].stdout.readline():
            m=json.loads(line); t=m["type"]
            if t=="sendOffer":
                tell("b",type="receivedOffer",callId=CID,peerId="alice",senderDeviceId=1,opaque=m["opaque"],age=0,senderIdentityKey=KA,receiverIdentityKey=KB); tell("b",**proceed)
            elif t=="sendAnswer": tell("a",type="receivedAnswer",opaque=m["opaque"],senderDeviceId=1,senderIdentityKey=KB,receiverIdentityKey=KA)
            elif t=="sendIce": tell(o,type="receivedIce",senderDeviceId=1,candidates=[c["opaque"] for c in m["candidates"]])
            elif t=="stateChange":
                state[n].append(m["state"]+(":"+m["reason"] if m.get("reason") else ""))
                if n=="b" and m["state"]=="Ringing": tell("b",type="accept")
                if m["state"]=="Connected": conn[n].set()
    rel=[asyncio.create_task(relay(n)) for n in "ab"]
    t0=time.time(); tell("a",type="createOutgoingCall",callId=CID,peerId="bob"); tell("a",**proceed)
    try: await asyncio.wait_for(asyncio.gather(conn["a"].wait(),conn["b"].wait()),20)
    except asyncio.TimeoutError: print("NOT CONNECTED",state); 
    print("connected in %.2fs"%(time.time()-t0), state)
    ra,wa=await asyncio.open_unix_connection(S["a"]); rb,wb=await asyncio.open_unix_connection(S["b"])
    await asyncio.sleep(1)
    got=[]; tm=[]
    async def rx():
        while True:
            x=await rb.readexactly(960); got.append(x); tm.append(time.time())
    async def drain():
        while await ra.read(9600): pass
    tasks=[asyncio.create_task(rx()),asyncio.create_task(drain())]
    await asyncio.sleep(.5)
    n=48000; f=(np.sin(2*np.pi*440*np.arange(n)/48000)*9000).astype("<i2")
    ts=time.time(); i=0
    while i<n:
        up=min(n,int((time.time()-ts+.2)*48000))
        wa.write(f[i:up].tobytes()); i=up; await asyncio.sleep(.02)
    await asyncio.sleep(1)
    x=np.frombuffer(b"".join(got),"<i2").astype(float).reshape(-1,480); rms=np.sqrt((x**2).mean(1)); on=rms>1000
    k=int(np.argmax(on)); y=x[on].ravel(); sp=np.abs(np.fft.rfft(y*np.hanning(len(y)))); hz=np.argmax(sp)*48000/len(y)
    print("tone: heard %.2fs of 1.00s, peak %.0f Hz, first heard %.0f ms after written, rms %.0f, %d frames"%(on.sum()/100,hz,(tm[k]-ts)*1000,rms[on].mean(),len(got)))
    tell("a",type="hangup"); P["a"].stdin.close(); P["a"].terminate()
    print("a exit", await asyncio.wait_for(P["a"].wait(),5)); P["b"].terminate(); print("b exit", await asyncio.wait_for(P["b"].wait(),5))
    print("left over:", glob.glob(f"{DIR}/*/*.sock"), state)
    [t.cancel() for t in rel+tasks]
asyncio.run(main())
