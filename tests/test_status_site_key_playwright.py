"""The status site in a browser: with the link Alice sends everything is there, pictures in a page
too; without the key it says what to do. Made-up pages on a site of our own."""
from __future__ import annotations

import base64
import threading

import pytest

sync_api = pytest.importorskip("playwright.sync_api")

from status_site import server  # noqa: E402
from tests import esm_sh  # noqa: E402

KEY = "made-up-key+/&="
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
PAGE = """# The shed

The walrus sleeps here.

![one](assets/shed/one.png) ![two](/two.png?v=3) <img alt="three" src="assets/shed/one.png">

[the plan](plan.md#top) and [elsewhere](https://example.com/a.png) and [so](//example.com/b.png) and [full list](/api/surfaces)
"""


@pytest.fixture
def base(tmp_path, monkeypatch):
    monkeypatch.setenv("ALICE_MIND", str(tmp_path / "mind"))
    status = tmp_path / "status"
    (status / "assets/shed").mkdir(parents=True)
    (status / "assets/shed/one.png").write_bytes(PNG)
    (status / "two.png").write_bytes(PNG)
    (status / "shed.md").write_text(PAGE)
    (status / "plan.md").write_text("x")
    (status / "index.md").write_text("# Overview\n")
    (status / "pages.json").write_text('[{"slug": "index", "title": "Overview"}, {"slug": "shed", "title": "The shed"}]')
    srv = server.make_server(server.Config(status_dir=status, surface_dir=tmp_path / "s", upload_dir=tmp_path / "u",
                                           key=KEY, port=0, host="127.0.0.1"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def page():
    with sync_api.sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(viewport={"width": 390, "height": 844})
        esm_sh.serve(pg)
        yield pg
        b.close()


def test_with_the_link_alice_sends(base, page):
    from urllib.parse import quote

    refused = []
    page.on("response", lambda r: refused.append(r.url) if r.status == 403 else None)
    page.goto(f"{base}/?k={quote(KEY, safe='')}#shed")
    page.get_by_text("The walrus sleeps here.").wait_for()
    page.get_by_role("tab", name="The shed").wait_for()
    page.wait_for_function("[...document.querySelectorAll('.md-page img')].filter(i => i.complete && i.naturalWidth === 1).length === 3")
    links = page.eval_on_selector_all(".md-page a", "as => as.map(a => a.getAttribute('href'))")
    q = quote(KEY, safe="")
    assert links == [f"plan.md?k={q}#top", "https://example.com/a.png", "//example.com/b.png", f"/api/surfaces?k={q}"]
    assert KEY not in page.url and q not in page.url and refused == []


def test_without_the_key(base, page):
    page.goto(f"{base}/#shed")
    page.get_by_text("This browser doesn't have the key").first.wait_for()
    assert "walrus" not in page.content()
