"""Read aloud on any page of the console (apps/alice-console/backend/reading): what is said, the sound
that grows while somebody listens, and who gets it."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import secrets
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps/alice-console"))

pytest.importorskip("ruamel.yaml")
pytest.importorskip("fastapi")
from backend.reading import pages as rp  # noqa: E402
from backend.reading import text as rt  # noqa: E402


def said(md: str) -> list[str]:
    return [t for t, _ in rt.pieces(md)]


# ─── what is said ───

def test_headings_lists_and_pauses():
    p = rt.pieces("---\ntitle: x\n---\n# The plan\n\nOne line\nand its rest. Then more.\n\n## 2. Rings\n- a\n- [x] b\n- [ ] c\n1. d\n")
    assert [t for t, _ in p] == ["The plan.", "One line and its rest.", "Then more.", "Part 2: Rings.", "a.", "Done: b.", "Not done yet: c.", "Number 1: d."]
    pauses = [b for _, b in p]
    assert pauses[0] == 0 and pauses[1] == pauses[3] == pauses[4] == rt.HEADING and pauses[2] == rt.SENTENCE and pauses[5] == rt.ITEM


def test_a_table_is_sentences_with_the_columns_names():
    assert said("| Name | Price | In stock |\n|---|--:|---|\n| Milk | $3 | ✅ |\n| Bread | — | ❌ |") == [
        "A table with 2 rows: Name, Price, In stock.", "Milk.", "Price: $3.", "In stock: yes.", "Bread.", "In stock: no."]
    assert said("| Ring | Who |\n|---|---|\n| Home | all of us |") == ["Home: all of us."]
    assert said("| | What | State |\n|---|---|---|\n| 1 | a \\| b | open |") == ["Number 1.", "What: a b.", "State: open."]
    rows = "\n".join(f"| r{i} | v |" for i in range(rt.ROWS + 5))
    assert said(f"| A | B |\n|---|---|\n{rows}")[-1] == "And 5 more rows on the page."


@pytest.mark.parametrize("md, never", [
    ("See https://example.com/a/b?c=1 and <https://x.org>.", ("http", "example", "x.org")),
    ("[the PR](https://github.com/a/b/pull/3) is open", ("github", "http")),
    ("[https://github.com/a](https://github.com/a)", ("github",)),
    ("```python\nimport secret_thing\n```", ("import", "secret")),
    ("~~~\n```\nx = 1\n~~~\nafter", ("x = 1",)),
    ("Run `rm -rf /tmp/x --now`.", ("rm", "tmp")),
    ("In `apps/console/frontend/review.js`.", ("apps", "/", "frontend")),
    ("Mail jason@example.com.", ("example",)),
    ("<script>alert(1)</script><!-- hidden --><b>shown</b>", ("alert", "hidden", "<")),
    ("**bold** _it_ ~~gone~~ `x`", ("*", "_", "~", "`")),
    ("![shot](a/b.png)", ("png",)),
])
def test_what_is_never_read_out(md, never):
    out = " ".join(said(md))
    assert not [n for n in never if n in out], out


@pytest.mark.parametrize("md, want", [
    ("[the PR](https://x.y/3) is open", "the PR is open."),
    ("In `backend/review.py`", "In review dot py."),
    ("On 2026-12-29 it took 5 kg, 10-12 GB and 3.5%.", "On December 29, 2026 it took 5 kilograms, 10 to 12 gigabytes and 3.5 percent."),
    ("e.g. #1227 → live", "for example number 1227 to live."),
    ("about 1 min, ≥ 4", "about 1 minute, at least 4."),
    ("the [[projects/alice-memory-worker]] and [[a/b|this one]]", "the alice memory worker and this one."),
])
def test_signs_and_shorthand(md, want):
    assert said(md) == [want]


def test_sentences_are_kept_whole_and_the_first_is_short():
    assert said('Mr. Smith said "Go." Then he left, i.e. at 3 p.m. on the dot.') == [
        'Mr Smith said "Go."', "Then he left, that is at 3 p.m. on the dot."]
    long = "This first sentence goes on for quite a while, and then for a while more, so that it would take long to make, which nobody likes."
    assert len(said(long)[0]) <= rt.FIRST and " ".join(said(long)) == long
    assert all(len(s) <= rt.LONG for s in said("word " * 400)) and all(len(s) <= rt.LONG for s in said("w" * 900))
    assert said("") == said("---\n\n***\n") == said("🎉") == []
    assert said("a " * rt.MOST)[-1].startswith("The page goes on")


def test_a_pdf_is_read_only_if_its_text_is_clean():
    pages = "\f".join(f"Report 2026\n\nThis {w} report is about the house and its new heating, which is qui-\nte good and {w}, as everybody says who has seen it.\n\n"
                      f"• one {w} thing\n\nPage {i}" for i, w in enumerate(("long", "short", "old", "new"), 1))
    t = rp.tidy_pdf(pages)
    assert "quite good" in t and "Page 2" not in t and "Report 2026" not in t and "- one old thing" in t
    for bad in ("", "a b c d " * 40, "�� words here " * 20, "12.5 33 1 88 4.2 " * 30, "Tiny."):
        assert rp.tidy_pdf(bad) == ""


# ─── the sound ───

np = pytest.importorskip("numpy")
pytest.importorskip("av")
from backend.reading import sounds as rs  # noqa: E402
from backend.reading import voice as rv  # noqa: E402


class Says:
    """A voice that takes as long as it is told, and remembers what it was asked."""

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.gate: asyncio.Event | None = None
        self.fails = False

    async def say(self, text: str, voice: str) -> bytes:
        self.asked.append(text)
        if self.gate:
            await self.gate.wait()
        if self.fails:
            raise RuntimeError("no")
        await asyncio.sleep(0)
        return bytes([len(text) % 251]) * rv.FRAME * 20


PIECES = [("One.", 0.0), ("Two things.", 0.35), ("And three.", 0.7)]


async def _all(store, key, a, b, n):
    return b"".join([x async for x in store.read(key, a, b, n)])


def test_every_frame_stands_alone():
    import av
    import io

    tone = (8000 * np.sin(np.arange(24000) * 0.1)).astype("int16")
    one = rv.encode(tone)
    assert len(one) % rv.FRAME == 0 and len(rv.silence()) == rv.FRAME
    data = rv.silence() * rv.frames(0.5) + one + rv.silence() * rv.frames(1)
    with av.open(io.BytesIO(data)) as f:
        x = np.concatenate([fr.to_ndarray().ravel() for fr in f.decode(audio=0)])
    x = x if x.dtype.kind == "f" else x / 32768
    loud = np.flatnonzero(np.abs(x) > 0.05) / 24000
    assert abs(len(x) / 24000 - len(data) / rv.BYTES_S) < 0.1            # a place in the file is a place in time
    assert abs(loud[0] - 0.5) < 0.1 and abs(loud[-1] - 1.5) < 0.12


def test_it_is_sent_while_it_grows_and_the_rest_is_silence(tmp_path):
    async def go():
        says = Says()
        says.gate = asyncio.Event()
        store = rs.Sounds(tmp_path / "s", says)
        key, n = rs.key_of(PIECES, "v"), 400 * rv.FRAME
        store.want(key, "page/a", PIECES, "v")
        probe = await asyncio.wait_for(_all(store, key, 0, 1, n), 1)       # what a phone asks first
        assert probe == rv.silence()[:2]
        end = await asyncio.wait_for(_all(store, key, n - 128, n - 1, n), 1)   # and what a player looks for at the end
        assert len(end) == 128
        whole, late = asyncio.create_task(_all(store, key, 0, n - 1, n)), asyncio.create_task(_all(store, key, 60 * rv.FRAME, 61 * rv.FRAME, n))
        await asyncio.sleep(0.05)
        assert not whole.done() and not late.done()
        says.gate.set()
        got = await asyncio.wait_for(whole, 5)
        size, done = store.size(key)
        assert done and len(got) == n and size < n
        on_disk = (tmp_path / "s" / f"{key}.mp3").read_bytes()
        assert got[:size] == on_disk and got[size:] == rv.silence() * ((n - size) // rv.FRAME)
        assert await late == got[60 * rv.FRAME:61 * rv.FRAME + 1]
        assert await _all(store, key, 0, size - 1, size) == on_disk        # later: as it is
        before = len(says.asked)
        store.want(key, "page/a", PIECES, "v")
        await asyncio.sleep(0.01)
        assert len(says.asked) == before == 3
        for f in (tmp_path / "s").iterdir():
            assert os.stat(f).st_mode & 0o777 == 0o600
            assert f.suffix == ".mp3" or b"Two things" not in f.read_bytes()
        assert os.stat(tmp_path / "s").st_mode & 0o777 == 0o700

    asyncio.run(go())


def test_the_latest_page_comes_first_and_a_change_makes_only_what_is_new(tmp_path):
    async def go():
        says = Says()
        store = rs.Sounds(tmp_path, says)
        first = [(f"First {i}.", 0.1) for i in range(30)]
        a = rs.key_of(first, "v")
        store.want(a, "page/a", first, "v")
        while len(says.asked) < 3:
            await asyncio.sleep(0)
        b = rs.key_of(PIECES, "v")
        store.want(b, "page/b", PIECES, "v")
        n = 5000 * rv.FRAME
        await _all(store, b, 0, n - 1, n)
        assert "And three." in says.asked and "First 20." not in says.asked
        await _all(store, a, 0, n - 1, n)
        says.asked.clear()
        changed = [*first[:10], ("Something new.", 0.1), *first[11:]]
        c = rs.key_of(changed, "v")
        store.want(c, "page/a", changed, "v")
        await _all(store, c, 0, n - 1, n)
        assert says.asked == ["Something new."]
        assert store.belongs(c, "page/a") and not store.belongs(c, "page/b")

    asyncio.run(go())


def test_a_voice_that_fails_ends_it_and_the_next_tap_tries_again(tmp_path):
    async def go():
        says = Says()
        says.fails = True
        store = rs.Sounds(tmp_path, says)
        key, n = rs.key_of(PIECES, "v"), 400 * rv.FRAME
        store.want(key, "page/a", PIECES, "v")
        with pytest.raises(rs.Failed):
            await asyncio.wait_for(_all(store, key, 0, n - 1, n), 2)
        says.fails = False
        store.want(key, "page/a", PIECES, "v")
        assert len(await asyncio.wait_for(_all(store, key, 0, n - 1, n), 2)) == n

    asyncio.run(go())


def test_only_the_beginning_until_somebody_taps(tmp_path, monkeypatch):
    monkeypatch.setattr(rs, "UNHEARD", 2)

    async def go():
        says = Says()
        store = rs.Sounds(tmp_path, says)
        keys = []
        for i in range(4):
            words = [(f"Page {i}.", 0.0), *PIECES]
            keys.append(rs.key_of(words, "v"))
            store.want(keys[-1], f"page/{i}", words, "v", all_=False)
            await asyncio.sleep(0.05)
        assert len(says.asked) == 4 * rs.AHEAD
        assert [store.belongs(k, f"page/{i}") for i, k in enumerate(keys)] == [False, False, True, True]
        assert len(list(tmp_path.glob("*.part"))) == 2
        store.want(keys[3], "page/3", [], "")
        n = 400 * rv.FRAME
        assert len(await asyncio.wait_for(_all(store, keys[3], 0, n - 1, n), 2)) == n
        assert says.asked[8:] == ["Two things.", "And three."] and store.meta(keys[3])

    asyncio.run(go())


def test_old_ones_are_cleared_away(tmp_path, monkeypatch):
    monkeypatch.setattr(rs, "KEEP_BYTES", 2500)
    now = time.time()
    for i, days in enumerate((40, 3, 2, 1)):
        for kind in ("mp3", "json"):
            f = tmp_path / f"{i:040x}.{kind}"
            f.write_bytes(b"x" * 1000)
            os.utime(f, (now - days * 86400,) * 2)
    (tmp_path / "places-x.json").write_text("{}")
    rs.Sounds(tmp_path, Says())._sweep()
    assert sorted(f.name for f in tmp_path.iterdir()) == sorted([*(f"{i:040x}.{k}" for i in (2, 3) for k in ("mp3", "json")), "places-x.json"])


# ─── through the console, from the real status site ───

main = pytest.importorskip("backend.main")
sec = pytest.importorskip("backend.security")
from fastapi.testclient import TestClient  # noqa: E402

from backend import voice as cv  # noqa: E402
from status_site import review_items  # noqa: E402
from status_site.server import Config, make_server  # noqa: E402

PASSWORD = "correct horse battery"
PLAN = "# The plan\n\n" + "\n\n".join(f"Paragraph number {i} says something about the house." for i in range(1, 13))


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _login(path: Path, name: str) -> None:
    salt = secrets.token_bytes(16)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"username": name, "hash": _b64(main._scrypt(PASSWORD, salt)), "salt": _b64(salt),
                                "session_key": _b64(secrets.token_bytes(32))}))


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setenv("ALICE_MIND", str(tmp_path / "nomind"))
    cfg = Config(status_dir=tmp_path / "status", surface_dir=tmp_path / "surface", upload_dir=tmp_path / "up", key="site-key", port=0, host="127.0.0.1")
    cfg.status_dir.mkdir()
    (cfg.status_dir / "plan.md").write_text(PLAN)
    (cfg.status_dir / "tiny.md").write_text("# Hi\n")
    (tmp_path / "page.txt").write_text("## What changes\n\nThe **boiler** moves.\n")
    (tmp_path / "read-aloud.mp3").write_bytes(b"\xff\xf3" * 500)
    (tmp_path / "scan.pdf").write_bytes(b"%PDF-1.4 x")
    base = {"title": "Look at the heating", "summary": "The boiler could move to the cellar this spring.", "ask": "Shall it?", "approve_does": "It is ordered."}
    review_items.save(cfg.status_dir, "heat", {**base, "files": [{"path": str(tmp_path / "page.txt")}, {"path": str(tmp_path / "scan.pdf")}]}, new=True)
    review_items.save(cfg.status_dir, "hand", {**base, "files": [{"path": str(tmp_path / "page.txt")}, {"path": str(tmp_path / "read-aloud.mp3")}]}, new=True)
    srv = make_server(cfg)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    _login(tmp_path / "auth.json", "jason")
    for who in ("katie", "second"):
        _login(tmp_path / "users" / who / "auth.json", who)
    (tmp_path / "principals.yaml").write_text(
        "principals:\n  jason: {role: owner, primary: true}\n  second: {role: owner}\n  katie: {role: household}\n")
    (tmp_path / "key").write_text("site-key\n")
    monkeypatch.setenv("ALICE_CONSOLE_PRINCIPALS", str(tmp_path / "principals.yaml"))
    monkeypatch.setattr(main, "AUTH_FILE", tmp_path / "auth.json")
    monkeypatch.setattr(main, "STATUS_KEY_FILE", tmp_path / "key")
    monkeypatch.setattr(main, "STATUS_SITE_URL", f"http://127.0.0.1:{srv.server_address[1]}")
    monkeypatch.setattr(main, "_CHAT_CLIENT", None)
    monkeypatch.setattr(cv, "VOICE_BACKEND", "fake")
    monkeypatch.setattr(cv, "SETTINGS_FILE", tmp_path / "voice.json")
    monkeypatch.setattr(cv, "_current_voice", None)
    says = Says()

    async def client():
        import httpx
        return httpx.AsyncClient(base_url=main.STATUS_SITE_URL)

    from backend import nav, review
    from backend.reading import routes

    nav_r = nav.build_router(main.require_session, tmp_path / "nomind", main.STATUS_SITE_URL, lambda: "site-key")
    rev_r = review.build_router(main.require_session, client, lambda: "site-key", None)
    pages = rp.Pages(client, lambda: "site-key", nav_r.page, nav_r.about_me, nav_r.model_notes, rev_r.item)
    router = routes.build_router(main.require_session, pages, lambda s: main._session_principal(s).id, voice=says)
    had = list(main.app.router.routes)
    main.app.router.routes[:] = [*router.routes, *(r for r in had if not getattr(r, "path", "").startswith("/api/read"))]
    main.app.dependency_overrides.pop(main.require_session, None)
    sec.LIMITER.reset()
    sec.PRINCIPAL_LIMITER.reset()
    cfg.says, cfg.folder = says, tmp_path / "audio" / "pages"
    yield cfg
    main.app.router.routes[:] = had
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def as_(site):
    with TestClient(main.app, client=("127.0.0.1", 40000)) as c:
        def sign_in(name=None):
            c.cookies.clear()
            if name:
                assert c.post("/login", data={"username": name, "password": PASSWORD}).status_code == 200
            return c
        yield sign_in


def test_only_who_may_open_the_page_gets_its_sound(as_, site):
    c = as_("jason")
    info = c.get("/api/read", params={"page": "page/plan"}).json()
    assert info["ok"] and not info["exact"] and info["place"] == 0 and info["title"] == "The plan"
    time.sleep(0.2)
    assert len(site.says.asked) == rs.AHEAD                     # looking at a page makes only its beginning
    assert c.get(info["url"]).status_code == 200
    for who, code in ((None, 401), ("katie", 403)):
        c = as_(who)
        for url in (info["url"], "/api/read?page=page/plan"):
            r = c.get(url)
            assert r.status_code == code and b"Paragraph" not in r.content
        assert c.post("/api/read/place", json={"page": "page/plan", "key": info["key"], "at": 3}).status_code == code
    c = as_("jason")
    assert c.get(info["url"].replace("page%2Fplan", "review%2Fheat")).status_code == 404   # not that page's sound
    (site.status_dir / "plan.md").unlink()
    assert c.get(info["url"]).status_code == 404                # the page is gone, so is its sound


@pytest.mark.parametrize("page", ["page/plan", "review/heat", "about", "models", "page/index", "file/heat/x"])
def test_no_page_of_the_owners_is_made_a_sound_for_anybody_else(as_, site, page):
    for who, code in ((None, 401), ("katie", 403)):
        c = as_(who)
        for r in (c.get("/api/read", params={"page": page}), c.get(f"/api/read/sound/{'a' * 40}", params={"page": page, "n": 144000}),
                  c.post("/api/read/place", json={"page": page, "key": "a" * 40, "at": 1})):
            assert r.status_code == code and "seconds" not in r.text
    time.sleep(0.1)
    assert not site.says.asked and not site.folder.exists()


def test_the_sound_needs_what_the_page_needs(as_, site, monkeypatch):
    """The status site gives nothing without its key: then there is no sound either, though it was made before."""
    c = as_("jason")
    url = c.get("/api/read?page=page/plan").json()["url"]
    assert c.get(url).status_code == 200
    from backend import nav

    real = nav.httpx.AsyncClient.get

    async def keyless(self, u, **kw):
        kw.pop("headers", None)
        return await real(self, u, **kw)

    monkeypatch.setattr(nav.httpx.AsyncClient, "get", keyless)
    assert c.get(url).status_code == 404 and c.get("/api/read?page=page/plan").status_code == 404


def test_no_sound_is_made_of_a_private_call(as_, site, tmp_path, monkeypatch):
    """Only pages have one. What was said in private is in no page, and no name leads to it."""
    from backend.calls.kept import Kept
    from backend.calls.private import SAID

    words, call = "the ring is in the blue teapot behind the barrel", "talk-" + "ab" * 16
    k = Kept(tmp_path / "words")
    k.put("jason", call, "call-1", words, "them")
    monkeypatch.setattr(main, "_KEPT", k)
    row = {"id": "call-1", "client_id": "call-1", "from": "jason", "at": "2026-12-29T19:52:00-05:00", "text": SAID, "voice_mode": "call"}
    (site.status_dir / ".chat.jsonl").write_text(json.dumps(row) + "\n")
    (site.status_dir / "index.md").write_text("# Overview\n\n## Notes\n\nThere is quite a lot to be done in the house and the garden.\n")
    c = as_("jason")
    assert words in c.get("/api/chat?private=1").text            # he sees them in his chat
    for name in ("chat", "chat/call-1", "message/call-1", "call", f"call/{call}", "calls/private", "account", f"private/{call}",
                 "page/chat", "page/.chat", f"page/{call}", f"page/../words/jason/{call}", "review/chat", f"file/heat/{call}"):
        assert c.get("/api/read", params={"page": name}).status_code in (400, 404), name
    info = c.get("/api/read", params={"page": "page/index"}).json()
    assert info["ok"] and c.get(info["url"]).status_code == 200
    assert site.says.asked and not any("teapot" in s for s in site.says.asked)
    assert not [p for p in tmp_path.rglob("*") if p.is_file() and b"teapot" in p.read_bytes() and "words" not in p.parts]


def test_ranges_and_the_second_time(as_, site):
    c = as_("jason")
    info = c.get("/api/read?page=page/plan").json()
    n = int(info["url"].partition("&n=")[2])
    r = c.get(info["url"], headers={"Range": "bytes=0-1"})
    assert (r.status_code, len(r.content), r.headers["content-range"], r.headers["content-type"]) == (206, 2, f"bytes 0-1/{n}", "audio/mpeg")
    assert "private" in r.headers["cache-control"]
    r = c.get(info["url"], headers={"Range": f"bytes={n // 2}-"})
    assert r.status_code == 206 and len(r.content) == n - n // 2
    assert c.get(info["url"], headers={"Range": f"bytes={n}-"}).status_code == 416
    assert len(c.get(info["url"], headers={"Range": "bytes=-100"}).content) == 100
    again = c.get("/api/read?page=page/plan").json()
    assert again["exact"] and "&n=" not in again["url"] and again["key"] == info["key"]
    r = c.get(again["url"])
    assert abs(len(r.content) / rv.BYTES_S - again["seconds"]) < 0.01 and len(site.says.asked) == 13
    assert c.get(f"/api/read/sound/{'0' * 40}?page=page/plan").status_code == 404
    assert c.get("/api/read/sound/..%2f..%2fauth?page=page/plan").status_code == 404


def test_the_place_is_each_persons_own_and_survives_a_change(as_, site):
    c = as_("jason")
    info = c.get("/api/read?page=page/plan").json()
    c.get(info["url"])
    r = c.post("/api/read/place", json={"page": "page/plan", "key": info["key"], "at": 4.2}).json()
    assert r["exact"] and r["seconds"] == r["made"] > 4.2
    assert c.get("/api/read?page=page/plan").json()["place"] == 4.2
    for bad in (-1, "x", None, 1e9):
        assert c.post("/api/read/place", json={"page": "page/plan", "key": info["key"], "at": bad}).status_code == 400
    assert as_("second").get("/api/read?page=page/plan").json()["place"] == 0
    c = as_("jason")
    marks = json.loads((site.folder / f"{info['key']}.json").read_text())["marks"]
    was = [m for m in marks if m[1] <= 4.2 * rv.BYTES_S][-1]
    site.says.asked.clear()
    (site.status_dir / "plan.md").write_text(PLAN.replace("# The plan\n", "# The plan\n\nA new first line.\n"))
    new = c.get("/api/read?page=page/plan").json()
    assert new["key"] != info["key"] and site.says.asked[:1] == ["A new first line."]
    assert new["place"] > 4.2
    c.get(new["url"])
    same = next(m for m in json.loads((site.folder / f"{new['key']}.json").read_text())["marks"] if m[0] == was[0])
    assert abs((new["place"] - same[1] / rv.BYTES_S) - (4.2 - was[1] / rv.BYTES_S)) < 0.02
    for f in site.folder.iterdir():
        assert os.stat(f).st_mode & 0o777 == 0o600


def test_a_review_page_says_all_that_matters_and_a_hand_made_sound_wins(as_, site, monkeypatch):
    c = as_("jason")
    assert c.get("/api/read?page=page/tiny").json() == {"ok": False}
    info = c.get("/api/read?page=review/heat").json()
    c.get(info["url"])
    out = " ".join(site.says.asked)
    order = [out.index(x) for x in ("Look at the heating", "could move to the cellar", "What I need from you", "Shall it?", "What changes", "The boiler moves", "If you approve: It is ordered")]
    assert order == sorted(order)
    hand = c.get("/api/read?page=review/hand").json()
    assert hand["url"].startswith("/api/review/hand/file/") and hand["url"].endswith("read-aloud.mp3")
    assert c.post("/api/read/place", json={"page": "review/hand", "key": hand["key"], "at": 12}).status_code == 200
    assert c.get("/api/read?page=review/hand").json()["place"] == 12
    scan = next(f["id"] for f in review_items.load(site.status_dir, "heat")["files"] if f["name"] == "scan.pdf")
    assert c.get("/api/read", params={"page": f"file/heat/{scan}"}).json() == {"ok": False}      # nothing to be got out of it
    for gone in ("review/nope", "file/heat/1-01-nope.pdf", "file/heat", "tasks", "", "page/../auth"):
        assert c.get("/api/read", params={"page": gone}).status_code in (400, 404), gone
    monkeypatch.setattr(cv, "VOICE_BACKEND", "off")
    assert c.get("/api/read?page=page/plan").json() == {"ok": False}


def test_the_voice_runs_apart_and_gives_way(tmp_path, monkeypatch):
    monkeypatch.setenv("ALICE_CONSOLE_VOICE", "fake")

    async def go():
        v = rv.Voice()
        try:
            data = await asyncio.wait_for(v.say("Hello there.", "af_heart"), 60)
            assert data and len(data) % rv.FRAME == 0
            assert os.getpriority(os.PRIO_PROCESS, v._p.pid) == 19
            v._p.kill()
            await v._p.wait()
            assert await asyncio.wait_for(v.say("Hello there.", "af_heart"), 60) == data     # it comes back
        finally:
            p = v._p
            v.close()
            if p:
                await p.wait()

    asyncio.run(go())
