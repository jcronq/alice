"""React for the status page, from here instead of from esm.sh, so that no browser test
needs the internet: ``serve(context or page)`` before the page is opened, awaited or not,
as the browser driver is.

``python tests/esm_sh.py`` fetches it anew after a change of the import map in
src/status_site/static/index.html. (React, ReactDOM and Scheduler: MIT, © Meta.)
"""

from __future__ import annotations

import json
import re
import urllib.parse
from pathlib import Path

PAGE = Path(__file__).resolve().parents[1] / "src/status_site/static/index.html"
KEPT = Path(__file__).resolve().parent / "fixtures/esm_sh.json"          # {address: JavaScript}


def imported() -> list[str]:
    """What the page itself asks for."""
    return re.findall(r'"(https://esm\.sh/[^"]+)"', PAGE.read_text())


def serve(target):
    kept = json.loads(KEPT.read_text())

    def answer(route):
        code = kept.get(urllib.parse.unquote(route.request.url))
        return route.fulfill(status=200 if code else 404, body=code or "not kept: python tests/esm_sh.py",
                             content_type="application/javascript", headers={"Access-Control-Allow-Origin": "*"})
    return target.route("https://esm.sh/**", answer)


def fetch() -> None:
    import urllib.request

    todo, kept = imported(), {}
    while todo:
        url = todo.pop()
        if url not in kept:
            # What is sent depends on the browser.
            ask = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 Chrome/140.0.0.0 Safari/537.36"})
            kept[url] = urllib.request.urlopen(ask, timeout=30).read().decode()
            todo += [urllib.parse.urljoin(url, m) for m in re.findall(r"""(?:from|import)\s*["']([^"']+)["']""", kept[url])]
    KEPT.write_text(json.dumps(kept, indent=0, sort_keys=True) + "\n")


if __name__ == "__main__":
    fetch()
