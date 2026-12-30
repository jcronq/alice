#!/usr/bin/env python3
"""Playwright pass over LOCAL alice-console instances in both host configs.

Spins up, all on loopback and all fake (no live Alice, no live LLM):
  * a fake status-site (chat store + SSE)          — for the aimax1 config
  * a fake ``podman`` on PATH that answers like ``alice-client -p``
                                                   — for the Bazzite config
  * a fake llama-server (/slots, /props) + fake alice-hostinfo
then runs this tree's console twice — ``CHAT_MODE=statussite`` and
``CHAT_MODE=podman-exec`` — and for each:
  * full-page screenshot of every tab
  * chat: send "ping" once → exactly one user bubble + one reply, the
    backend saw exactly one send; reload → still exactly one of each
  * Inference tab renders the fake server's card, slots and GPU pills

  python3 scripts/verify_local_backends.py --out screenshots/local-backends

Exit 0 = all checks passed. Needs: playwright (+ chromium), fastapi, uvicorn.
"""
from __future__ import annotations

import argparse
import asyncio
import atexit
import base64
import hashlib
import json
import logging
import os
import secrets
import site
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from _nav import open_tab  # noqa: E402

APP_DIR = Path(__file__).resolve().parents[1]
TABS = ["chat", "config", "services", "inference", "models", "credentials", "account"]
PASSWORD = "local-test-pw"
# aimax1 runs its llama-servers locally; Bazzite points at another host's.
# 127.0.0.2 is still loopback, but the console treats it as remote (it's
# not 127.0.0.1/localhost/::1), so the remote service-state path runs.
LLAMA_HOST = {"statussite": "127.0.0.1", "podman-exec": "127.0.0.2"}
PHONE = {"width": 390, "height": 844}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def serve(app: FastAPI, port: int, host: str = "127.0.0.1") -> bool:
    """Run a FastAPI app on a daemon thread. False if the port is taken."""
    try:
        with socket.socket() as s:
            s.bind((host, port))
    except OSError:
        return False
    srv = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()

    def stop() -> None:
        logging.getLogger("uvicorn.error").disabled = True   # cut-off streams are expected here
        srv.should_exit = srv.force_exit = True
        th.join(5)
    # A server still running while Python shuts down can crash it (exit -11).
    atexit.register(stop)
    for _ in range(50):
        if srv.started:
            return True
        time.sleep(0.1)
    return False


# ─── fakes ───────────────────────────────────────────────────────────────


def fake_status_site(rows: list[dict], sends: list[dict]) -> FastAPI:
    app = FastAPI()

    @app.get("/api/chat")
    async def get_chat(limit: int = 200):
        return {"messages": rows[-limit:]}

    @app.post("/api/chat")
    async def post_chat(req: Request):
        d = await req.json()
        sends.append(d)
        now = datetime.now(timezone.utc)
        row = {"from": "jason", "at": now.isoformat(), "text": d["text"], "files": [], "attachments": []}
        if d.get("client_id"):
            row["client_id"] = d["client_id"]
        rows.append(row)
        rows.append({"from": "alice", "at": datetime.now(timezone.utc).isoformat(), "text": "pong (statussite)"})
        return {"ok": True}

    @app.get("/api/events")
    async def events():
        async def gen():
            yield b'data: {"type":"snapshot"}\n\n'
            while True:
                await asyncio.sleep(15)
                yield b": keepalive\n\n"
        return StreamingResponse(gen(), media_type="text/event-stream")

    return app


def fake_llama() -> FastAPI:
    app = FastAPI()

    @app.get("/slots")
    async def slots():
        return [
            {"id": 0, "n_ctx": 65536, "is_processing": True, "id_task": 42,
             "n_prompt_tokens_processed": 1200, "n_prompt_tokens_cache": 800,
             "next_token": [{"n_decoded": 37, "n_remain": 463, "has_next_token": True}]},
            {"id": 1, "n_ctx": 65536, "is_processing": False},
        ]

    @app.get("/props")
    async def props():
        return {"model_alias": "fake-qwen", "total_slots": 2, "build_info": "fake"}

    return app


def fake_hostinfo() -> FastAPI:
    app = FastAPI()

    @app.get("/api/v1/gpu")
    async def gpu():
        return {"device": "radeon", "name": "Fake GPU", "vram_bytes_used": 32 << 30,
                "vram_bytes_total": 64 << 30, "vram_used_pct": 50.0, "gtt_bytes_used": 1 << 30,
                "gtt_bytes_total": 8 << 30, "gtt_used_pct": 12.5, "busy_pct": 77,
                "temp_c": 55.0, "power_w": 80.0}

    @app.get("/api/v1/host")
    async def host():
        return {"hostname": "fakehost", "load_avg_1m": 1.5, "ram_bytes_used": 20 << 30,
                "ram_bytes_total": 128 << 30, "ram_bytes_available": 108 << 30,
                "swap_bytes_used": 0, "swap_bytes_total": 0}

    return app


FAKE_PODMAN = textwrap.dedent('''\
    #!/usr/bin/env python3
    # Fake `podman exec -i ... alice-client --socket S [--json] -p -` — logs the
    # call. The prompt arrives on stdin (never argv); reading to EOF proves
    # the console closes stdin (a missing close would hang the turn).
    import json, os, sys
    prompt = sys.stdin.read() if sys.argv[-2:] == ["-p", "-"] else None
    with open(os.environ["FAKE_PODMAN_LOG"], "a") as f:
        f.write(json.dumps(sys.argv[1:]) + "\\n")
    if prompt is not None and any(prompt.strip() and prompt.strip() in a for a in sys.argv):
        sys.exit("prompt leaked into argv")
    if "-p" in sys.argv and "--json" in sys.argv:
        for ev in ({"type": "ack"}, {"type": "chunk", "text": "pong (podman-exec)"}, {"type": "done"}):
            print(json.dumps(ev), flush=True)
    elif "-p" in sys.argv:
        print("pong (podman-exec)")
    ''')


def make_home(root: Path) -> Path:
    home = root / "home"
    (home / ".config/alice-console").mkdir(parents=True)
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(PASSWORD.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()  # noqa: E731
    (home / ".config/alice-console/auth.json").write_text(json.dumps({
        "username": "jason", "hash": b64(h), "salt": b64(salt),
        "session_key": b64(secrets.token_bytes(32)),
        "params": {"n": 2**14, "r": 8, "p": 1, "dklen": 32},
    }))
    mind = root / "mind"
    (mind / "config").mkdir(parents=True)
    (mind / "inner/status-server").mkdir(parents=True)
    (mind / "inner/status-server/key").write_text("fake-key\n")
    (mind / "config/model.yml").write_text(textwrap.dedent("""\
        speaking:
          harness: pi
          backend: litellm
          model: fake-qwen
        thinking:
          harness: pi
          backend: litellm
          model: fake-qwen
        """))
    (mind / "config/pi-models.json").write_text('{"providers": {}}\n')
    (mind / "config/principals.yaml").write_text("principals: []\n")
    (root / "alice.env").write_text("ANTHROPIC_API_KEY=sk-fake-0000\n")
    return home


def start_console(root: Path, mode: str, ports: dict, bindir: Path,
                  extra_env: dict | None = None) -> tuple[subprocess.Popen, str]:
    home = make_home(root)
    port = free_port()
    env = {
        **os.environ,
        "HOME": str(home),
        # Keep the caller's user site-packages visible despite the fake HOME.
        "PYTHONUSERBASE": site.getuserbase(),
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "ALICE_MIND": str(root / "mind"),
        "ALICE_REPO": str(APP_DIR.parents[1]),
        "ALICE_CONSOLE_ENV_FILE": str(root / "alice.env"),
        "ALICE_CONSOLE_CHAT_MODE": mode,
        "ALICE_CONSOLE_STATUS_SITE_URL": f"http://127.0.0.1:{ports['status']}",
        "ALICE_CONSOLE_LITELLM_URL": "http://127.0.0.1:9",
        "ALICE_CONSOLE_LLM_PROXY_URL": "",
        "ALICE_CONSOLE_SPENDLOG_URL": "",
        "ALICE_CONSOLE_LLAMA_SERVERS": json.dumps(
            [{"name": "fake-qwen", "port": ports["llama"], "service": "fake-llama.service",
              "host": LLAMA_HOST[mode]}]
        ),
        "ALICE_CONSOLE_CHAT_ATTACH_DIR": str(root / "att"),
        "ALICE_CONSOLE_SKIP_BOUNCE": "1",
        "FAKE_PODMAN_LOG": str(root / "podman.log"),
        # backend/serve.py (the systemd launcher): main listener here; the
        # home-proxy listener only when a caller passes a port for it.
        "ALICE_CONSOLE_HOST": "127.0.0.1",
        "ALICE_CONSOLE_PORT": str(port),
        "ALICE_CONSOLE_HOME_PROXY_PORT": "0",
    }
    if "hostinfo" in ports:
        env["ALICE_CONSOLE_HOSTINFO_PORT"] = str(ports["hostinfo"])
    env |= extra_env or {}
    if mode == "podman-exec":
        env |= {"ALICE_CONSOLE_INSTANCE": "experimental", "ALICE_CONSOLE_CONTAINER": "experimental-alice",
                "ALICE_CONSOLE_CONTAINER_RUNTIME": "podman"}
    else:
        # Services tab shells `sudo -n docker`; point the runtime at a
        # missing binary so it fails fast and harmlessly.
        env |= {"ALICE_CONSOLE_INSTANCE": "production", "ALICE_CONSOLE_CONTAINER_RUNTIME": "no-such-runtime"}
    proc = subprocess.Popen(
        [sys.executable, "-m", "backend.serve"],
        cwd=APP_DIR, env=env, stdout=open(root / "console.log", "w"), stderr=subprocess.STDOUT,
    )
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if httpx.get(f"{base}/healthz", timeout=1).status_code == 200:
                return proc, base
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    proc.kill()
    raise RuntimeError(f"console ({mode}) failed to start:\n{(root / 'console.log').read_text()[-3000:]}")


# ─── browser checks ──────────────────────────────────────────────────────


async def count_bubbles(page, text: str) -> int:
    return await page.locator("alice-chat").locator(".chat-bubble", has_text=text).count()


async def check_instance(base: str, mode: str, out: Path, backend_sends) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    reply = f"pong ({mode})"
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        page = await (await browser.new_context(viewport={"width": 1400, "height": 900})).new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        # The console sends a strict CSP; any violation means the UI broke.
        csp: list[str] = []
        page.on("console", lambda m: csp.append(m.text) if "Content Security Policy" in m.text else None)

        await page.goto(f"{base}/login")
        await page.fill("#username", "jason")
        await page.fill("#password", PASSWORD)
        await page.click('.login-form button[type="submit"]')
        await page.wait_for_selector("#profileBtn", timeout=10000)
        want_inst = "experimental" if mode == "podman-exec" else "production"
        # Filled in once /api/me answers; the button above is there before that.
        label = page.locator("#instanceOption")
        try:
            await label.filter(has_text=want_inst).wait_for(state="attached", timeout=10000)
        except Exception:
            pass
        chip = await label.text_content()
        if chip != want_inst:
            fails.append(f"{mode}: instance label {chip!r} != {want_inst!r}")

        # Chat: one send → one user bubble + one reply, before and after reload.
        ta = page.locator("alice-chat").locator("textarea")
        await ta.wait_for(timeout=10000)
        await ta.fill("ping")
        await page.locator("alice-chat").locator('form.chat-composer button[type="submit"]').click()
        try:
            await page.locator("alice-chat").locator(".chat-bubble", has_text=reply).first.wait_for(timeout=15000)
        except Exception:
            fails.append(f"{mode}: reply never rendered")
        await page.wait_for_timeout(4000)  # let SSE + 3s poll reconcile
        for phase in ("before-reload", "after-reload"):
            if phase == "after-reload":
                await page.reload()
                await page.wait_for_selector("#profileBtn", timeout=10000)
                try:
                    await page.locator("alice-chat").locator(".chat-bubble", has_text=reply).first.wait_for(timeout=10000)
                except Exception:
                    fails.append(f"{mode}: reply missing after reload")
                await page.wait_for_timeout(1500)
            n_user = await page.locator("alice-chat").locator(".chat-bubble.jason", has_text="ping").count()
            n_reply = await count_bubbles(page, reply)
            if (n_user, n_reply) != (1, 1):
                fails.append(f"{mode} {phase}: user bubbles={n_user} replies={n_reply} (want 1/1)")
        if (n := backend_sends()) != 1:
            fails.append(f"{mode}: backend received {n} sends (want 1)")

        for tab in TABS:
            await open_tab(page, tab)
            if tab == "inference":
                try:
                    await page.wait_for_selector(".inf-card .inf-card-pills", timeout=10000)
                    await page.wait_for_function(
                        "() => document.querySelector('.inf-card') && document.querySelector('.inf-card').innerText.includes('Fake GPU')",
                        timeout=10000,
                    )
                    txt = await page.locator(".inf-card").first.inner_text()
                    for needle in ("fake-qwen", f"{LLAMA_HOST[mode]}:", "gpu busy", "77%", "gen 37 / 500"):
                        if needle not in txt.lower():
                            fails.append(f"{mode}: inference card missing {needle!r}")
                    if LLAMA_HOST[mode] != "127.0.0.1":
                        # Remote server: no local unit, so state comes from the /slots probe.
                        badge = await page.locator(".inf-card-meta .badge").first.inner_text()
                        if badge.strip() != "active":
                            fails.append(f"{mode}: remote service badge {badge!r} != 'active'")
                except Exception as e:
                    fails.append(f"{mode}: inference tab did not render ({type(e).__name__})")
            else:
                await page.wait_for_timeout(1200)
            await page.screenshot(path=str(out / f"{mode}-{tab}.png"), full_page=True)
        await page.set_viewport_size(PHONE)
        for tab in ("chat", "inference"):
            await open_tab(page, tab)
            await page.wait_for_timeout(1500)
            await page.screenshot(path=str(out / f"{mode}-{tab}-phone.png"), full_page=True)
        if errors:
            fails.append(f"{mode}: page errors: {errors[:3]}")
        if csp:
            fails.append(f"{mode}: CSP violations: {csp[:3]}")
        await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(APP_DIR / "screenshots/local-backends"))
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    rows: list[dict] = []
    sends: list[dict] = []
    ports = {"status": free_port(), "llama": free_port(), "hostinfo": free_port()}
    assert serve(fake_status_site(rows, sends), ports["status"])
    assert serve(fake_llama(), ports["llama"])
    for host in set(LLAMA_HOST.values()):
        if host != "127.0.0.1":
            assert serve(fake_llama(), ports["llama"], host)
        assert serve(fake_hostinfo(), ports["hostinfo"], host)

    fails: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        bindir = Path(td) / "bin"
        bindir.mkdir()
        (bindir / "podman").write_text(FAKE_PODMAN)
        (bindir / "podman").chmod(0o755)
        for mode in ("statussite", "podman-exec"):
            root = Path(td) / mode
            root.mkdir()
            proc, base = start_console(root, mode, ports, bindir)
            try:
                if mode == "statussite":
                    counter = lambda: len(sends)  # noqa: E731
                else:
                    log = root / "podman.log"
                    counter = lambda: sum(  # noqa: E731
                        1 for ln in log.read_text().splitlines() if "-p" in json.loads(ln)
                    ) if log.exists() else 0
                fails += asyncio.run(check_instance(base, mode, out, counter))
            finally:
                proc.terminate()
                proc.wait(10)
    for f in fails:
        print("FAIL", f)
    print(f"screenshots: {out}")
    print("OK" if not fails else f"{len(fails)} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
