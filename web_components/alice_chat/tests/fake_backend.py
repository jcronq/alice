"""Local fake backend for browser tests of <alice-chat> (video + jump button).

Never talks to a real Alice. Serves the shared bundle plus:

  GET  /api/chat              history (seeded with ``seed`` messages)
  POST /api/chat              JSON or multipart; multipart parts are
                              streamed to disk *slowly* (so upload
                              progress is observable) and videos get real
                              frames via video_frames when ffmpeg exists
  POST /api/small             multipart endpoint with a 1 MB cap → 413
  GET  /api/chat/stream       SSE; rows pushed via /test/push arrive here
  POST /test/push             {text} → append an Alice row + SSE it
  POST /test/event            any SSE event, as is
  POST /test/draft            {turn_id, text} → SSE a chat.draft
  GET  /files/<name>          stored uploads (FileResponse → Range/206)
  GET  /api/chat/commands     the real slash-command list (page: ?commands=1)
  GET  /?theme=light|dark     host page, chat fills the viewport

Used by test_jump_video_playwright.py and scripts/shoot_video_jump.py.
"""

import asyncio
import json
import socket
import threading
import time
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>alice-chat local</title>
<style>
  html, body {{ margin: 0; height: 100%; }}
  body {{ background: {bg}; color: {fg}; font-family: system-ui;
         padding: env(safe-area-inset-top) env(safe-area-inset-right)
                  env(safe-area-inset-bottom) env(safe-area-inset-left);
         box-sizing: border-box; display: flex; flex-direction: column; }}
  alice-chat {{ flex: 1; min-height: 0; {vars} }}
</style></head>
<body>
  <alice-chat id="ac" endpoint="{endpoint}" history="/api/chat"
    stream="/api/chat/stream" instance-id="local-fake" poll-ms="60000"{voice}{commands}></alice-chat>
  <script type="module" src="/shared/alice-chat/alice-chat.js"></script>
</body></html>"""

LIGHT_VARS = ("--surface:#ffffff; --text:#1d1f24; --muted:#6b6f78; "
              "--border:rgba(0,0,0,0.12); --bubble-alice:#f0f2f5; "
              "--bubble-jason:#dbe7ff; --primary:#2f6fd6; --primary-fg:#fff;")


def make_app(store: Path, seed: int = 40, upload_delay_s: float = 0.0):
    from web_components.alice_chat import mount_alice_chat
    from web_components.alice_chat import video_frames as vf

    app = FastAPI()
    mount_alice_chat(app)
    store.mkdir(parents=True, exist_ok=True)
    rows: list[dict] = []
    subscribers: list[asyncio.Queue] = []
    base = time.time() - seed * 60
    for i in range(seed):
        rows.append({
            "id": f"seed-{i}",
            "from": "jason" if i % 2 == 0 else "alice",
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(base + i * 60)),
            "text": (f"Earlier message {i + 1}. " + ("Some longer text to wrap a bit. " * (i % 3))),
        })
    state = {"upload_delay": upload_delay_s}

    def now_iso() -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + f".{time.time_ns() % 10**6:06d}Z"

    def broadcast(ev: dict) -> None:
        for q in list(subscribers):
            q.put_nowait(ev)

    async def stream_multipart(request: Request, cap: int):
        """Tiny streaming multipart reader: good enough for browser
        FormData (fields + files). Reads slowly when upload_delay is set
        so upload progress can be observed."""
        from status_site import multipart_stream as mp
        import io

        chunks = bytearray()
        async for chunk in request.stream():
            chunks += chunk
            if state["upload_delay"]:
                await asyncio.sleep(state["upload_delay"])
        fields, files = mp.parse(io.BytesIO(bytes(chunks)), request.headers["content-type"],
                                 len(chunks), store / ".spool", max_file_bytes=cap, max_files=5)
        return fields, files

    @app.get("/", response_class=HTMLResponse)
    async def index(theme: str = "dark", endpoint: str = "/api/chat", voice: int = 0,
                    commands: int = 0):
        light = theme == "light"
        return PAGE.format(bg="#ffffff" if light else "#0f1116",
                           fg="#1d1f24" if light else "#e8e8ea",
                           vars=LIGHT_VARS if light else "", endpoint=endpoint,
                           voice=' voice-url="/api/voice"' if voice else "",
                           commands=' commands-url="/api/chat/commands" fit-viewport' if commands else "")

    @app.get("/api/chat/commands")
    async def commands():
        from alice_speaking.slash_commands import SLICE1_VERBS

        return {"commands": [c._asdict() for c in SLICE1_VERBS]}

    @app.get("/api/chat")
    async def hist():
        return JSONResponse({"messages": rows[-200:]})

    async def _send(request: Request, cap: int):
        from status_site import multipart_stream as mp

        ctype = request.headers.get("content-type", "")
        atts = []
        if ctype.startswith("multipart/"):
            try:
                fields, files = await stream_multipart(request, cap)
            except mp.MultipartError as e:
                return JSONResponse({"detail": e.msg}, status_code=e.code)
            for f in files:
                dest = store / f"{int(time.time() * 1000)}-{f.filename}"
                f.path.replace(dest)
                att = {"name": f.filename, "bytes": f.size, "url": "/files/" + dest.name,
                       "content_type": f.content_type}
                if vf.is_video(f.filename, f.content_type):
                    meta = await asyncio.to_thread(vf.process_video, dest)
                    att["video"] = meta
                    if meta.get("frames"):
                        att["poster_url"] = "/files/" + Path(meta["frames"][0]["path"]).name
                atts.append(att)
        else:
            fields = await request.json()
        row = {"id": f"u{len(rows)}", "from": "jason", "at": now_iso(),
               "text": fields.get("text", ""), "attachments": atts}
        if fields.get("client_id"):
            row["client_id"] = fields["client_id"]
        rows.append(row)
        return JSONResponse({"ok": True, "accepted": True, "user": row}, status_code=202)

    @app.post("/api/chat")
    async def send(request: Request):
        return await _send(request, 500 * 1024 * 1024)

    @app.post("/api/small")
    async def send_small(request: Request):
        return await _send(request, 1024 * 1024)

    @app.get("/files/{name}")
    async def files(name: str):
        p = (store / name).resolve()
        if p.parent != store.resolve() or not p.is_file():
            return JSONResponse({"detail": "not found"}, status_code=404)
        return FileResponse(p)

    @app.post("/test/push")
    async def push(request: Request):
        body = await request.json()
        n = int(body.get("count", 1))
        for _ in range(n):
            row = {"id": f"a{len(rows)}", "from": "alice", "at": now_iso(),
                   "text": body.get("text") or f"New reply #{len(rows)}"}
            rows.append(row)
            broadcast({"type": "chat.message", "row": row})
            await asyncio.sleep(0.01)
        return {"ok": True}

    @app.post("/test/draft")
    async def draft(request: Request):
        body = await request.json()
        broadcast({"type": "chat.draft", "turn_id": body.get("turn_id", "t1"),
                   "reply_index": 0, "text": body.get("text", "")})
        return {"ok": True}

    @app.post("/test/event")
    async def event(request: Request):
        broadcast(await request.json())
        return {"ok": True}

    @app.post("/test/config")
    async def config(request: Request):
        state.update(await request.json())
        return state

    @app.get("/api/chat/stream")
    async def stream(request: Request):
        q: asyncio.Queue = asyncio.Queue()
        subscribers.append(q)

        async def gen():
            try:
                yield b": hi\n\n"
                while True:
                    try:
                        ev = await asyncio.wait_for(q.get(), timeout=5)
                        yield ("data: " + json.dumps(ev) + "\n\n").encode()
                    except asyncio.TimeoutError:
                        yield b": keep-alive\n\n"
                    if await request.is_disconnected():
                        break
            finally:
                subscribers.remove(q)

        return StreamingResponse(gen(), media_type="text/event-stream")

    return app


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def serve(app):
    import uvicorn

    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)

    def stop():
        server.should_exit = True
        t.join(timeout=5)

    return f"http://127.0.0.1:{port}", stop
