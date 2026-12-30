"""The pages that can be read out, and their text. A page is named ``<kind>`` or ``<kind>/<id>``:

``page/<slug>`` a published page, ``review/<slug>`` a review page, ``file/<slug>/<file>`` a document
of a review page, ``about`` what Alice knows about you, ``models`` the notes on AI models.

Each text comes from the same route the page itself gets it from, asked for the same session.
So who may not open a page gets nothing here either.
"""
from __future__ import annotations

import asyncio
import re
import shutil
import tempfile
from dataclasses import dataclass
from typing import Any, Awaitable, Callable
from urllib.parse import quote

import httpx
from fastapi import HTTPException

from ..review import FILE_ID_RE

OWN_DATA = ("talks.txt", "each.txt")      # a review page's own data, no text
DOCUMENTS = (".pdf", ".txt", ".md")
MOST_BYTES = 30 * 1024 * 1024
MOST_REVIEWS = 24                         # so many are looked into for their documents
ABOUT, MODELS = "What Alice knows about you", "Model notes"


@dataclass(frozen=True)
class Page:
    title: str
    text: str = ""                        # Markdown
    sound: str = ""                       # made by hand: this one is played


def models_text(d: dict[str, Any]) -> str:
    """What the page shows without opening anything: our picks, and what else there is."""
    out = ["# Model notes", "## Which one for which job"]
    for p in d["picks"]:
        out.append(f"### {d['titles'][p['job']]}")
        out.append(f"{p['pick']['name'] if p['pick'] else 'No pick yet'}. {p['reason']}")
        if p["runner_up"]:
            out.append(f"Runner-up: {p['runner_up']['name']}. {p['runner_up_reason']}")
    out.append("## All of them")
    for j in d["jobs"]:
        out += [f"### {j['title']}", *(f"- {m['name']}: {m['status']}" for m in d["models"] if m["job"] == j["id"])]
    return "\n\n".join(out)


def tidy_pdf(raw: str) -> str:
    """The words of a PDF as paragraphs, or nothing when they can't be got out cleanly (a scan,
    letters without a meaning, a form in pieces)."""
    pages = [[ln.strip() for ln in p.split("\n")] for p in raw.replace("\r", "").split("\f") if p.strip()]
    def edges(p: list[str]) -> set[int]:      # where a header or a footer stands
        full = [i for i, ln in enumerate(p) if ln]
        return {*full[:2], *full[-2:]}

    on: dict[str, int] = {}
    for p in pages:
        for ln in {re.sub(r"\d+", "#", p[i]) for i in edges(p)}:
            on[ln] = on.get(ln, 0) + 1
    long = sorted(len(ln) for p in pages for ln in p if ln)
    width = long[len(long) * 4 // 5] if long else 0
    paras, last = [""], ""
    for p in pages:
        edge = edges(p)
        for i, ln in enumerate(p):
            same = re.sub(r"\d+", "#", ln)
            if re.fullmatch(r"(?:page\s*)?#(?:\s*(?:/|of)\s*#)?|[-–—]\s*#\s*[-–—]", same, re.I) or len(pages) > 2 and i in edge and on.get(same, 0) > len(pages) / 2:
                continue
            if not ln:
                if re.search(r"[.!?:…\"”)]$", paras[-1]) or paras[-1] and len(paras[-1]) < 80:
                    paras.append("")
            elif re.match(r"[•▪●◦‣]\s*|[-–]\s+(?=[A-Z])", ln):
                paras.append("- " + re.sub(r"^\W+", "", ln))
            elif len(last) < 0.7 * width and ln[:1].isupper():     # a heading, or the end of a paragraph
                paras.append(ln)
            elif paras[-1].endswith("-") and ln[:1].islower():
                paras[-1] = paras[-1][:-1] + ln
            else:
                paras[-1] = f"{paras[-1]} {ln}".strip()
            last = ln
    text = "\n\n".join(p for p in paras if p)
    words = text.split()
    letters = sum(c.isalpha() for c in text)
    whole = [w for w in words if re.fullmatch(r"\W*[^\W\d_]{2,}(?:['’-][^\W\d_]+)*\W*", w)]
    if len(words) < 20 or "�" in text or letters < 0.65 * len(text) or len(whole) < 0.6 * len(words) or not 3 <= letters / len(words) <= 10:
        return ""
    return re.sub(r"(?m)^(#|>|\|)", r"\\\1", text)


async def pdf_text(data: bytes) -> str:
    """With poppler's ``pdftotext``, where the host has it."""
    tool = shutil.which("pdftotext")
    if not tool:
        return ""
    with tempfile.NamedTemporaryFile(suffix=".pdf") as fh:     # 0600
        fh.write(data)
        fh.flush()
        p = await asyncio.create_subprocess_exec(tool, "-enc", "UTF-8", "-l", "300", fh.name, "-",
                                                 stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            out, _ = await asyncio.wait_for(p.communicate(), 20)
        except asyncio.TimeoutError:
            p.kill()
            return ""
    return await asyncio.to_thread(tidy_pdf, out.decode("utf-8", "replace")) if p.returncode == 0 else ""


Route = Callable[..., Awaitable[dict[str, Any]]]


class Pages:
    def __init__(self, client: Callable[[], Awaitable[httpx.AsyncClient]], status_key: Callable[[], str],
                 page: Route, about: Route, models: Callable[..., dict[str, Any]], review: Route,
                 listed: Route | None = None) -> None:
        self._client, self._key, self._listed = client, status_key, listed
        self._page, self._about, self._models, self._review = page, about, models, review
        self._docs: dict[str, str] = {}       # a file never changes under its id

    async def get(self, name: str, session: dict[str, Any]) -> Page:
        """Raises what the page's own route raises: 404, 403, 502."""
        kind, _, rest = name.partition("/")
        if kind == "page":
            text = (await self._page(rest, session))["markdown"]
            m = re.search(r"^#\s+(.+)$", text, re.M)
            return Page(m[1].strip() if m else rest, text)
        if kind == "review":
            return await self._of_review(await self._review(rest, session))
        if kind == "file":
            slug, _, file = rest.partition("/")
            doc = await self._review(slug, session)
            f = next((f for f in doc.get("files") or [] if f["id"] == file), None)
            if f is None or not f["name"].lower().endswith(DOCUMENTS) or f["name"] in OWN_DATA:
                raise HTTPException(404, "not found")
            return Page(f.get("caption") or f["name"], await self._document(doc["slug"], f))
        if name == "about":
            d = await self._about(session)
            if not d["exists"]:
                raise HTTPException(404, "not found")
            return Page(ABOUT, d["markdown"])
        if name == "models":
            return Page(MODELS, models_text(await asyncio.to_thread(self._models, session)))
        raise HTTPException(404, "not found")

    async def names(self, session: dict[str, Any]) -> list[tuple[str, str]]:
        """(name, title) of all pages there are for this session, but not the documents of review pages. Whether
        one has a text at all turns out when it is opened."""
        d = await self._listed(1000, session) if self._listed is not None else {}
        if d.get("error"):
            raise HTTPException(502, d["error"])
        rev = d.get("reviews") or {}
        return [*((f"page/{p['slug']}", p["title"]) for p in d.get("pages") or ()),
                *((f"review/{i['slug']}", i["title"]) for i in (*(rev.get("waiting") or ()), *(rev.get("done") or ()))),
                ("about", ABOUT), ("models", MODELS)]

    async def documents(self, reviews: list[str], session: dict[str, Any]) -> list[tuple[str, str]]:
        """…and the documents of these review pages (slugs)."""
        docs = await asyncio.gather(*(self._review(slug, session) for slug in reviews[:MOST_REVIEWS]), return_exceptions=True)
        return [(f"file/{d['slug']}/{f['id']}", f"{f.get('caption') or f['name']} ({d['title']})") for d in docs if isinstance(d, dict)
                for f in d.get("files") or () if f["name"].lower().endswith(DOCUMENTS) and f["name"] not in (*OWN_DATA, "page.txt")]

    async def sound(self, name: str, session: dict[str, Any]) -> bytes:
        """The sound that was made by hand for this review page."""
        doc = await self._review(name.partition("/")[2], session)
        f = next((f for f in doc.get("files") or [] if f["name"] == "read-aloud.mp3"), None)
        if f is None:
            raise HTTPException(404, "not found")
        return (await self._file(doc["slug"], f)).content

    async def _file(self, slug: str, f: dict[str, Any]) -> httpx.Response:
        if not FILE_ID_RE.fullmatch(f["id"]):
            raise HTTPException(404, "not found")
        try:
            r = await (await self._client()).get(f"/review-file/{slug}/{quote(f['id'], safe='')}", params={"k": self._key()})
        except httpx.HTTPError as e:
            raise HTTPException(502, "review pages can't be reached right now") from e
        if r.status_code != 200 or len(r.content) > MOST_BYTES:
            raise HTTPException(404, "not found")
        return r

    async def _of_review(self, doc: dict[str, Any]) -> Page:
        files = {f["name"]: f for f in doc.get("files") or []}
        if hand := files.get("read-aloud.mp3"):
            return Page(doc["title"], sound=f"/api/review/{quote(doc['slug'])}/file/{quote(hand['id'], safe='')}")
        out = [f"# {doc['title']}", doc.get("summary") or ""]
        waits = doc.get("status") == "open"
        if waits and doc.get("ask"):
            out += ["## What I need from you", doc["ask"]]
        if text := files.get("page.txt"):
            out += ["---", await self._document(doc["slug"], text)]
        elif not any(n in files for n in OWN_DATA):
            out += ["---", doc.get("markdown") or ""]
        if waits and doc.get("approve_does"):
            out += ["## Your answer", f"If you approve: {doc['approve_does']}"]
            if doc.get("changes_does"):
                out.append(f"If you ask for changes: {doc['changes_does']}")
        return Page(doc["title"], "\n\n".join(out))

    async def _document(self, slug: str, f: dict[str, Any]) -> str:
        name = f"{slug}/{f['id']}"
        if name in self._docs:
            return self._docs[name]
        r = await self._file(slug, f)
        text = await pdf_text(r.content) if f["name"].lower().endswith(".pdf") else r.content.decode("utf-8", "replace")
        while len(self._docs) >= 32:
            self._docs.pop(next(iter(self._docs)))
        self._docs[name] = text
        return text
