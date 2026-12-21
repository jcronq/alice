#!/usr/bin/env python3
"""Playwright pass over the Services tab with a fake container runtime,
in both supervisor modes (all local, no live Alice):

  * s6     — fake ``podman exec`` answers s6-svstat like production
  * no-s6  — no /run/service; ``python -m alice_speaking`` is PID 1 (Bazzite)

Screenshots desktop (1400x900) + phone (390x844) per mode and checks:
s6 → speaking "up" with Restart/Stop; no-s6 → speaking "up" (pid 1),
every other row "not used", zero action buttons, no "missing".

  python3 scripts/verify_services_no_s6.py --out /tmp/services-shots
"""
from __future__ import annotations

import argparse
import asyncio
import os
import site
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_local_backends import APP_DIR, PASSWORD, PHONE, free_port, make_home  # noqa: E402
from _nav import open_tab  # noqa: E402

FAKE_PODMAN = textwrap.dedent('''\
    #!/usr/bin/env python3
    # Fake `podman exec <container> ...` for the Services tab.
    import os, sys
    args = sys.argv[sys.argv.index("exec") + 2:]
    s6 = os.environ["FAKE_S6"] == "1"
    if args[0] == "sh":
        if s6:
            print("s6")
        else:
            print("no-s6")
            print("      1    7269 /opt/alice-venv/bin/python -m alice_speaking")
            print("    159       0 sh -c probe")
        sys.exit(0)
    if args[0] == "/command/s6-svstat" and s6:
        name = args[1].rsplit("/", 1)[-1]
        if name == "alice-speaking":
            print("up (pid 84889 pgid 84889) 34412 seconds")
        elif name == "alice-embedder":
            sys.stderr.write("s6-svstat: fatal: unable to read status\\n"); sys.exit(1)
        else:
            print("down 0 seconds, ready 42 seconds")
        sys.exit(0)
    sys.stderr.write("exec: not found\\n"); sys.exit(127)
    ''')


def start(root: Path, s6: bool, bindir: Path) -> tuple[subprocess.Popen, str]:
    home = make_home(root)
    port = free_port()
    env = {
        **os.environ, "HOME": str(home), "PYTHONUSERBASE": site.getuserbase(),
        "PATH": f"{bindir}:{os.environ['PATH']}", "FAKE_S6": "1" if s6 else "0",
        "ALICE_MIND": str(root / "mind"), "ALICE_REPO": str(APP_DIR.parents[1]),
        "ALICE_CONSOLE_ENV_FILE": str(root / "alice.env"),
        "ALICE_CONSOLE_CHAT_MODE": "podman-exec", "ALICE_CONSOLE_CONTAINER_RUNTIME": "podman",
        "ALICE_CONSOLE_CONTAINER": "alice" if s6 else "experimental-alice",
        "ALICE_CONSOLE_INSTANCE": "production" if s6 else "experimental",
        "ALICE_CONSOLE_LITELLM_URL": "http://127.0.0.1:9", "ALICE_CONSOLE_LLM_PROXY_URL": "",
        "ALICE_CONSOLE_SPENDLOG_URL": "", "ALICE_CONSOLE_LLAMA_SERVERS": "[]",
        "ALICE_CONSOLE_CHAT_ATTACH_DIR": str(root / "att"),
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)],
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
    raise RuntimeError((root / "console.log").read_text()[-3000:])


async def check(base: str, mode: str, out: Path) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        for label, vp in (("desktop", {"width": 1400, "height": 900}), ("phone", PHONE)):
            page = await (await browser.new_context(viewport=vp)).new_page()
            await page.goto(f"{base}/login")
            await page.fill("#username", "jason")
            await page.fill("#password", PASSWORD)
            await page.click('.login-form button[type="submit"]')
            await page.wait_for_selector("#profileBtn", timeout=10000)
            await open_tab(page, 'services')
            await page.wait_for_selector("#servicesBody tr", timeout=10000)
            await page.wait_for_timeout(500)
            rows = [r.lower() for r in await page.locator("#servicesBody tr").all_inner_texts()]
            n_btn = await page.locator("#servicesBody button").count()
            header = await page.locator(".services-header h2").inner_text()
            speaking = next((r for r in rows if r.startswith("alice-speaking")), "")
            if "up" not in speaking:
                fails.append(f"{mode}/{label}: speaking row {speaking!r}")
            if mode == "no-s6":
                if "1" not in speaking.split():
                    fails.append(f"{mode}/{label}: speaking pid not 1: {speaking!r}")
                if n_btn:
                    fails.append(f"{mode}/{label}: {n_btn} action buttons (want 0)")
                if any("missing" in r for r in rows):
                    fails.append(f"{mode}/{label}: a row reads missing")
                if sum("not used" in r for r in rows) != len(rows) - 1:
                    fails.append(f"{mode}/{label}: not every non-speaking row is 'not used'")
                if "no s6" not in header:
                    fails.append(f"{mode}/{label}: header {header!r}")
            else:
                if n_btn == 0 or "s6 services" not in header:
                    fails.append(f"{mode}/{label}: s6 mode lost actions/header ({n_btn}, {header!r})")
            shot = out / f"services-{mode}-{label}.png"
            await page.screenshot(path=str(shot), full_page=True)
            print(f"  {shot}  header={header!r} buttons={n_btn}")
        await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/services-shots")
    out = Path(ap.parse_args().out)
    out.mkdir(parents=True, exist_ok=True)
    fails: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        bindir = Path(td) / "bin"
        bindir.mkdir()
        (bindir / "podman").write_text(FAKE_PODMAN)
        (bindir / "podman").chmod(0o755)
        for mode in ("s6", "no-s6"):
            root = Path(td) / mode
            root.mkdir()
            proc, base = start(root, mode == "s6", bindir)
            try:
                fails += asyncio.run(check(base, mode, out))
            finally:
                proc.terminate()
    for f in fails:
        print("FAIL", f)
    print("OK" if not fails else f"{len(fails)} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
