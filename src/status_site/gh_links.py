"""Keep GitHub out of the things addressed to the owner.

Whatever waits on him opens a page on this site. A GitHub address found in
such an item is taken out of its text and handed back separately, so the page
can show it as a small "technical details" link at the bottom.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

_GH_HOST = r"(?:[\w-]+\.)*(?:github\.com|githubusercontent\.com)"
_GH_URL = rf"(?:https?://)?(?<![\w.-]){_GH_HOST}(?::\d+)?(?:/[^\s<>()\[\]\"'`]*)?"
_MD_LINK_RE = re.compile(rf"\[([^\]\n]*)\]\(\s*<?({_GH_URL})>?(?:\s+\"[^\"\n]*\")?\s*\)", re.I)
_BARE_RE = re.compile(rf"<?({_GH_URL})>?", re.I)
_REF_RE = re.compile(r"/([^/]+)/(pull|issues)/(\d+)")


def is_github(url: str) -> bool:
    """True for any address on GitHub, however it is written."""
    raw = str(url or "").strip()
    if "://" not in raw:
        raw = "https://" + raw.lstrip("/")
    try:
        host = (urlsplit(raw).hostname or "").rstrip(".").lower()
    except ValueError:
        return False
    return any(
        host == d or host.endswith("." + d) for d in ("github.com", "githubusercontent.com")
    )


def label_for(url: str) -> str:
    """``alice pull request 12`` / ``alice issue 12`` / ``GitHub``."""
    m = _REF_RE.search(url)
    if not m:
        return "GitHub"
    return f"{m[1]} {'pull request' if m[2] == 'pull' else 'issue'} {m[3]}"


def _entry(url: str) -> dict:
    url = url.rstrip(".,;:!?*_")
    if "://" not in url:
        url = "https://" + url
    return {"label": label_for(url), "url": url}


def split(text: str) -> tuple[str, list[dict]]:
    """``text`` without GitHub links, and the links as ``[{label, url}]``.

    ``[words](github…)`` keeps its words; a bare address becomes the plain
    name of what it points at, so the sentence around it still reads.
    """
    found: list[dict] = []

    def add(url: str) -> dict:
        e = _entry(url)
        if all(e["url"] != f["url"] for f in found):
            found.append(e)
        return e

    def linked(m: re.Match) -> str:
        e = add(m[2])
        words = m[1].strip()
        return e["label"] if not words or is_github(words) else words

    def bare(m: re.Match) -> str:
        e = add(m[1])
        tail = m[1][len(m[1].rstrip(".,;:!?*_")):]
        return e["label"] + tail

    out = _MD_LINK_RE.sub(linked, str(text or ""))
    return _BARE_RE.sub(bare, out), found


def demote_lines(md: str) -> str:
    """Hand-written list markdown: move each line's GitHub links to a small
    link at its end. Bold titles are left alone, because their text is the
    item's id and a click on one opens the item here, never the address."""
    out = []
    for line in str(md or "").splitlines():
        found: list[dict] = []
        parts = re.split(r"(\*\*.+?\*\*)", line)
        for i in range(0, len(parts), 2):
            parts[i], links = split(parts[i])
            found += [ln for ln in links if ln not in found]
        line = "".join(parts)
        for ln in found:
            line += f' ([technical details]({ln["url"]}))'
        out.append(line)
    return "\n".join(out)
