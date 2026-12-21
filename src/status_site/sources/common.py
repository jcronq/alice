"""Helpers shared by section renderers.

Keep the surface small: just the staleness-footer builder and the
``asks.jsonl`` reader. Each renderer module composes its own output
from these primitives + section-specific data.
"""

from __future__ import annotations

import json
import os
import re
import textwrap
import uuid
from datetime import datetime
from pathlib import Path


def staleness_footer(source: str, *, now: datetime | None = None) -> str:
    """Return the trailing italic line every polled renderer appends.

    Format matches the frontend parser in ``static/index.html``::

        *last_rendered: <iso-local> · source: <source>*

    ``now`` is injectable so tests can pin a deterministic timestamp.
    Default is ``datetime.now().astimezone()`` so the offset reflects
    the container's local TZ.
    """
    ts = (now or datetime.now().astimezone()).isoformat(timespec="seconds")
    return f"*last_rendered: {ts} · source: {source}*"


def asks_path(status_dir: Path) -> Path:
    """``$STATUS_DIR/asks.jsonl`` — where ``waiting-ask`` writes."""
    return Path(status_dir) / "asks.jsonl"


def read_asks(path: Path) -> list[dict]:
    """Read ``asks.jsonl`` best-effort — one JSON object per line.

    Missing file returns ``[]``. Malformed lines are skipped (same
    forgiveness the threads reader uses). Each record is expected to
    carry at least ``id``, ``text``, ``created``, ``resolved``; the
    ``resolved_at`` field appears on resolved records only.
    """
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return []
    out: list[dict] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def new_ask_id() -> str:
    """Short uuid4 prefix — eight hex chars, enough to disambiguate
    the handful of in-flight asks Jason ever has open at once."""
    return uuid.uuid4().hex[:8]


def status_dir_from_env(env: dict[str, str] | None = None) -> Path:
    """Resolve ``$STATUS_DIR`` — same default as ``cli.status_dir``.

    Lets CLIs share the path convention with the server without
    importing the server module (which pulls in HTTP machinery).
    """
    e = dict(os.environ if env is None else env)
    override = e.get("STATUS_DIR")
    if override:
        return Path(override)
    mind = e.get("ALICE_MIND") or os.path.expanduser("~/alice-mind")
    return Path(mind) / "inner" / "status"


# ─── Ask text → markdown ────────────────────────────────────────────
#
# An ask's ``text`` is markdown. Line 1 is the headline bullet
# (``**Verb object**: short context``); any further lines are body that
# renders *nested* under that bullet: ``1. step`` lines become a numbered
# sub-list, ``- detail`` lines sub-bullets, plain lines an indented
# paragraph. A single-line ask renders exactly as it always has
# (``- [ ] <text>``).
#
# The nested body is emitted without blank lines where possible: a blank
# line inside one list item makes marked render the WHOLE list "loose"
# (every sibling ask wrapped in <p>), so consecutive prose lines are
# joined with a markdown hard break (trailing ``\``) instead. The only
# blank line we emit is the unavoidable one between a sub-list and prose
# that follows it.

_LIST_LINE_RE = re.compile(r"^(?:\d{1,3}[.)]|[-*+])\s+")
_MD_LINK_RE = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)")
_BOLD_MARK_RE = re.compile(r"\*\*(.+?)\*\*|__(.+?)__")
DEFAULT_LINK_LABEL = "Open →"


def ask_link(record: dict) -> dict | None:
    """The record's ``link`` field (set by ``waiting-ask --link``) as
    ``{"label", "url"}``, or ``None``. Only http(s) URLs are honoured so
    a malformed record can't inject a ``javascript:`` href."""
    raw = record.get("link") if isinstance(record, dict) else None
    if isinstance(raw, str):
        raw = {"url": raw}
    if not isinstance(raw, dict):
        return None
    url = str(raw.get("url") or "").strip()
    if not re.match(r"^https?://\S+$", url):
        return None
    label = str(raw.get("label") or "").strip() or DEFAULT_LINK_LABEL
    return {"label": label, "url": url}


def _md_link(link: dict) -> str:
    label = link["label"].replace("[", "(").replace("]", ")")
    url = link["url"].replace("(", "%28").replace(")", "%29")
    return f"[{label}]({url})"


def split_ask_text(text: str) -> tuple[str, list[str]]:
    """``(headline, body_lines)``. Headline = first non-empty line,
    stripped. Body = the remaining lines, right-stripped and dedented
    by their common indent (leading/trailing blank lines dropped)."""
    lines = (text or "").strip().splitlines()
    if not lines:
        return "", []
    head = lines[0].strip()
    rest = [ln.rstrip() for ln in lines[1:]]
    while rest and not rest[0].strip():
        rest.pop(0)
    while rest and not rest[-1].strip():
        rest.pop()
    rest = textwrap.dedent("\n".join(rest)).splitlines() if rest else []
    return head, rest


def ask_body_markdown(body: list[str], indent: str = "") -> list[str]:
    """Body lines shaped so markdown nests them (see module note).

    ``indent`` is prefixed to every emitted line: ``"  "`` nests the
    body under a ``- [ ]`` bullet; ``""`` renders it standalone (the
    expanded card's details pane)."""
    out: list[str] = []
    prev = ""  # "", "text" or "list"
    for ln in body:
        if not ln.strip():
            continue  # blank lines would make the parent list loose
        if _LIST_LINE_RE.match(ln):
            kind = "list"
        elif ln[:1].isspace() and prev == "list":
            kind = "list"  # indented continuation of a sub-list item
        else:
            kind = "text"
        if kind == "text" and prev == "text":
            out[-1] += "\\"  # hard break: new line, same paragraph
        elif kind == "text" and prev == "list":
            out.append("")  # only way to leave a list in markdown
        out.append(indent + ln)
        prev = kind
    return out


def render_ask_item(text: str, mark: str = " ", link: dict | None = None) -> str:
    """One ask as a markdown task-list item, body nested beneath it.

    ``mark`` is the checkbox state (``" "`` / ``"x"``). ``link`` (from
    :func:`ask_link`) is appended to the headline as ``[label](url)``.
    A single-line ask without a link returns ``- [mark] <text>`` —
    byte-identical to the pre-multi-line renderer."""
    head, body = split_ask_text(text)
    if link:
        head = f"{head} {_md_link(link)}" if head else _md_link(link)
    lines = [f"- [{mark}] {head}"]
    nested = ask_body_markdown(body, indent="  ")
    if nested and nested[0].strip() and not _LIST_LINE_RE.match(body[0]):
        lines[0] += "\\"  # prose right under the headline: hard break
    return "\n".join(lines + nested)


def ask_details_markdown(text: str) -> str:
    """The body (everything after the headline) as standalone markdown,
    for the expanded todo card's details pane. ``""`` for single-line."""
    _, body = split_ask_text(text)
    return "\n".join(ask_body_markdown(body)).strip("\n")


def ask_title_display(head: str) -> tuple[str, list[dict]]:
    """Headline → ``(plain_title, links)`` for the todo-card header.

    The card header is a ``<button>`` (tap = expand), so it can't hold
    anchors: ``[label](url)`` collapses to ``label`` in the title and
    the link is returned separately for the card to render as a
    tappable pill beside it. ``**bold**`` markers are dropped (the whole
    title is already bold)."""
    links = [{"label": m.group(1).strip(), "url": m.group(2)} for m in _MD_LINK_RE.finditer(head)]
    title = _MD_LINK_RE.sub(lambda m: m.group(1), head)
    title = _BOLD_MARK_RE.sub(lambda m: m.group(1) or m.group(2), title)
    return title.strip(), links


def ask_markdown_block(text: str, link: dict | None = None) -> str:
    """The ask as standalone markdown (no ``- [ ]`` marker): headline
    (+ trailing link) then its nested body. For renderers that already
    sit inside an ``<li>`` / table cell (SSE ``rows[].md``)."""
    head, body = split_ask_text(text)
    if link:
        head = f"{head} {_md_link(link)}" if head else _md_link(link)
    rest = ask_body_markdown(body)
    if rest and not _LIST_LINE_RE.match(body[0]):
        head += "\\"
    return "\n".join([head] + rest)
