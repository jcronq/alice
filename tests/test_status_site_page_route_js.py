"""Regression: published markdown page tabs must render their page.

Since the #651 A2UI pivot, ``parseHash`` in ``static/index.html`` sent
every hash it didn't whitelist (``#style-bible``, ``#maps``, WoY detail
pages, …) to the Overview board, so clicking a page tab changed the URL
but never fetched ``<slug>.md``. These tests run the shipped
``parseHash`` under node and check the App wires the ``page`` route to
the markdown renderer, matching ``test_status_site_tablist_js.py``.
"""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from status_site.server import CONTENT_NAME_RE, STATIC_DIR

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

HTML = (STATIC_DIR / "index.html").read_text()

HASHES = [
    "", "#", "#overview", "#index", "#chat", "#bugs", "#resources", "#todos",
    "#review-foo", "#maps", "#style-bible", "#Wave_A2", "#msg-123",
    "#../etc", "#a b", "#.hidden", "#" + "x" * 81,
]


def _extract_parse_hash(html: str) -> str:
    start = html.index("function parseHash(")
    end = html.index("function useHashRoute(", start)
    return html[start:end]


@pytest.fixture(scope="module")
def routes(tmp_path_factory):
    src = _extract_parse_hash(HTML)
    script = tmp_path_factory.mktemp("node") / "route.mjs"
    script.write_text(
        # Stand-in for the chat-ux.js import: only ``#msg-`` is a message hash.
        "const parseMessageHash = h => /^#?msg-/.test(h || '');\n"
        + src
        + "\nconst out = {};\n"
        + f"for (const h of {json.dumps(HASHES)}) out[h] = parseHash(h);\n"
        + "console.log(JSON.stringify(out));\n"
    )
    proc = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_page_slugs_route_to_page(routes):
    for h in ("#maps", "#style-bible", "#Wave_A2"):
        assert routes[h] == {"route": "page", "slug": h[1:]}, h


def test_known_routes_unchanged(routes):
    for h in ("", "#", "#overview", "#index"):
        assert routes[h]["route"] == "overview", h
    assert routes["#chat"]["route"] == "chat"
    assert routes["#msg-123"]["route"] == "chat"
    assert routes["#bugs"]["route"] == "bugs"
    assert routes["#resources"]["route"] == "resources"
    assert routes["#todos"]["route"] == "todos"
    assert routes["#review-foo"] == {"route": "review", "slug": "foo"}


def test_unsafe_hashes_fall_back_to_overview(routes):
    for h in ("#../etc", "#a b", "#.hidden", "#" + "x" * 81):
        assert routes[h]["route"] == "overview", h


def test_page_slugs_are_servable_names(routes):
    """Every slug parseHash calls a page must pass the server's
    CONTENT_NAME_RE as ``<slug>.md`` — otherwise the fetch 404s."""
    for h, r in routes.items():
        if r["route"] == "page":
            assert CONTENT_NAME_RE.fullmatch(r["slug"] + ".md"), h


def test_app_mounts_markdown_page_for_page_route():
    assert 'route === "page"' in HTML
    assert "h(MarkdownPage," in HTML
    assert 'fetch(encodeURIComponent(slug) + ".md"' in HTML
