"""Things the owner is asked to look at, listen to or play, each on its own page.

An item gets on his review list only through :func:`save` (the ``status-review``
command). Nothing is listed automatically: an open pull request is not work for
him.

One item is one directory in the status data, never in the repo::

    STATUS_DIR/review-items/<slug>/item.json
    STATUS_DIR/review-items/<slug>/files/<revision>-<nn>-<name>

``item.json``: ``slug, title, summary, ask, approve_does, changes_does, link,
technical, files, status, rev, news, urgent, created, asked_at, answer, history``.
``status`` is ``open`` (on his list), ``approved``, ``changes`` (he asked for
changes; an update puts it back on the list) or ``closed`` (withdrawn). ``news``
goes up only when there is something new for him to look at (see :func:`save`):
the console notifies him again by it. ``urgent``: at night too.

The command and the site write from different containers, so every change holds
an ``flock`` on ``review-items/.lock`` and replaces ``item.json`` in one step.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterator, Sequence

from status_site import gh_links

DIR = "review-items"
MAX_FILES = 80
SUMMARY_MIN = 40

SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,59}")
# Slugs whose page is made from something else (see server.read_review and the
# WaitingItemPage in static/index.html).
RESERVED_RE = re.compile(r"(?:bug-\d+|(?:todo|ghi|task|ask)-.*)")
_PLAIN_BAD = (
    (re.compile(r"https?://|\bwww\.", re.I), "a web address (use --link)"),
    (re.compile(r"(?<![\w&])#\d{2,}\b"), "a #number"),
    (re.compile(r"\b(?:PRs?|pull requests?)\b", re.I), "a pull request"),
)


class ItemError(ValueError):
    """The item can't be shown to him as it is; the message says why."""


def root(status_dir: Path) -> Path:
    return Path(status_dir) / DIR


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


@contextlib.contextmanager
def _locked(status_dir: Path) -> Iterator[None]:
    d = root(status_dir)
    d.mkdir(parents=True, exist_ok=True)
    with open(d / ".lock", "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


def _write(status_dir: Path, item: dict) -> None:
    path = root(status_dir) / item["slug"] / "item.json"
    tmp = path.with_name(f".item.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(item, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o644)
    tmp.replace(path)


def load(status_dir: Path, slug: str) -> dict | None:
    if not SLUG_RE.fullmatch(str(slug or "")):
        return None
    try:
        item = json.loads((root(status_dir) / slug / "item.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return item if isinstance(item, dict) and item.get("slug") == slug else None


def all_items(status_dir: Path) -> list[dict]:
    """Every item, oldest request first."""
    d = root(status_dir)
    items = [load(status_dir, p.parent.name) for p in d.glob("*/item.json")] if d.is_dir() else []
    return sorted((i for i in items if i), key=lambda i: (str(i.get("asked_at") or ""), i["slug"]))


def open_items(status_dir: Path) -> list[dict]:
    return [i for i in all_items(status_dir) if i.get("status") == "open"]


# ---- checks -----------------------------------------------------------------


def _plain(name: str, value: object, *, least: int = 1) -> str:
    text = str(value or "").strip()
    if len(text) < least:
        raise ItemError(
            f"{name} is missing" if not text
            else f"{name} is too short: say in a sentence or two what this is"
        )
    if gh_links.split(text)[1]:
        raise ItemError(f"{name} has a GitHub address in it: say it in plain words (--technical takes the link)")
    for rx, what in _PLAIN_BAD:
        if rx.search(text):
            raise ItemError(f"{name} mentions {what}: say what it is in plain words")
    return text


def parse_link(raw: object, *, default: str, main: bool) -> dict:
    """``LABEL=ADDRESS``, ``ADDRESS`` or ``{label, url}`` → ``{label, url}``."""
    if isinstance(raw, dict):
        label, url = str(raw.get("label") or "").strip(), str(raw.get("url") or "").strip()
    else:
        s = str(raw or "").strip()
        label, url = "", s
        if not re.match(r"(?:https?://|/|#)", s, re.I) and "=" in s:
            label, url = (p.strip() for p in s.split("=", 1))
    here = main and re.fullmatch(r"(?:#|/(?![/\\]))[^\s\\]*", url)
    if not here and not re.fullmatch(r"https?://[^\s\\]+", url, re.I):
        raise ItemError(f"not a web address: {url or '(empty)'}")
    if main and gh_links.is_github(url):
        raise ItemError(
            "the main link can't be GitHub: link the live page or the game, or attach "
            "something to look at (--technical takes a GitHub link)"
        )
    if not label:
        label = gh_links.label_for(url) if gh_links.is_github(url) else default
    return {"label": label[:80], "url": url}


def kind_of(ctype: str) -> str:
    """How the page shows a file; ``""`` when it can't."""
    from status_site.server import inline_safe

    ctype = (ctype or "").split(";")[0].lower()
    if not inline_safe(ctype):
        return ""
    top = ctype.split("/")[0]
    return top if top in ("audio", "image", "video") else "document"


def _check_files(files: Sequence[dict]) -> list[dict]:
    from status_site.server import MAX_PER_FILE, guess_mime, safe_filename

    if len(files) > MAX_FILES:
        raise ItemError(f"at most {MAX_FILES} files")
    out = []
    for f in files:
        if not isinstance(f, dict) or not f.get("path"):
            raise ItemError("every file needs a path")
        src = Path(str(f["path"])).expanduser()
        if not src.is_file():
            raise ItemError(f"not a file: {f['path']}")
        size = src.stat().st_size
        if not size:
            raise ItemError(f"empty file: {f['path']}")
        if size > MAX_PER_FILE:
            raise ItemError(f"{f['path']}: over {MAX_PER_FILE // (1024 * 1024)} MB")
        name = safe_filename(src.name)
        ctype = guess_mime(name) or ""
        kind = kind_of(ctype)
        if not kind:
            raise ItemError(f"{src.name}: the page can't show this kind of file (use audio, pictures, video, PDF or text)")
        meta = {}
        for k in ("group", "caption", "text"):
            v = str(f.get(k) or "").strip()
            if gh_links.split(v)[1]:
                raise ItemError(f"{src.name}: a GitHub address in its {k}")
            if v:
                meta[k] = v
        out.append({"src": src, "name": name, "kind": kind, "content_type": ctype, "bytes": size, **meta})
    return out


# ---- changes ------------------------------------------------------------------


def _shown(f: dict, path: Path) -> tuple:
    """What he sees of a file: its words and its content, not where it is kept."""
    return (f["name"], *(f.get(k) or "" for k in ("group", "caption", "text")), hashlib.sha256(path.read_bytes()).digest())


def _same_files(old: list[dict], folder: Path, fresh: list[dict]) -> bool:
    try:
        return [_shown(f, folder / str(f["id"])) for f in old] == [_shown(f, f["src"]) for f in fresh]
    except (OSError, KeyError):
        return False


def save(status_dir: Path, slug: str, spec: dict, *, new: bool) -> dict:
    """Add an item, or update one and put it back on his list.

    ``spec`` keys: ``title, summary, ask, approve_does, changes_does, link,
    technical, files, urgent``. An update changes only the keys it has; ``files``
    replaces the whole set; ``urgent`` counts for this time only. ``news`` goes up
    when the item is new, was settled, or has other files, another link or another
    question than before; not for a corrected title or summary. Raises
    :class:`ItemError` and changes nothing when the result would not be fit to
    show him.
    """
    slug = str(slug or "")
    if not SLUG_RE.fullmatch(slug) or RESERVED_RE.fullmatch(slug):
        raise ItemError(f"bad name {slug!r}: a-z, 0-9 and dashes, 60 at most, not starting with bug-, todo-, ghi-, task- or ask-")
    unknown = set(spec) - {"title", "summary", "ask", "approve_does", "changes_does", "link", "technical", "files", "urgent"}
    if unknown:
        raise ItemError(f"unknown: {', '.join(sorted(unknown))}")
    with _locked(status_dir):
        old = load(status_dir, slug)
        if new and old is not None:
            raise ItemError(f"{slug} is there already: use update")
        if not new and old is None:
            raise ItemError(f"no review item called {slug}")
        item = dict(old or {"slug": slug, "created": _now(), "rev": 0, "files": [], "history": []})
        get = lambda k: spec[k] if k in spec else item.get(k)  # noqa: E731
        item["title"] = _plain("the title", get("title"))[:200]
        item["summary"] = _plain("the plain summary", get("summary"), least=SUMMARY_MIN)
        item["ask"] = _plain("what he is asked to decide (ask)", get("ask"))
        item["approve_does"] = _plain("what approving does (approve_does)", get("approve_does"))
        changes = str(get("changes_does") or "").strip()
        item["changes_does"] = _plain("what asking for changes does", changes) if changes else ""
        link = get("link")
        item["link"] = parse_link(link, default="Open it", main=True) if link else None
        tech = get("technical") or []
        if not isinstance(tech, list):
            raise ItemError("technical is a list of links")
        item["technical"] = [parse_link(t, default="Technical details", main=False) for t in tech]
        if not isinstance(get("files") or [], list):
            raise ItemError("files is a list")
        fresh = _check_files(spec["files"] or []) if "files" in spec else None
        if not (fresh if fresh is not None else item["files"]) and not item["link"]:
            raise ItemError("nothing to look at: attach a file or give a link to the live page or game")

        item["rev"] = int(item.get("rev") or 0) + 1
        folder = root(status_dir) / slug / "files"
        if (old is None or old.get("status") != "open" or any(item[k] != old.get(k) for k in ("ask", "link"))
                or (fresh is not None and not _same_files(old["files"], folder, fresh))):
            item["news"] = int(item.get("news") or (0 if old is None else 1)) + 1
        item["urgent"] = spec.get("urgent") is True
        folder.mkdir(parents=True, exist_ok=True)
        for d in (folder.parent, folder):
            os.chmod(d, 0o755)
        if fresh is not None:
            stored = []
            for i, f in enumerate(fresh, 1):
                f = dict(f)
                src = f.pop("src")
                f["id"] = f"{item['rev']}-{i:02d}-{f['name']}"
                shutil.copyfile(src, folder / f["id"])
                os.chmod(folder / f["id"], 0o644)
                stored.append(f)
            item["files"] = stored
        now = _now()
        item["history"] = [*(item.get("history") or []), {"at": now, "what": "added" if new else "updated"}]
        item.update(status="open", asked_at=now, answer=None)
        _write(status_dir, item)
        keep = {f["id"] for f in item["files"]}
        for p in folder.iterdir():
            if p.name not in keep:
                p.unlink(missing_ok=True)
        return item


def close(status_dir: Path, slug: str, note: str = "") -> dict:
    """Take an item off his list without an answer."""
    with _locked(status_dir):
        item = load(status_dir, slug)
        if item is None:
            raise ItemError(f"no review item called {slug}")
        if item.get("status") != "closed":
            item["status"] = "closed"
            item["history"] = [*(item.get("history") or []), {"at": _now(), "what": "closed", **({"note": note} if note else {})}]
            _write(status_dir, item)
        return item


def answer(status_dir: Path, slug: str, action: str, notes: str, rev: object, deliver) -> dict:
    """Record his answer. ``deliver(item)`` hands it to the agent first, so an
    answer is never marked as given without having been sent. Raises
    :class:`ItemError` when the item was already settled or is no longer the
    version he was looking at."""
    with _locked(status_dir):
        item = load(status_dir, slug)
        if item is None:
            raise ItemError("no such review")
        if item.get("status") != "open":
            raise ItemError("this one is already settled")
        if rev is not None and str(rev) != str(item.get("rev")):
            raise ItemError("this changed while you were looking at it: have another look first")
        deliver(item)
        now = _now()
        item["status"] = "approved" if action == "approve" else "changes"
        item["answer"] = {"action": action, "notes": notes, "at": now}
        item["history"] = [*(item.get("history") or []), {"at": now, "what": item["status"], **({"note": notes} if notes else {})}]
        _write(status_dir, item)
        return item


# ---- what the site shows --------------------------------------------------------


def file_path(status_dir: Path, slug: str, file_id: str) -> tuple[Path, dict] | None:
    """The stored file behind an id, only if ``item.json`` lists it."""
    item = load(status_dir, slug)
    meta = next((f for f in (item or {}).get("files") or [] if f.get("id") == file_id), None)
    if meta is None:
        return None
    folder = (root(status_dir) / slug / "files").resolve()
    path = (folder / str(meta["id"])).resolve()
    return (path, meta) if path.parent == folder and path.is_file() else None


def row(item: dict, page_url: Callable[[str], str]) -> dict:
    """One line of his review list. No age in seconds: it would change the
    payload on every tick."""
    return {
        "slug": item["slug"],
        "title": item.get("title") or item["slug"],
        "summary": item.get("summary") or "",
        "asked_at": item.get("asked_at") or "",
        "news": int(item.get("news") or 0),
        "urgent": item.get("urgent") is True,
        "link": page_url(f"review-{item['slug']}"),
    }


def _epoch(at: object) -> int:
    try:
        return int(datetime.strptime(str(at), "%Y-%m-%dT%H:%M:%S%z").timestamp())
    except ValueError:
        return 0


def listing(status_dir: Path) -> list[dict]:
    """Every item in one line, settled ones too, newest first: ``slug, title,
    state, at``. ``state`` is ``waiting`` or how it ended (an answer counts even
    if the item was closed later); ``at`` (epoch seconds) is when he was asked,
    or when it was settled."""
    out = []
    for i in all_items(status_dir):
        given = i.get("answer") or {}
        if i.get("status") == "open":
            state, at = "waiting", i.get("asked_at")
        elif given:
            state, at = "approved" if given.get("action") == "approve" else "changes", given.get("at")
        else:
            last = (i.get("history") or [{}])[-1]
            state, at = str(i.get("status") or "closed"), last.get("at")
        out.append({"slug": i["slug"], "title": i.get("title") or i["slug"], "state": state, "at": _epoch(at)})
    return sorted(out, key=lambda r: (r["at"], r["slug"]), reverse=True)


def page(item: dict) -> dict:
    """The item as ``GET /api/review`` returns it."""
    keys = ("slug", "title", "summary", "ask", "approve_does", "changes_does", "link", "technical", "status", "rev", "news", "asked_at", "answer")
    return {
        "kind": "item",
        **{k: item.get(k) for k in keys},
        "files": [{k: f[k] for k in ("id", "name", "kind", "group", "caption", "text") if k in f} for f in item.get("files") or []],
        "markdown": "",
    }


def render_markdown(items: Sequence[dict]) -> str:
    """The *Ready for Review* part of ``/index.md``."""
    if not items:
        return "*(nothing to review)*"
    esc = lambda s: re.sub(r"([\\\[\]*_`<>])", r"\\\1", " ".join(str(s).split()))  # noqa: E731
    return "\n".join(f"- [ ] **[{esc(i['title'])}](?p=review-{i['slug']})**: {esc(i['summary'])}" for i in items)
