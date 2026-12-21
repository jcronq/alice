"""Pure helpers in ``src/lightbox.js`` (media viewer + app-window guard), under node."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

SCRIPT = r"""
import * as lb from %(mod)s;
const out = {};
const mm = (hit) => (q) => ({matches: hit.includes(q)});

// Standalone detection: iOS navigator.standalone, display-mode media queries.
out.iosStandalone = lb.isStandaloneDisplay({navigator: {standalone: true}, matchMedia: mm([])});
out.mqStandalone = lb.isStandaloneDisplay({navigator: {}, matchMedia: mm(["(display-mode: standalone)"])});
out.mqFullscreen = lb.isStandaloneDisplay({navigator: {}, matchMedia: mm(["(display-mode: fullscreen)"])});
out.browserTab = lb.isStandaloneDisplay({navigator: {standalone: false}, matchMedia: mm(["(display-mode: browser)"])});
out.noWin = lb.isStandaloneDisplay(null);
out.throws = lb.isStandaloneDisplay({navigator: {}, matchMedia: () => { throw new Error("x"); }});

// Which links would replace the app document.
out.dl = lb.linkReplacesWindow({href: "/api/chat/attachments/x.png?download=1", target: null});
out.self = lb.linkReplacesWindow({href: "/x.pdf", target: "_self"});
out.top = lb.linkReplacesWindow({href: "/x.pdf", target: "_TOP"});
out.blank = lb.linkReplacesWindow({href: "/x.pdf", target: "_blank"});
out.hash = lb.linkReplacesWindow({href: "#frag", target: ""});
out.empty = lb.linkReplacesWindow({href: "", target: ""});
out.mailto = lb.linkReplacesWindow({href: "mailto:a@b.c", target: ""});
out.tel = lb.linkReplacesWindow({href: "tel:+1555", target: ""});
out.js = lb.linkReplacesWindow({href: "javascript:void 0", target: ""});
out.blob = lb.linkReplacesWindow({href: "blob:https://x/1", target: ""});

// Axis lock: small moves stay undecided; then the dominant axis wins.
out.axisNone = lb.gestureAxis(4, 5);
out.axisX = lb.gestureAxis(-40, 12);
out.axisY = lb.gestureAxis(8, -40);

// Paging: far enough or a flick; never past the ends.
out.pageNext = lb.pageAfterSwipe(-120, 400, 390, 1, 4);
out.pagePrev = lb.pageAfterSwipe(120, 400, 390, 1, 4);
out.pageShort = lb.pageAfterSwipe(-40, 400, 390, 1, 4);
out.pageFlick = lb.pageAfterSwipe(-40, 60, 390, 1, 4);
out.pageEnd = lb.pageAfterSwipe(-200, 300, 390, 3, 4);
out.pageStart = lb.pageAfterSwipe(200, 300, 390, 0, 4);

// Swipe UP closes; down never does.
out.closeUp = lb.closesAfterSwipe(-120, 400);
out.closeUpFlick = lb.closesAfterSwipe(-40, 50);
out.closeShort = lb.closesAfterSwipe(-30, 400);
out.closeDown = lb.closesAfterSwipe(300, 100);

out.resistStart = lb.edgeResist(100, 0, 3);
out.resistEnd = lb.edgeResist(-100, 2, 3);
out.resistMid = lb.edgeResist(-100, 1, 3);

out.pinchIn = lb.pinchScale(1, 100, 200);
out.pinchMax = lb.pinchScale(2, 100, 1000);
out.pinchMin = lb.pinchScale(1, 200, 50);
out.pinchZero = lb.pinchScale(1.5, 0, 100);

out.panFree = lb.clampPan(500, 300, 1, 390);
out.panZoomed = lb.clampPan(500, 300, 3, 390);
out.panZoomedNeg = lb.clampPan(-500, 300, 3, 390);
out.panInside = lb.clampPan(100, 300, 3, 390);

// Download → share sheet: phones / the installed app with Web Share only.
const fn = () => {};
const shareNav = {share: fn, canShare: fn};
const touch = "(hover: none) and (pointer: coarse)";
out.sharePhone = lb.prefersShareSave({navigator: shareNav, matchMedia: mm([touch])});
out.shareApp = lb.prefersShareSave({navigator: {...shareNav, standalone: true}, matchMedia: mm([])});
out.shareDesktop = lb.prefersShareSave({navigator: shareNav, matchMedia: mm([])});
out.shareNoCanShare = lb.prefersShareSave({navigator: {share: fn, standalone: true}, matchMedia: mm([touch])});
out.shareNoApi = lb.prefersShareSave({navigator: {standalone: true}, matchMedia: mm([touch])});
out.shareNoWin = lb.prefersShareSave(null);
out.cancelAbort = lb.shareWasCancelled({name: "AbortError"});
out.cancelNotAllowed = lb.shareWasCancelled({name: "NotAllowedError"});
out.cancelNone = lb.shareWasCancelled(null);

// Bytes fetch: too big (known size) never fetches; failed fetch → null.
let fetched = 0;
const fwin = {navigator: {canShare: () => true}, File,
  fetch: () => { fetched += 1; return Promise.reject(new Error("net")); }};
out.bigNull = await lb.shareFileFor(fwin, "/big.mov", "big.mov", {bytes: lb.SHARE_MAX_BYTES + 1});
out.bigFetched = fetched;
out.failNull = await lb.shareFileFor(fwin, "/x.png", "x.png");
out.okFile = await lb.shareFileFor({navigator: {canShare: () => true}, File,
  fetch: async () => new Response(new Blob([new Uint8Array([1, 2, 3])], {type: "image/png"}))},
  "/ok.png", "ok.png").then((f) => f && {name: f.name, type: f.type, size: f.size});

process.stdout.write(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def r():
    mod = json.dumps((SRC / "lightbox.js").as_uri())
    p = subprocess.run(["node", "--input-type=module", "-e", SCRIPT % {"mod": mod}],
                       capture_output=True, text=True, timeout=30)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)


def test_standalone_detection(r):
    assert r["iosStandalone"] and r["mqStandalone"] and r["mqFullscreen"]
    assert not r["browserTab"] and not r["noWin"] and not r["throws"]


def test_links_that_replace_the_app_window(r):
    assert r["dl"] and r["self"] and r["top"] and r["blob"]
    assert not any(r[k] for k in ("blank", "hash", "empty", "mailto", "tel", "js"))


def test_axis_lock(r):
    assert r["axisNone"] is None and r["axisX"] == "x" and r["axisY"] == "y"


def test_paging(r):
    assert (r["pageNext"], r["pagePrev"], r["pageShort"], r["pageFlick"]) == (2, 0, 1, 2)
    assert r["pageEnd"] == 3 and r["pageStart"] == 0


def test_swipe_up_closes_down_does_not(r):
    assert r["closeUp"] and r["closeUpFlick"]
    assert not r["closeShort"] and not r["closeDown"]


def test_edge_resistance(r):
    assert r["resistStart"] == pytest.approx(30) and r["resistEnd"] == pytest.approx(-30)
    assert r["resistMid"] == -100


def test_pinch_and_pan(r):
    assert r["pinchIn"] == 2 and r["pinchMax"] == 4 and r["pinchMin"] == 1 and r["pinchZero"] == 1.5
    assert r["panFree"] == 0
    assert r["panZoomed"] == pytest.approx(255) and r["panZoomedNeg"] == pytest.approx(-255)
    assert r["panInside"] == 100


def test_share_save_only_on_phones_and_the_app(r):
    assert r["sharePhone"] and r["shareApp"]
    assert not any(r[k] for k in ("shareDesktop", "shareNoCanShare", "shareNoApi", "shareNoWin"))
    assert r["cancelAbort"] and not r["cancelNotAllowed"] and not r["cancelNone"]


def test_share_file_fetch(r):
    assert r["bigNull"] is None and r["bigFetched"] == 0
    assert r["failNull"] is None
    assert r["okFile"] == {"name": "ok.png", "type": "image/png", "size": 3}
