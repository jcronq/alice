"""Links in chat bubbles: every link opens in a new tab (the console runs in
a wrapper where long-press is taken), bare scheme-less addresses autolink as
https, and raw HTML still renders as text."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from . import fake_backend

SRC = Path(__file__).resolve().parent.parent / "src"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_bare_url_links():
    cases = {
        "see console.cloud.google.com/apis/credentials.": ["https://console.cloud.google.com/apis/credentials"],
        "(docs.anthropic.com)": ["https://docs.anthropic.com"],
        "go to github.com/jcronq/alice/pull/1032, ok": ["https://github.com/jcronq/alice/pull/1032"],
        "mail me at a@b.com": [],
        "run file.py and README.md": [],
        "e.g. this": [],
        "ip 10.20.30.177:8095": [],
        "https://x.com/a stays marked's": [],
    }
    script = (f"import * as ux from {json.dumps((SRC / 'chat-helpers.js').as_uri())};\n"
              f"const cases = {json.dumps(list(cases))};\n"
              "console.log(JSON.stringify(cases.map(t => ux.bareUrlLinks(t).map(l => l.href))));")
    r = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True,
                       timeout=30, check=True)
    assert dict(zip(cases, json.loads(r.stdout))) == cases


def test_rendered_links_open_in_new_tab_and_html_stays_text():
    sync_api = pytest.importorskip("playwright.sync_api")
    app = fake_backend.make_app(Path(tempfile.mkdtemp()), seed=6)
    url, stop = fake_backend.serve(app)
    try:
        with sync_api.sync_playwright() as p:
            try:
                b = p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
            except Exception as e:  # pragma: no cover
                pytest.skip(f"chromium unavailable: {e}")
            pg = b.new_page()
            pg.goto(f"{url}/")
            pg.wait_for_function("() => document.querySelector('#ac')?._log")
            pg.wait_for_function("() => document.querySelector('#ac')._marked", timeout=10000)
            got = pg.evaluate("""() => {
              const ac = document.querySelector('#ac');
              ac._renderRow({from: 'alice', at: new Date().toISOString(), id: 'links-1', kind: 'status',
                text: 'Open [the docs](https://docs.example.com/a) or console.cloud.google.com/apis/credentials, '
                    + 'also https://example.org/x and <b>bold?</b> `code.example.com`'});
              const el = [...ac.shadowRoot.querySelectorAll('.chat-bubble.alice')].find(e => e._row && e._row.id === 'links-1');
              const body = el.querySelector('.body');
              return {links: [...body.querySelectorAll('a')].map(a => [a.getAttribute('href'), a.target, a.rel]),
                      bold: !!body.querySelector('b'), text: body.textContent};
            }""")
            b.close()
    finally:
        stop()
    hrefs = [h for h, _, _ in got["links"]]
    assert "https://docs.example.com/a" in hrefs
    assert "https://console.cloud.google.com/apis/credentials" in hrefs
    assert "https://example.org/x" in hrefs
    assert not any("code.example.com" in h for h in hrefs)        # code spans aren't linkified
    assert all(t == "_blank" and r == "noopener noreferrer" for _, t, r in got["links"]), got["links"]
    assert not got["bold"] and "<b>bold?</b>" in got["text"]      # raw HTML still escaped
