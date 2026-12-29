"""Browser test: the composer toolbar never overlaps on a phone, in any
voice-mode state, and the conversation bar's stop target is far from End.

2026-12-20 (Jason, iPhone): the red stop button sat partly under Send. Now
the row wraps instead of overlapping, Attach is an icon, Send hides while a
voice mode runs with an empty composer, stop is the big label area on the
LEFT of the "Speaking · tap to stop" bar, and End is small on the far right,
≥16 px away, its own icon and colour.

LOCAL fake backend only (``fake_backend.py``). States are set on the element
directly (no mic): idle, typing, conversation listening / speaking (+ the
toolbar stop button), table bar, fireside bar.
"""

from __future__ import annotations

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
pytest.importorskip("uvicorn")

from web_components.alice_chat.tests import fake_backend  # noqa: E402

try:
    with sync_api.sync_playwright() as _p:
        _p.chromium.launch().close()
except Exception:  # pragma: no cover
    pytest.skip("Chromium can't launch here", allow_module_level=True)

WIDTHS = (320, 375, 390, 430)
STATES = ("idle", "typing", "conv-listening", "conv-speaking", "table", "fireside")

SET_STATE = """(st) => {
  const ac = document.querySelector('#ac'); const r = ac.shadowRoot;
  const ta = r.querySelector('textarea');
  ta.value = st === 'typing' ? 'hello there' : '';
  ac._conv = null; ac._listen = null;
  ac._convBar.hidden = true; ac._tableBar.hidden = true; ac._stopBtn.hidden = true;
  if (st.startsWith('conv')) {
    ac._conv = {tm: {utt: null}}; ac._convBar.hidden = false;
    ac._paintComposerTools();
    const sp = st === 'conv-speaking';
    ac._convBar.dataset.state = sp ? 'speaking' : 'listening';
    ac._convLabelEl.textContent = sp ? 'Speaking · tap to stop' : 'Listening';
    ac._stopBtn.hidden = !sp;
  }
  if (st === 'table' || st === 'fireside') {
    ac._listen = {kind: st}; ac._tableBar.hidden = false; ac._tableBar.dataset.kind = st;
    ac._tableBar.querySelector('.table-label').textContent = st === 'table' ? 'Listening to the table' : 'Fireside · group · Person A & Person B · Listening';
    ac._tableBar.querySelector('.tb-pill').hidden = st !== 'fireside';
  }
  ac._paintComposerTools();
}"""

MEASURE = """() => {
  const r = document.querySelector('#ac').shadowRoot;
  const vis = (el) => { if (!el) return null; const b = el.getBoundingClientRect();
    const cs = getComputedStyle(el); return (b.width > 0 && b.height > 0 && cs.visibility !== 'hidden') ? b : null; };
  const row = r.querySelector('.composer-row');
  const boxes = [];
  const add = (name, el) => { const b = vis(el); if (b) boxes.push({name, l: b.left, r: b.right, t: b.top, b: b.bottom}); };
  add('attach', r.querySelector('[part=btn-attach]'));
  r.querySelectorAll('.voice-ctl > .voice-btn').forEach((el, i) => add('voice' + i + ':' + el.className, el));
  add('status', r.querySelector('.voice-status'));
  add('send', r.querySelector('.btn-primary'));
  const comp = r.querySelector('.chat-composer').getBoundingClientRect();
  const ta = r.querySelector('textarea').getBoundingClientRect();
  const main = vis(r.querySelector('.conv-main')), end = vis(r.querySelector('.conv-end'));
  const tbs = [...r.querySelectorAll('.table-bar:not([hidden]) > *')].map(e => [e.className, vis(e)]).filter(x => x[1]);
  return {boxes, ta: {l: ta.left, r: ta.right, t: ta.top, b: ta.bottom}, compR: comp.right, compL: comp.left, docW: document.documentElement.scrollWidth,
          vw: innerWidth, main: main && {l: main.left, r: main.right, w: main.width, h: main.height},
          end: end && {l: end.left, r: end.right, w: end.width},
          endColor: r.querySelector('.conv-end') && getComputedStyle(r.querySelector('.conv-end')).color,
          stopColor: main && getComputedStyle(r.querySelector('.conv-main')).color,
          tb: tbs.map(([n, b]) => ({name: n, l: b.left, r: b.right, t: b.top, b: b.bottom}))};
}"""


def _overlap(a, b):
    return a["l"] < b["r"] - 0.5 and b["l"] < a["r"] - 0.5 and a["t"] < b["b"] - 0.5 and b["t"] < a["b"] - 0.5


@pytest.fixture(scope="module")
def page():
    app = fake_backend.make_app(__import__("pathlib").Path(__import__("tempfile").mkdtemp()), seed=6)
    url, stop = fake_backend.serve(app)
    with sync_api.sync_playwright() as p:
        b = p.chromium.launch()
        ctx = b.new_context(**{**p.devices["iPhone 15 Pro"], "viewport": {"width": 390, "height": 760}})
        pg = ctx.new_page()
        pg.goto(f"{url}/?voice=1")
        pg.wait_for_function("() => document.querySelector('#ac')?._convBar")
        yield pg
        b.close()
    stop()


@pytest.mark.parametrize("width", WIDTHS)
def test_toolbar_never_overlaps(page, width):
    page.set_viewport_size({"width": width, "height": 760})
    for st in STATES:
        page.evaluate(SET_STATE, st)
        page.wait_for_timeout(30)
        m = page.evaluate(MEASURE)
        boxes = m["boxes"]
        # Typing on a phone collapses the composer to textarea + inline
        # Send (Jason 2026-12-21); every other state keeps the toolbar.
        assert len(boxes) >= (1 if st == "typing" else 3), (width, st, boxes)
        for i, a in enumerate(boxes):
            assert a["r"] <= m["compR"] + 0.5 and a["l"] >= m["compL"] - 0.5, (width, st, a)
            for bx in boxes[i + 1:]:
                assert not _overlap(a, bx), (width, st, a["name"], bx["name"])
        tb = m["tb"]
        for i, a in enumerate(tb):
            for bx in tb[i + 1:]:
                assert not _overlap(a, bx), (width, st, a["name"], bx["name"])
        assert m["docW"] <= m["vw"], (width, st, "horizontal scroll")
        if st == "fireside":        # who is here and that she listens stays readable
            (label,) = [b for b in tb if "table-label" in b["name"]]
            assert label["r"] - label["l"] >= 150 and label["b"] - label["t"] <= 60, (width, label)
        if st == "typing":
            assert [b["name"] for b in boxes] == ["send"], (width, boxes)
            (send,) = boxes
            assert send["l"] >= m["ta"]["r"] - 0.5, (width, "Send sits beside the textarea")
            assert send["t"] < m["ta"]["b"] and send["b"] > m["ta"]["t"], (width, "same row")
        if st == "conv-speaking":   # stop is the bar's label area, not a toolbar button
            assert not any("stop" in b["name"] for b in boxes)
        if st == "idle":            # nothing wraps away from Attach on a 320 px phone
            ys = {round(b["t"]) for b in boxes if b["name"] != "send"}
            assert len(ys) == 1, (width, ys)
        if st.startswith("conv"):
            main, end = m["main"], m["end"]
            assert main and end
            assert end["l"] - main["r"] >= 16, (width, st, "stop and End closer than 16px")
            assert main["l"] < end["l"] and main["w"] > 2 * end["w"], (width, st, "stop target must be the big left part")
            assert main["h"] >= 44
            if st == "conv-speaking":
                assert m["stopColor"] != m["endColor"]


@pytest.mark.parametrize("known", [False, True])
def test_fireside_waits_for_a_server_that_has_it(page, known):
    """A console from before this mode would keep the clips: no start there."""
    got = page.evaluate("""async (known) => {
      const ac = document.querySelector('#ac'), real = window.fetch; let started = null;
      const start = ac._firesideStart; ac._firesideStart = (n) => { started = n; };
      window.fetch = async () => new Response(JSON.stringify({names: ['Pat', 'Sam']}), {status: known ? 200 : 404});
      ac._voiceUrl = ac._voiceUrl || '/api/voice';
      ac._firesideSetupSheet();
      const btn = ac.shadowRoot.querySelector('[data-action="fireside-start"]');
      const before = btn.disabled;
      await new Promise(r => setTimeout(r, 50));
      const text = btn.parentNode.textContent;
      btn.click();
      window.fetch = real; ac._firesideStart = start; ac._closeMenu();
      return {before, started, told: text.includes("isn't available right now")}; }""", known)
    assert got == {"before": True, "started": ["Pat", "Sam"] if known else None, "told": not known}


def test_stop_tap_target_and_end_toast(page):
    """Tapping the label area while speaking stops playback; End shows an
    Undo toast (no blocking confirm)."""
    page.set_viewport_size({"width": 390, "height": 760})
    page.evaluate(SET_STATE, "idle")
    got = page.evaluate("""() => {
      const ac = document.querySelector('#ac'); const out = {};
      let stopped = 0; ac._convUserStop = () => { stopped += 1; };
      ac._conv = {state: 'speaking', tm: {utt: null}};
      ac._convMain.disabled = false;
      ac._convMain.click(); out.stopped = stopped;
      let undone = 0;
      ac._convShowToast('Conversation ended', () => { undone += 1; }, 4000);
      out.toast = !ac._convToast.hidden && ac._convToast.textContent.includes('Undo');
      ac.shadowRoot.querySelector('.conv-undo').click();
      out.undone = undone; out.toastAfter = ac._convToast.hidden;
      ac._conv = null;
      return out; }""")
    assert got == {"stopped": 1, "toast": True, "undone": 1, "toastAfter": True}
