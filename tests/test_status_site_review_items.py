"""Review items: what is put in front of the owner with ``status-review``, its
page, its files and his answer. Nothing addressed to him leads to GitHub."""

from __future__ import annotations

import http.client
import json
import math
import re
import struct
import threading
import wave

import pytest

from status_site import gh_links, review_items
from status_site.cli import main_review
from status_site.server import (
    Config,
    SectionBroadcaster,
    make_server,
    read_review,
    section_renderers,
)
from tests import esm_sh

KEY = "review-item-key"
PR = "https://github.com/acme/widgets/pull/12"
SUMMARY = "The shopkeeper has a new voice. These are two of her lines, as the game plays them."


def spec(**kw) -> dict:
    return {
        "title": "Hear the shopkeeper",
        "summary": SUMMARY,
        "ask": "Is this her?",
        "approve_does": "She sounds like this for everybody.",
        **kw,
    }


@pytest.fixture
def clip(tmp_path):
    path = tmp_path / "in" / "line one.wav"
    path.parent.mkdir()
    with wave.open(str(path), "wb") as w:
        w.setparams((1, 2, 8000, 0, "NONE", ""))
        w.writeframes(b"".join(struct.pack("<h", int(9000 * math.sin(i / 5))) for i in range(16000)))
    return path


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setenv("ALICE_MIND", str(tmp_path / "nomind"))
    monkeypatch.delenv("ALICE_REVIEW_TODOS_PATH", raising=False)
    status = tmp_path / "status"
    (status / "threads").mkdir(parents=True)
    (status / "index.md").write_text("# Overview\n")
    (status / "pages.json").write_text('[{"slug":"index","title":"Overview"}]')
    monkeypatch.setenv("STATUS_DIR", str(status))
    cfg = Config(
        status_dir=status, surface_dir=tmp_path / "surface", upload_dir=tmp_path / "up",
        key=KEY, port=0, host="127.0.0.1", sse_tick_seconds=0.1,
    )
    srv = make_server(cfg)
    cfg.broadcaster = SectionBroadcaster(section_renderers(cfg), tick_seconds=0.1)
    cfg.broadcaster.start()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield cfg, srv.server_address[1]
    cfg.broadcaster.stop.set()
    srv.shutdown()
    srv.server_close()


def req(port, method, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.request(method, path, body=json.dumps(body) if body is not None else None, headers={"X-Status-Key": KEY, **(headers or {})})
    r = c.getresponse()
    out = r.status, dict(r.getheaders()), r.read()
    c.close()
    return out


def act(port, **kw):
    code, _, body = req(port, "POST", "/api/review-action", {"key": KEY, **kw})
    return code, json.loads(body)


def surfaces(cfg):
    return sorted(cfg.surface_dir.glob("*.md")) if cfg.surface_dir.exists() else []


# ---- the rules ------------------------------------------------------------------


@pytest.mark.parametrize("change, why", [
    ({"summary": ""}, "summary is missing"),
    ({"summary": "New voice."}, "too short"),
    ({"summary": f"{SUMMARY} See {PR}"}, "GitHub address"),
    ({"summary": f"{SUMMARY} It is all in #548."}, "#number"),
    ({"summary": f"{SUMMARY} Merges the pull request."}, "a pull request"),
    ({"title": "Review PR 12"}, "a pull request"),
    ({"ask": ""}, "asked to decide"),
    ({"approve_does": ""}, "what approving does"),
    ({"files": []}, "nothing to look at"),
    ({"files": [], "technical": [PR]}, "nothing to look at"),
    ({"files": [], "link": PR}, "can't be GitHub"),
    ({"link": "See it=https://www.GitHub.com:443/acme/widgets"}, "can't be GitHub"),
    ({"link": "github.com/acme/widgets"}, "not a web address"),
    ({"link": "javascript:alert(1)"}, "not a web address"),
    ({"link": "//github.com/acme"}, "not a web address"),
    ({"technical": ["javascript:alert(1)"]}, "not a web address"),
])
def test_an_item_unfit_to_show_is_refused_and_leaves_nothing(tmp_path, clip, change, why):
    with pytest.raises(review_items.ItemError, match=re.escape(why)):
        review_items.save(tmp_path, "voice", spec(files=[{"path": str(clip)}], **{k: v for k, v in change.items() if k != "files"})
                          | change, new=True)
    assert review_items.all_items(tmp_path) == []


@pytest.mark.parametrize("name", ["", "../x", "Voice", "a/b", ".lock", "bug-3", "todo-1", "ghi-a-b-3", "task-1", "ask-1", "a" * 61])
def test_bad_names(tmp_path, clip, name):
    with pytest.raises(review_items.ItemError, match="bad name"):
        review_items.save(tmp_path, name, spec(files=[{"path": str(clip)}]), new=True)


@pytest.mark.parametrize("name", ["page.html", "drawing.svg", "all.zip", "noext"])
def test_files_the_page_cannot_show_are_refused(tmp_path, name):
    (tmp_path / name).write_text("x")
    with pytest.raises(review_items.ItemError, match="can't show"):
        review_items.save(tmp_path, "voice", spec(files=[{"path": str(tmp_path / name)}]), new=True)


def test_a_link_to_the_game_is_enough(tmp_path):
    item = review_items.save(tmp_path, "play", spec(link="Play it=https://game.example/?a=b"), new=True)
    assert item["link"] == {"label": "Play it", "url": "https://game.example/?a=b"}
    assert review_items.save(tmp_path, "page", spec(link="#style-bible"), new=True)["link"]["url"] == "#style-bible"


def test_update_keeps_the_rest_replaces_files_and_puts_it_back(tmp_path, clip):
    review_items.save(tmp_path, "voice", spec(files=[{"path": str(clip), "caption": "One"}]), new=True)
    review_items.answer(tmp_path, "voice", "modify", "slower", 1, lambda item: None)
    assert review_items.open_items(tmp_path) == []
    with pytest.raises(review_items.ItemError):
        review_items.save(tmp_path, "voice", spec(), new=True)

    item = review_items.save(tmp_path, "voice", {"title": "Hear her again"}, new=False)
    assert item["status"] == "open" and item["answer"] is None and item["rev"] == 2
    assert item["summary"] == SUMMARY and [f["caption"] for f in item["files"]] == ["One"]

    item = review_items.save(tmp_path, "voice", {"files": [{"path": str(clip), "caption": "Two"}]}, new=False)
    folder = tmp_path / "review-items" / "voice" / "files"
    assert [p.name for p in folder.iterdir()] == [f["id"] for f in item["files"]] == ["3-01-line_one.wav"]
    # A refused update leaves the item as it was.
    with pytest.raises(review_items.ItemError):
        review_items.save(tmp_path, "voice", {"files": []}, new=False)
    assert review_items.load(tmp_path, "voice") == item


def test_news_counts_only_what_is_new_to_look_at(tmp_path, clip):
    def save(new=False, **kw):
        return review_items.save(tmp_path, "voice", kw, new=new)["news"]

    one = {"path": str(clip), "caption": "One"}
    assert save(new=True, **spec(files=[one])) == 1
    assert save(title="Hear her again", summary=SUMMARY + " Again.", technical=[PR]) == 1
    assert save(files=[one]) == 1                                  # the same file, sent again
    assert save(files=[{**one, "caption": "Another"}]) == 2
    clip.write_bytes(clip.read_bytes() + b"\0\0")
    assert save(files=[{**one, "caption": "Another"}]) == 3
    assert save(ask="Is this really her?") == 4
    assert save(link="https://game.example/play") == 5
    review_items.answer(tmp_path, "voice", "modify", "Slower", None, lambda _i: None)
    assert save(title="Hear her a third time") == 6                # it needs him once more
    assert review_items.page(review_items.load(tmp_path, "voice"))["news"] == 6


def test_news_of_an_item_from_before_it_was_counted(tmp_path, clip):
    item = review_items.save(tmp_path, "voice", spec(files=[{"path": str(clip)}]), new=True)
    del item["news"]
    review_items._write(tmp_path, item)
    assert review_items.save(tmp_path, "voice", {"ask": "Is it?"}, new=False)["news"] == 2


def test_urgent_counts_for_one_time(tmp_path, clip, monkeypatch):
    monkeypatch.setenv("STATUS_DIR", str(tmp_path))
    args = ["--title", "Hear her", "--summary", SUMMARY, "--ask", "Is it?", "--approve-does", "Used.", "--file", str(clip)]
    assert main_review(["add", "voice", *args, "--urgent"]) == 0
    row = lambda: review_items.row(review_items.load(tmp_path, "voice"), str)  # noqa: E731
    assert row()["urgent"] is True and row()["news"] == 1
    assert main_review(["update", "voice", "--ask", "Or not?"]) == 0
    assert row()["urgent"] is False and row()["news"] == 2


# ---- GitHub stays small print ------------------------------------------------------


def test_split_takes_github_out_and_keeps_the_words():
    text, links = gh_links.split(f"Merge [the fix]({PR}) now, or see {PR}. Also https://evilgithub.com/a and https://x.dev/b")
    assert text == "Merge the fix now, or see widgets pull request 12. Also https://evilgithub.com/a and https://x.dev/b"
    assert links == [{"label": "widgets pull request 12", "url": PR}]


@pytest.mark.parametrize("url, yes", [
    (PR, True), ("github.com/a", True), ("https://GITHUB.com./a", True), ("https://u@github.com/a", True),
    ("https://raw.githubusercontent.com/a", True), ("https://notgithub.com/a", False),
    ("https://acme.github.io/play", False), ("https://game.example/github.com", False),
])
def test_is_github(url, yes):
    assert gh_links.is_github(url) is yes


def test_waiting_lines_open_their_page_and_not_github(site, tmp_path, monkeypatch):
    cfg, _ = site
    task = tmp_path / "nomind" / "inner" / "tasks" / "task-0007"
    task.mkdir(parents=True)
    (task / "task.yaml").write_text(
        f'id: task-0007\nkind: woy\nstatus: draft\nverb: Try\ntarget: the new map\ncontext: "built in {PR}"\n'
        "created: 2026-12-01T00:00:00Z\n")
    (cfg.status_dir / "asks.jsonl").write_text(json.dumps(
        {"id": "a1", "text": f"**Pick a [color]({PR})**: soon\nsee {PR}", "created": "2026-12-01T00:00:00Z",
         "link": {"label": "Look", "url": PR}}) + "\n")
    (cfg.status_dir / "waiting-on-you.md").write_text(f"- [ ] **Call the shop**: about [this]({PR})\n")
    data = section_renderers(cfg)["your_todo"]()
    cards = {c["id"]: c for c in data["your_todo_cards"]}
    assert cards["task-0007"]["page"] == "review-task-0007" and cards["a1"]["page"] == "review-ask-a1"
    for c in cards.values():
        assert [t["url"] for t in c.pop("technical")] == [PR]
        assert "github.com" not in json.dumps(c)
    assert "github.com" not in data["your_todo_cards_html"] and "github.com" not in json.dumps(data["rows"][0]["md"])
    hand = data["your_todo_md"].splitlines()[0]
    assert hand == f"- [ ] **Call the shop**: about this ([technical details]({PR}))"
    # ask + task + hand-written bullet, each once
    assert data["markdown"] == "3 items waiting on you"


# ---- the page ------------------------------------------------------------------------


@pytest.fixture
def item(site, clip):
    cfg, _ = site
    return review_items.save(cfg.status_dir, "voice", spec(
        technical=[PR],
        files=[{"path": str(clip), "group": "Shopkeeper", "caption": "Greeting", "text": "Come in, <b>friend</b>!"}],
    ), new=True)


def test_the_list_shows_items_only_and_links_here(site, item):
    cfg, port = site
    data = section_renderers(cfg)["your_todo"]()
    (row,) = data["reviews"]
    assert row["link"] == f"{cfg.public_url}/?p=review-voice" and row["title"] == "Hear the shopkeeper"
    assert "github.com" not in json.dumps(data)
    assert data["markdown"] == "1 items waiting on you"
    md = req(port, "GET", "/index.md")[2].decode()
    assert "[Hear the shopkeeper](?p=review-voice)" in md and "github.com" not in md


def test_files_need_the_key_and_only_listed_ones_are_served(site, item, clip):
    cfg, port = site
    fid = item["files"][0]["id"]
    url = f"/review-file/voice/{fid}"
    assert req(port, "GET", url)[0] == 403
    assert req(port, "GET", f"{url}?k=nope")[0] == 403
    code, head, body = req(port, "GET", f"{url}?k={KEY}")
    assert code == 200 and body == clip.read_bytes() and head["Content-Type"] == "audio/wav"
    code, head, body = req(port, "GET", f"{url}?k={KEY}", headers={"Range": "bytes=0-9"})
    assert code == 206 and body == clip.read_bytes()[:10]

    (cfg.status_dir / "review-items/voice/files/stray.wav").write_bytes(b"x")
    for path in ("stray.wav", "item.json", "..%2Fitem.json", "%2e%2e%2f%2e%2e%2f%2e%2e%2findex.md", ".lock"):
        assert req(port, "GET", f"/review-file/voice/{path}?k={KEY}")[0] == 404
    for path in ("/review-items/voice/item.json", f"/review-items/voice/files/{fid}", f"/review-file/none/{fid}?k={KEY}"):
        assert req(port, "GET", path)[0] == 404


def test_every_item_in_one_list_newest_first(site, clip, monkeypatch):
    cfg, port = site
    day = iter(range(1, 9))

    def at_day(change, *args, **kw):
        n = next(day)   # the clocks change on the 8th
        monkeypatch.setattr(review_items, "_now", lambda: f"2026-03-0{n}T10:00:00-0{4 if n == 8 else 5}00")
        change(cfg.status_dir, *args, **kw)

    for slug in ("yes", "redo", "gone", "waits"):
        at_day(review_items.save, slug, spec(title=f"The {slug} one", files=[{"path": str(clip)}]), new=True)
    at_day(review_items.answer, "yes", "approve", "", 1, lambda i: None)
    at_day(review_items.answer, "redo", "modify", "slower", 1, lambda i: None)
    at_day(review_items.close, "gone")
    at_day(review_items.close, "yes")   # tidied away later: still his answer, of that day

    assert req(port, "GET", "/api/review-items")[0] == 403
    code, _, body = req(port, "GET", "/api/review-items?k=nope")
    assert code == 403 and b"The " not in body
    code, _, body = req(port, "GET", f"/api/review-items?k={KEY}")
    items = json.loads(body)["items"]
    assert code == 200 and [(i["slug"], i["state"]) for i in items] == [
        ("gone", "closed"), ("redo", "changes"), ("yes", "approved"), ("waits", "waiting")]
    assert items[2] == {"slug": "yes", "title": "The yes one", "state": "approved", "at": 1772722800}


def test_a_listed_id_can_not_point_outside_the_item(site, item):
    cfg, _ = site
    path = cfg.status_dir / "review-items/voice/item.json"
    data = json.loads(path.read_text())
    data["files"][0]["id"] = "../item.json"
    path.write_text(json.dumps(data))
    assert review_items.file_path(cfg.status_dir, "voice", "../item.json") is None


def test_approve_reaches_the_agent_and_leaves_the_list(site, item):
    cfg, port = site
    assert act(port, key="wrong", slug="voice", action="approve")[0] == 403
    assert act(port, slug="voice", action="reject")[0] == 400
    code, body = act(port, slug="voice", action="approve", rev=1, notes="lovely")
    assert code == 200 and body["status"] == "approved"
    (f,) = surfaces(cfg)
    doc = f.read_text()
    assert f.name.endswith("status-review-approve-voice.md") and "type: status-review-approve" in doc
    assert "Approving does: She sounds like this for everybody." in doc and PR in doc and "lovely" in doc
    assert section_renderers(cfg)["your_todo"]()["reviews"] == []
    # The second tap of a double tap says so and sends nothing.
    assert act(port, slug="voice", action="approve", rev=1)[0] == 409
    assert len(surfaces(cfg)) == 1
    assert read_review(cfg, "voice")["answer"]["notes"] == "lovely"


def test_changes_need_words_and_come_back_with_the_update(site, item):
    cfg, port = site
    assert act(port, slug="voice", action="modify", notes=" ")[0] == 400
    assert act(port, slug="voice", action="modify", notes="slower")[0] == 200
    (f,) = surfaces(cfg)
    assert "slower" in f.read_text() and "status-review update voice" in f.read_text()
    assert review_items.open_items(cfg.status_dir) == []
    review_items.save(cfg.status_dir, "voice", {}, new=False)
    # He can't approve the version he isn't looking at.
    assert act(port, slug="voice", action="approve", rev=1)[0] == 409
    assert act(port, slug="voice", action="approve", rev=2)[0] == 200


def test_an_answer_that_could_not_be_sent_is_not_recorded(tmp_path, clip):
    review_items.save(tmp_path, "voice", spec(files=[{"path": str(clip)}]), new=True)

    def fail(_item):
        raise OSError("disk full")

    with pytest.raises(OSError):
        review_items.answer(tmp_path, "voice", "approve", "", None, fail)
    assert review_items.load(tmp_path, "voice")["status"] == "open"


def test_a_bug_fix_has_a_page_and_its_answer_goes_the_usual_way(site):
    cfg, port = site
    (cfg.status_dir / "bug-4.md").write_text(
        f"---\nreport_id: 4\ntitle: Door stuck\nstatus: in-progress\nsummary: It opens again.\npr_url: {PR}\n---\nSee {PR}\n")
    page = json.loads(req(port, "GET", f"/api/review?slug=bug-4&k={KEY}")[2])
    assert page["title"] == "Bug 4: Door stuck" and [t["url"] for t in page.pop("technical")] == [PR]
    assert "github.com" not in json.dumps(page)
    assert act(port, slug="bug-4", action="approve")[0] == 200
    assert "status-bug-approve" in surfaces(cfg)[0].name
    assert json.loads(req(port, "GET", f"/api/review?slug=bug-4&k={KEY}")[2])["status"] == "approved"
    assert act(port, slug="bug-4", action="approve")[0] == 409


def test_a_review_todo_has_a_page_and_leaves_with_the_answer(site, tmp_path, monkeypatch):
    from core.review_todos import emit_review_todo

    cfg, port = site
    store = tmp_path / "todos.jsonl"
    monkeypatch.setenv("ALICE_REVIEW_TODOS_PATH", str(store))
    rec = emit_review_todo("outbound-draft", PR, "The letter", path=store)
    slug = f"todo-{rec['id']}"
    page = json.loads(req(port, "GET", f"/api/review?slug={slug}&k={KEY}")[2])
    assert page["link"] is None and [t["url"] for t in page["technical"]] == [PR]
    assert act(port, slug=slug, action="modify", notes="shorter")[0] == 200
    assert "shorter" in surfaces(cfg)[0].read_text()
    assert req(port, "GET", f"/api/review?slug={slug}&k={KEY}")[0] == 404


# ---- the command -----------------------------------------------------------------------


def test_command(site, clip, capsys):
    cfg, _ = site
    base = ["add", "voice", "--title", "Hear her", "--summary", SUMMARY, "--ask", "Is this her?"]
    assert main_review([*base, "--file", str(clip)]) == 2
    assert "what approving does" in capsys.readouterr().err
    base += ["--approve-does", "She stays."]
    assert main_review(base) == 2 and "nothing to look at" in capsys.readouterr().err
    assert main_review([*base, "--link", PR]) == 2 and "can't be GitHub" in capsys.readouterr().err
    assert main_review([*base, "--file", f"Greeting={clip}", "--technical", PR]) == 0
    assert f"{cfg.public_url}/?p=review-voice" in capsys.readouterr().out
    (item,) = review_items.open_items(cfg.status_dir)
    assert item["files"][0]["caption"] == "Greeting"

    sheet = clip.parent / "item.json"
    sheet.write_text(json.dumps({"summary": SUMMARY + " Again.", "files": [{"path": clip.name, "group": "Her", "text": "Hello."}]}))
    assert main_review(["update", "voice", "--from", str(sheet)]) == 0
    assert review_items.load(cfg.status_dir, "voice")["files"][0]["group"] == "Her"
    assert main_review(["close", "voice", "--note", "not needed"]) == 0
    capsys.readouterr()
    assert main_review(["list"]) == 0 and "nothing" in capsys.readouterr().out
    assert main_review(["update", "nope", "--title", "x"]) == 2


# ---- in a browser --------------------------------------------------------------------------


@pytest.mark.parametrize("size", [(390, 844), (1280, 900)])
def test_review_in_a_browser(site, item, size):
    sync_api = pytest.importorskip("playwright.sync_api")
    cfg, port = site
    (cfg.status_dir / "notes").mkdir()
    (cfg.status_dir / "notes" / "plan.md").write_text(
        "---\nkind: decide\ntitle: Plan\n---\n**bold** <img src=x onerror=\"window.hacked=1\"><script>window.hacked=1</script> [x](javascript:alert(1))\n")
    with sync_api.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
        except Exception as e:  # noqa: BLE001 - no browser installed
            pytest.skip(f"chromium unavailable: {e}")
        pg = browser.new_context(viewport={"width": size[0], "height": size[1]}).new_page()
        esm_sh.serve(pg)
        pg.goto(f"http://127.0.0.1:{port}/?k={KEY}", wait_until="domcontentloaded")
        pg.wait_for_selector('[data-testid="review-row-voice"]', timeout=15000)
        assert "Waiting on you (1)" in pg.inner_text('[data-tier="top"] h2')
        assert pg.locator('[data-tier="top"] a[href*="github.com"]').count() == 0
        pg.click('[data-testid="review-row-voice"]')
        pg.wait_for_selector('[data-testid="review-page"]')
        text = pg.inner_text('[data-testid="review-page"]')
        # In this order: what it is, what he decides, the thing, the answer, small print.
        order = [text.index(x) for x in (SUMMARY, "Is this her?", "Come in, <b>friend</b>!", "She sounds like this", "widgets pull request 12")]
        assert order == sorted(order)
        assert pg.locator('a[href*="github.com"]').count() == 1
        assert pg.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        for b in pg.locator(".review-btn").all():
            assert b.bounding_box()["height"] >= 44

        assert pg.evaluate("""async () => {
            const a = document.querySelector('audio');
            await a.play(); await new Promise(r => setTimeout(r, 600));
            return a.currentTime > 0.2 && a.duration > 1.9;
        }""")

        pg.click('[data-testid="review-changes"]')
        assert "Write what should change" in pg.inner_text('[role="alert"]')
        pg.fill("#review-notes", "warmer")
        pg.click('[data-testid="review-changes"]')
        pg.wait_for_selector("text=You asked for changes")
        assert "warmer" in surfaces(cfg)[0].read_text()
        assert pg.locator('[data-testid="review-approve"]').count() == 0
        pg.click(".review-back")
        pg.wait_for_selector('[data-testid="nothing-waiting"]')

        pg.goto(f"http://127.0.0.1:{port}/?p=review-plan", wait_until="domcontentloaded")
        pg.wait_for_selector(".md-page strong")
        assert pg.evaluate("window.hacked") is None
        assert pg.locator('.md-page img, .md-page script, .md-page a[href]').count() == 0
        browser.close()
