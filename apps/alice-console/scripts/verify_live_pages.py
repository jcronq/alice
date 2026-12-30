#!/usr/bin/env python3
"""Published pages are live — no reload needed (console Pages nav + status-site tabs).

All loopback, all temp: one temp STATUS_DIR (``pages.json`` + ``<slug>.md``)
served by
  * the REAL status site (``status_site.server.make_server``), and
  * a fake status site for the local console (pages.json / <slug>.md read from
    the same temp dir on every request).

For desktop 1440x900 and iPhone 390x844, without ever reloading:
  console  — open a page and scroll down; publish a new page in pages.json →
             it shows in the nav (top tabs / phone Pages sheet); rewrite the open
             page's markdown → #pageBody updates, scroll position kept, no
             "Loading…" flash; hide the new page → it disappears; while the tab
             is hidden no polls; on visible it refreshes at once.
  render   — `#hex` inline code gets a colour chip and ▇ cells in that row take
             the colour; tables scroll sideways on a phone; ``assets/…`` images
             render as proxied thumbnails that open full size; the real
             style-bible page (read-only copy, if present) renders every image.
  status   — publish a new page in pages.json → its tab appears; hide it → gone.

  python3 apps/alice-console/scripts/verify_live_pages.py --out /tmp/live-pages
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
import threading
from pathlib import Path

from fastapi.responses import JSONResponse, PlainTextResponse

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path.insert(0, str(HERE))
sys.path[:0] = [str(REPO / "src"), str(REPO)]
from verify_local_backends import fake_llama, fake_status_site, free_port, serve, start_console  # noqa: E402
from verify_nav_redesign import login  # noqa: E402

from tests import esm_sh  # noqa: E402

KEY = "fake-key"
POLL_WAIT_MS = 12000  # pages poll every 5 s; allow two periods + render
LONG_MD = "# Style bible\n\n" + "\n\n".join(f"Paragraph {i}: palette, line weight, framing." for i in range(80))
VIEWPORTS = (("desktop", 1440, 900, False), ("iphone", 390, 844, True))


def write_pages(d: Path, pages: list[dict]) -> None:
    (d / "pages.json").write_text(json.dumps(pages))


def console_status_app(status_dir: Path):
    app = fake_status_site([], [])

    @app.get("/pages.json")
    async def pages():
        return JSONResponse(json.loads((status_dir / "pages.json").read_text()))

    @app.get("/assets/{path:path}")
    async def asset(path: str):
        from fastapi.responses import FileResponse
        p = (status_dir / "assets" / path).resolve()
        if not p.is_relative_to((status_dir / "assets").resolve()) or not p.is_file():
            return PlainTextResponse("missing", status_code=404)
        return FileResponse(p)

    @app.get("/{slug}.md")
    async def page(slug: str):
        p = status_dir / f"{slug}.md"
        return PlainTextResponse(p.read_text()) if p.is_file() else PlainTextResponse("missing", status_code=404)

    return app


def start_real_status_site(status_dir: Path, tmp: Path):
    from status_site.server import Config, make_server
    cfg = Config(status_dir=status_dir, surface_dir=tmp / "surface", upload_dir=tmp / "uploads",
                 key=KEY, port=0, host="127.0.0.1")
    srv = make_server(cfg)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


async def wait_text(page, text: str, timeout_ms: int) -> bool:
    # Python-side poll: the console's CSP (no unsafe-eval) breaks wait_for_function.
    for _ in range(max(1, timeout_ms // 250)):
        if text in await page.locator("#pageBody").inner_text():
            return True
        await page.wait_for_timeout(250)
    return False


async def set_hidden(page, hidden: bool) -> None:
    await page.evaluate("""h => {
      Object.defineProperty(document, 'hidden', {configurable: true, get: () => h});
      Object.defineProperty(document, 'visibilityState', {configurable: true, get: () => h ? 'hidden' : 'visible'});
      document.dispatchEvent(new Event('visibilitychange'));
    }""", hidden)


async def check_console(browser, base: str, sd: Path, out: Path) -> list[str]:
    fails: list[str] = []
    for tag, w, h, mobile in VIEWPORTS:
        write_pages(sd, [{"slug": "index", "title": "Overview"}, {"slug": "engine", "title": "Engine"}])
        (sd / "engine.md").write_text(LONG_MD)
        (sd / "style-bible.md").write_text("# Style bible\n\nFirst cut.\n")
        ctx = await browser.new_context(viewport={"width": w, "height": h}, is_mobile=mobile,
                                        has_touch=mobile, device_scale_factor=2 if mobile else 1)
        page = await ctx.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page_fetches: list[str] = []
        page.on("request", lambda r: page_fetches.append(r.url) if "/api/nav/page" in r.url else None)
        await login(page, base)
        reloads = await page.evaluate("performance.getEntriesByType('navigation').length")

        # open the long page, scroll down
        if mobile:
            await page.click("#pagesSheetBtn"); await page.click('#pagesSheetList [data-slug="engine"]')
        else:
            await page.click('#pageTabs [data-slug="engine"]')
        await page.wait_for_selector("#pageBody h1")
        await page.evaluate("""() => { window.scrollTo(0, 600);
          for (let el = document.querySelector('#pageBody'); el; el = el.parentElement) if (el.scrollHeight > el.clientHeight + 10) el.scrollTop = 600; }""")
        scroll_js = """() => { let m = document.scrollingElement.scrollTop;
          for (let el = document.querySelector('#pageBody'); el; el = el.parentElement) m = Math.max(m, el.scrollTop); return m; }"""
        # watch for a Loading… flash
        await page.evaluate("""() => { window.__flash = 0;
          new MutationObserver(() => { if (/Loading/.test(document.querySelector('#pageBody').textContent)) window.__flash++; })
            .observe(document.querySelector('#pageBody'), {childList: true, subtree: true, characterData: true}); }""")

        # 1. publish a new page → appears in nav, no reload
        write_pages(sd, [{"slug": "index", "title": "Overview"}, {"slug": "engine", "title": "Engine"},
                         {"slug": "style-bible", "title": "Style bible"}])
        sel = '#pagesSheetList [data-slug="style-bible"]' if mobile else '#pageTabs [data-slug="style-bible"]'
        try:
            await page.wait_for_selector(sel, state="attached", timeout=POLL_WAIT_MS)
        except Exception:
            fails.append(f"{tag}: new page did not appear in the nav without reload")
        if mobile:
            await page.click("#pagesSheetBtn"); await page.wait_for_timeout(300)
            await page.screenshot(path=str(out / f"console-{tag}-sheet-new-page.png"), full_page=True)
            # the open sheet must survive an unchanged poll
            await page.wait_for_timeout(6000)
            if await page.locator("#pagesSheet").is_hidden():
                fails.append(f"{tag}: Pages sheet closed by an unchanged poll")
            await page.keyboard.press("Escape")
        else:
            await page.screenshot(path=str(out / f"console-{tag}-new-page.png"))

        # 2. edit the open page's markdown → content updates, scroll kept, no flash
        await page.wait_for_timeout(200)
        before = await page.evaluate(scroll_js)
        if before < 300:
            fails.append(f"{tag}: could not scroll the page (scrollTop={before})")
        (sd / "engine.md").write_text(LONG_MD.replace("Paragraph 3:", "Paragraph 3 (EDITED):"))
        if not await wait_text(page, "EDITED", POLL_WAIT_MS):
            fails.append(f"{tag}: open page content did not refresh after its markdown changed")
        after = await page.evaluate(scroll_js)
        if abs(after - before) > 2:
            fails.append(f"{tag}: scroll position lost on refresh ({before} → {after})")
        if await page.evaluate("window.__flash"):
            fails.append(f"{tag}: 'Loading…' flashed during a live refresh")
        await page.screenshot(path=str(out / f"console-{tag}-edited.png"))

        # 3. hide the new page → disappears
        write_pages(sd, [{"slug": "index", "title": "Overview"}, {"slug": "engine", "title": "Engine"},
                         {"slug": "style-bible", "title": "Style bible", "hidden": True}])
        try:
            await page.wait_for_selector(sel, state="detached", timeout=POLL_WAIT_MS)
        except Exception:
            fails.append(f"{tag}: hidden page still in the nav")

        # 4. hidden tab → no polling; visible → refresh at once
        await set_hidden(page, True)
        await page.wait_for_timeout(500)
        n = len(page_fetches)
        (sd / "engine.md").write_text(LONG_MD.replace("Paragraph 3:", "Paragraph 3 (WHILE HIDDEN):"))
        await page.wait_for_timeout(11000)
        if len(page_fetches) != n:
            fails.append(f"{tag}: polled {len(page_fetches) - n}x while the tab was hidden")
        await set_hidden(page, False)
        if not await wait_text(page, "WHILE HIDDEN", 1500):
            fails.append(f"{tag}: no immediate refresh when the tab became visible")

        if await page.evaluate("performance.getEntriesByType('navigation').length") != reloads:
            fails.append(f"{tag}: page reloaded")
        if errors:
            fails.append(f"{tag}: page errors {errors[:3]}")
        await ctx.close()
    return fails


RENDER_MD = """# Render check

| Role | Swatch | Hex | Used for |
|---|---|---|---|
| Valley ochre | ▇ | `#C9A35B` | fields, sunlight, Windholm timber, a long cell so the phone has to scroll sideways |
| Ember red | ▇ | `#D2553A` | fire |

| Id | Wide |
|---|---|
| `an_extremely_long_entity_identifier_that_cannot_wrap_anywhere_on_a_phone` | x |

Not a colour: `#define`, and a code block:

```
#C9A35B
```

| Id | Description |
|---|---|
| ![thumb_room](assets/render/rooms/thumb_room.webp) `thumb_room` | A room. |

![wide](assets/render/wide.webp)
"""


async def check_render(browser, base: str, sd: Path, out: Path) -> list[str]:
    """Hex swatches, ▇ cells coloured, tables scroll (phone), assets/ images → thumbnails + lightbox."""
    from PIL import Image
    (sd / "assets/render/rooms").mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (512, 288), (201, 163, 91)).save(sd / "assets/render/rooms/thumb_room.webp")
    Image.new("RGB", (1024, 400), (93, 115, 135)).save(sd / "assets/render/wide.webp")
    (sd / "render-check.md").write_text(RENDER_MD)
    real = Path.home() / "alice-mind/inner/status"
    extra = []
    if (real / "style-bible.md").is_file():  # read-only copy of the real page + its thumbnails
        import shutil
        shutil.copyfile(real / "style-bible.md", sd / "style-bible.md")
        if (real / "assets/style-bible").is_dir():
            shutil.copytree(real / "assets/style-bible", sd / "assets/style-bible", dirs_exist_ok=True)
        extra = [{"slug": "style-bible", "title": "Style bible"}]
    write_pages(sd, [{"slug": "index", "title": "Overview"}, {"slug": "render-check", "title": "Render"}] + extra)
    fails: list[str] = []
    for tag, w, h, mobile in VIEWPORTS:
        ctx = await browser.new_context(viewport={"width": w, "height": h}, is_mobile=mobile,
                                        has_touch=mobile, device_scale_factor=2 if mobile else 1)
        page = await ctx.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        await login(page, base)
        await page.goto(f"{base}/#page/render-check"); await page.reload(); await page.wait_for_selector("#pageBody h1", timeout=15000)
        await page.wait_for_timeout(800)
        r = await page.evaluate("""() => {
          const b = document.querySelector('#pageBody');
          const cells = [...b.querySelectorAll('td.swatch-cell')].map(td => getComputedStyle(td).color);
          const chips = [...b.querySelectorAll('.swatch')].map(s => getComputedStyle(s).backgroundColor);
          const wraps = [...b.querySelectorAll('.md-table-wrap')].map(w => ({sw: w.scrollWidth, cw: w.clientWidth, ox: getComputedStyle(w).overflowX}));
          const imgs = [...b.querySelectorAll('img')].map(i => ({src: i.getAttribute('src'), nw: i.naturalWidth, w: i.getBoundingClientRect().width, thumb: i.classList.contains('md-thumb')}));
          return {cells, chips, wraps, imgs, docW: document.documentElement.scrollWidth};
        }""")
        if r["chips"] != ["rgb(201, 163, 91)", "rgb(210, 85, 58)"]:
            fails.append(f"render/{tag}: hex chips {r['chips']}")
        if r["cells"] != ["rgb(201, 163, 91)", "rgb(210, 85, 58)"]:
            fails.append(f"render/{tag}: ▇ cells not coloured: {r['cells']}")
        if len(r["wraps"]) != 3 or any(x["ox"] != "auto" for x in r["wraps"]):
            fails.append(f"render/{tag}: tables not in scroll wrappers: {r['wraps']}")
        if mobile and not r["wraps"][1]["sw"] > r["wraps"][1]["cw"]:
            fails.append(f"render/{tag}: wide table doesn't scroll sideways on a phone: {r['wraps'][1]}")
        if r["docW"] > w + 1:
            fails.append(f"render/{tag}: page overflows horizontally ({r['docW']} > {w})")
        for im in r["imgs"]:
            if not im["src"].startswith("/api/nav/asset/") or not im["nw"] or not im["thumb"]:
                fails.append(f"render/{tag}: image not rendered as a proxied thumbnail: {im}")
            if im["w"] > min(512, w):
                fails.append(f"render/{tag}: image wider than its thumbnail cap: {im}")
        await page.screenshot(path=str(out / f"render-{tag}.png"), full_page=True)
        await page.click("#pageBody img.md-thumb >> nth=0")
        await page.wait_for_timeout(300)
        if not await page.locator("#imgLightbox").is_visible():
            fails.append(f"render/{tag}: tapping a thumbnail did not open it full size")
        await page.screenshot(path=str(out / f"render-{tag}-lightbox.png"))
        await page.click("#imgLightbox")
        if await page.locator("#imgLightbox").is_visible():
            fails.append(f"render/{tag}: lightbox did not close on tap")
        if extra:
            await page.goto(f"{base}/#page/style-bible"); await page.reload(); await page.wait_for_selector("#pageBody h1", timeout=15000)
            await page.wait_for_timeout(2500)
            sb = await page.evaluate("""async () => {
              const b = document.querySelector('#pageBody');
              const imgs = [...b.querySelectorAll('img')];
              for (const i of imgs) { i.loading = 'eager'; }
              await Promise.all(imgs.map(i => i.complete ? 0 : new Promise(r => { i.onload = i.onerror = r; })));
              return {chips: b.querySelectorAll('.swatch').length, cells: b.querySelectorAll('td.swatch-cell').length,
                      imgs: imgs.length, broken: imgs.filter(i => !i.naturalWidth).map(i => i.getAttribute('src')),
                      docW: document.documentElement.scrollWidth}; }""")
            print(f"style-bible/{tag}: {sb['chips']} chips, {sb['cells']} coloured cells, {sb['imgs']} images, {len(sb['broken'])} broken")
            if sb["chips"] < 10 or sb["cells"] < 10 or sb["broken"] or sb["docW"] > w + 1:
                fails.append(f"style-bible/{tag}: {sb}")
            # (a ~47k px full-page shot exceeds Chromium's texture limit and paints blank:
            #  take viewport shots at the palette and at the first catalog table instead)
            await page.locator("#pageBody td.swatch-cell").first.scroll_into_view_if_needed()
            await page.screenshot(path=str(out / f"style-bible-{tag}-palette.png"))
            await page.locator("#pageBody img.md-thumb").first.scroll_into_view_if_needed()
            await page.wait_for_timeout(500)
            await page.screenshot(path=str(out / f"style-bible-{tag}-catalog.png"))
            if "<br>" in await page.locator("#pageBody").inner_text():
                fails.append(f"style-bible/{tag}: literal <br> in the page")
        if errors:
            fails.append(f"render/{tag}: page errors {errors[:3]}")
        await ctx.close()
    return fails


async def check_status_site(browser, base: str, sd: Path, out: Path) -> list[str]:
    fails: list[str] = []
    for tag, w, h, mobile in VIEWPORTS:
        write_pages(sd, [{"slug": "index", "title": "Overview"}, {"slug": "engine", "title": "Engine"}])
        ctx = await browser.new_context(viewport={"width": w, "height": h}, is_mobile=mobile,
                                        has_touch=mobile, device_scale_factor=2 if mobile else 1)
        await esm_sh.serve(ctx)
        page = await ctx.new_page()
        await page.goto(f"{base}/?k={KEY}", wait_until="domcontentloaded")
        try:
            await page.wait_for_selector('.tabbar a[href="#engine"]', timeout=20000)
        except Exception as e:
            fails.append(f"status/{tag}: shell did not load: {e}")
            await ctx.close(); continue
        write_pages(sd, [{"slug": "index", "title": "Overview"}, {"slug": "engine", "title": "Engine"},
                         {"slug": "style-bible", "title": "Style bible"}])
        try:
            await page.wait_for_selector('.tabbar a[href="#style-bible"]', timeout=POLL_WAIT_MS)
        except Exception:
            fails.append(f"status/{tag}: new page tab did not appear without reload")
        await page.screenshot(path=str(out / f"status-{tag}-new-page.png"))
        write_pages(sd, [{"slug": "index", "title": "Overview"}, {"slug": "engine", "title": "Engine"},
                         {"slug": "style-bible", "title": "Style bible", "hidden": True}])
        try:
            await page.wait_for_selector('.tabbar a[href="#style-bible"]', state="detached", timeout=POLL_WAIT_MS)
        except Exception:
            fails.append(f"status/{tag}: hidden page tab still shown")
        await ctx.close()
    return fails


def check_status_assets(base: str, sd: Path) -> list[str]:
    """Real status site serves assets/… images, nothing else under assets/, no traversal."""
    import http.client
    from urllib.parse import urlsplit
    (sd / "assets/x.md").write_text("nope")
    u = urlsplit(base)
    fails = []
    for path, want in (("/assets/render/rooms/thumb_room.webp", 200), ("/assets/render/wide.webp", 200),
                       ("/assets/x.md", 404), ("/assets/../pages.json", 404), ("/assets/%2e%2e/pages.json", 404),
                       ("/assets/render/../render/wide.webp", 404)):
        c = http.client.HTTPConnection(u.hostname, u.port, timeout=10)
        c.request("GET", path)
        r = c.getresponse(); r.read(); c.close()
        if r.status != 403:
            fails.append(f"status assets: {path} without the key → {r.status} (want 403)")
        c.request("GET", path, headers={"X-Status-Key": KEY})  # raw path: no client-side dot-segment normalising
        r = c.getresponse(); r.read(); c.close()
        if r.status != want or (want == 200 and r.getheader("content-type") != "image/webp"):
            fails.append(f"status assets: {path} → {r.status} {r.getheader('content-type')} (want {want})")
    return fails


PARTS = ("console", "render", "status")


async def run(part: str, console_base: str, status_base: str, sd: Path, out: Path) -> list[str]:
    from playwright.async_api import async_playwright
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox"])
        try:
            fails: list[str] = []
            if part in ("", "console"):
                fails += await check_console(browser, console_base, sd, out)
            if part in ("", "render"):
                fails += await check_render(browser, console_base, sd, out)
                fails += check_status_assets(status_base, sd)     # the images it has made
            if part in ("", "status"):
                fails += await check_status_site(browser, status_base, sd, out)
            return fails
        finally:
            await browser.close()


def main() -> int:
    global VIEWPORTS
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/live-pages")
    ap.add_argument("--part", default="", choices=("", *PARTS), help="only this one, on --viewport")
    ap.add_argument("--viewport", default="", choices=("", *(v[0] for v in VIEWPORTS)))
    args = ap.parse_args()
    VIEWPORTS = tuple(v for v in VIEWPORTS if args.viewport in ("", v[0]))
    out = Path(args.out); out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        sd = root / "status"; sd.mkdir()
        (sd / "index.md").write_text("# Overview\n")
        write_pages(sd, [{"slug": "index", "title": "Overview"}])
        bindir = root / "bin"; bindir.mkdir()
        ports = {"status": free_port(), "llama": free_port()}
        assert serve(console_status_app(sd), ports["status"])
        assert serve(fake_llama(), ports["llama"])
        srv, status_base = start_real_status_site(sd, root)
        proc, console_base = start_console(root, "statussite", ports, bindir)
        try:
            fails = asyncio.run(run(args.part, console_base, status_base, sd, out))
        finally:
            proc.terminate(); srv.shutdown()
            log = (root / "console.log").read_text()
    for f in fails:
        print("FAIL", f)
    if fails:
        print(log[-2000:])
    print("OK" if not fails else f"{len(fails)} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
