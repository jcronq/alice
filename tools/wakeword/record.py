"""A small page to record the wake phrase with, on this computer only.

    python record.py --folder ~/wake-recordings [--phrase "Alice"] [--count 5] [--port 8799]

Then open the address it prints, in a browser on the same computer.  It listens on 127.0.0.1 alone, sends nothing
anywhere, and keeps exactly this: one WAV file per take, 16 kHz mono, in FOLDER/<your label>/<kind>-<number>.wav.  No
names, no log, no copy.  Delete the folder and it is gone.  Needs Python's standard library only."""

from __future__ import annotations

import argparse
import json
import re
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

RATE = 16000
MOST = RATE * 2 * 15  # 15 seconds
KINDS = {
    "near": ("Near", "About an arm's length from the microphone, in your normal voice.", "{p}"),
    "far": ("Far", "From across the room, three metres or more, in your normal voice.", "{p}"),
    "quiet": ("Quiet", "Softly, as if somebody were asleep next door.", "{p}"),
    "about": ("About her", "A sentence about her, not said to her. Say it as you would to somebody else.", ""),
}
ABOUT = ["{p} said it would rain.", "Ask {p} about it.", "I think {p} turned it off.", "Did {p} say when?", "{p} told me yesterday."]


def good(label: str, kind: str, n: int) -> bool:
    return re.fullmatch(r"[A-Za-z0-9_-]{1,20}", label) is not None and kind in KINDS and 1 <= n <= 999


def save(folder: Path, label: str, kind: str, n: int, pcm: bytes) -> Path:
    """One take as a WAV.  Raises ValueError on anything that isn't one."""
    if not good(label, kind, n) or not pcm or len(pcm) > MOST or len(pcm) % 2:
        raise ValueError("not a recording")
    d = folder / label
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{kind}-{n:02d}.wav"
    with wave.open(str(f), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)
    return f


PAGE = """<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Record the wake word</title><style>
body{font:18px/1.5 system-ui,sans-serif;max-width:38rem;margin:2rem auto;padding:0 1rem;color:#222;background:#fafafa}
#say{font-size:2rem;margin:1rem 0;min-height:3rem}button{font:inherit;padding:.7rem 1.4rem;margin:.2rem .4rem .2rem 0}
input{font:inherit;width:9rem}#bar{height:.6rem;background:#ddd}#bar div{height:100%;width:0;background:#2a7}.keep{color:#555;font-size:.95rem}
@media(prefers-color-scheme:dark){body{background:#181818;color:#eee}.keep{color:#aaa}#bar{background:#444}}</style>
<h1>Record the wake word</h1>
<p class="keep">Kept: one sound file per take, in <b>FOLDER</b> on this computer, under the label you give. Nothing is sent anywhere.
Delete the folder to delete everything.</p>
<p><label>Label (letters or digits, no name needed): <input id="who" value="A" maxlength="20"></label></p>
<h2 id="kind"></h2><p id="how"></p><div id="say"></div><div id="bar"><div></div></div>
<p><button id="go">Record</button><button id="again" disabled>Do the last one again</button><button id="skip">Next kind</button></p>
<p id="msg" role="status">Press Record (or the space bar), say it, and it stops by itself after SECS seconds.</p><audio id="play" controls hidden></audio>
<script>
const K=KINDS,ABOUT=ABOUTS,P=PHRASE,N=COUNT,SECS=SECONDS,$=i=>document.getElementById(i),names=Object.keys(K);
let k=0,n=1,busy=false,ctx,src;
function show(){const d=k>=names.length;if(d){$('kind').textContent='Done. Thank you.';$('how').textContent='';$('say').textContent='';$('go').disabled=$('skip').disabled=true;return}
 const [t,h]=K[names[k]];$('kind').textContent=t+' \\u2013 '+n+' of '+N;$('how').textContent=h;
 $('say').textContent='\\u201c'+(names[k]=='about'?ABOUT[(n-1)%ABOUT.length].replace('{p}',P):P)+'\\u201d'}
async function take(){if(busy||k>=names.length)return;busy=true;$('go').disabled=true;try{
 if(!ctx){const s=await navigator.mediaDevices.getUserMedia({audio:{echoCancellation:false,noiseSuppression:false,autoGainControl:false,channelCount:1}});
  ctx=new AudioContext();src=ctx.createMediaStreamSource(s)}
 await ctx.resume();const got=[],p=ctx.createScriptProcessor(4096,1,1),z=ctx.createGain();z.gain.value=0;
 p.onaudioprocess=e=>{const d=new Float32Array(e.inputBuffer.getChannelData(0));got.push(d);let m=0;for(const v of d)m=Math.max(m,Math.abs(v));$('bar').firstChild.style.width=Math.min(100,m*100)+'%'};
 src.connect(p);p.connect(z);z.connect(ctx.destination);$('msg').textContent='Recording \\u2026 say it now.';
 await new Promise(r=>setTimeout(r,SECS*1000));src.disconnect(p);p.disconnect();$('bar').firstChild.style.width=0;
 const all=new Float32Array(got.reduce((a,b)=>a+b.length,0));let o=0;for(const g of got){all.set(g,o);o+=g.length}
 const off=new OfflineAudioContext(1,Math.ceil(all.length*16000/ctx.sampleRate),16000),b=off.createBuffer(1,all.length,ctx.sampleRate);
 b.copyToChannel(all,0);const q=off.createBufferSource();q.buffer=b;q.connect(off.destination);q.start();
 const y=(await off.startRendering()).getChannelData(0),i16=Int16Array.from(y,v=>Math.max(-32768,Math.min(32767,Math.round(v*32767))));
 let m=0;for(const v of i16)m=Math.max(m,Math.abs(v));
 const r=await fetch('/take?label='+encodeURIComponent($('who').value)+'&kind='+names[k]+'&n='+n,{method:'POST',headers:{'X-Wakeword':'1'},body:i16.buffer});
 if(!r.ok)throw Error(await r.text());$('msg').textContent='Saved as '+(await r.text())+(m>32000?'. Too loud: it clipped, better do it again.':m<100?'. Almost silent: is that the right microphone?':'.');
 last=[k,n];$('again').disabled=false;if(++n>N){n=1;k++}show()}catch(e){$('msg').textContent='Not saved: '+e.message}busy=false;$('go').disabled=k>=names.length}
let last;$('go').onclick=take;$('again').onclick=()=>{if(last&&!busy){[k,n]=last;show();$('go').disabled=$('skip').disabled=false;$('msg').textContent='Record it again; the new take replaces the old one.'}};
$('skip').onclick=()=>{if(!busy){k++;n=1;show()}};
addEventListener('keydown',e=>{if(e.code=='Space'&&e.target.tagName!='INPUT'&&e.target.tagName!='BUTTON'){e.preventDefault();take()}});show();
</script></html>"""


def page(folder: Path, phrase: str, count: int, seconds: float) -> str:
    kinds = {k: v[:2] for k, v in KINDS.items()}
    out = PAGE
    for a, b in (("KINDS", json.dumps(kinds)), ("ABOUTS", json.dumps(ABOUT)), ("PHRASE", json.dumps(phrase)), ("COUNT", str(count)),
                 ("SECONDS", str(seconds)), ("SECS seconds", f"{seconds:g} seconds"),
                 ("FOLDER", str(folder).replace("&", "&amp;").replace("<", "&lt;"))):  # fmt: skip
        out = out.replace(a, b)
    return out


def serve(folder: Path, phrase: str, count: int, port: int, seconds: float = 4.0) -> ThreadingHTTPServer:
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):  # keeps no log
            pass

        def answer(self, code: int, body: str, kind: str = "text/plain"):
            b = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", f"{kind}; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b)

        def ours(self) -> bool:
            """Asked for by this page: another website open in the same browser can't name this host."""
            return self.headers.get("Host", "").split(":")[0] in ("127.0.0.1", "localhost")

        def do_GET(self):
            if self.path != "/" or not self.ours():
                return self.answer(404, "nothing here")
            self.answer(200, page(folder, phrase, count, seconds), "text/html")

        def do_POST(self):
            from urllib.parse import parse_qs, urlsplit

            u = urlsplit(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            size = int(self.headers.get("Content-Length") or 0)
            # the extra header makes a browser ask first when another site tries this, and nobody answers that
            if u.path != "/take" or not self.ours() or self.headers.get("X-Wakeword") != "1" or not 0 < size <= MOST:
                return self.answer(400, "not a recording")
            try:
                f = save(folder, q.get("label", ""), q.get("kind", ""), int(q.get("n", "0")), self.rfile.read(size))
            except ValueError:
                return self.answer(400, "a label is 1 to 20 letters, digits, - or _")
            self.answer(200, f"{f.parent.name}/{f.name}")

    return ThreadingHTTPServer(("127.0.0.1", port), H)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--folder", type=Path, required=True)
    p.add_argument("--phrase", default="Alice")
    p.add_argument("--count", type=int, default=5, help="takes of each of the four kinds: 5 make twenty in all")
    p.add_argument("--port", type=int, default=8799)
    a = p.parse_args()
    a.folder = a.folder.expanduser().resolve()
    s = serve(a.folder, a.phrase, a.count, a.port)
    print(f"Open http://127.0.0.1:{s.server_port}/ in a browser on this computer.  Recordings go to {a.folder} and nowhere else.  Ctrl-C ends it.")
    try:
        s.serve_forever()
    except KeyboardInterrupt:
        pass
