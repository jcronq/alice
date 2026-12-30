"""Conversation-mode microphone mute (+ headset mute via Media Session).

Muted = no audio reaches VAD or STT (track disabled AND frames dropped),
conversation mode stays on, Alice's playback is untouched, and the
``togglemicrophone`` Media Session action (AirPods crown / stem press, where
the browser routes it) toggles the same state.

Pure helpers run in node; the component runs in Chromium with a fake mic
(``--use-fake-device-for-media-stream``) against the LOCAL fake backend
(``fake_backend.py``) — never a live console. ``ALICE_CHAT_SHOTS=<dir>``
saves muted / unmuted screenshots.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"

NODE = r"""
import * as ux from %(mod)s;
const out = {};
const calls = [];
const full = {setActionHandler: (a, h) => calls.push(["h", a, typeof h]),
              setMicrophoneActive: (v) => calls.push(["m", v])};
out.bind = ux.micSessionBind(full, () => {});
out.unbind = ux.micSessionBind(full, null);
out.active = ux.micSessionActive(full, 0);
out.calls = calls;
out.none = [ux.micSessionBind(undefined, () => {}), ux.micSessionActive(undefined, true)];
out.noActive = ux.micSessionActive({setActionHandler() {}}, true);       // Safari < 18.4 shape
const throwing = {setActionHandler() { throw new TypeError("unsupported action"); },
                  setMicrophoneActive() { throw new Error("nope"); }};
out.throws = [ux.micSessionBind(throwing, () => {}), ux.micSessionActive(throwing, true)];
out.label = ux.convLabel("muted");
console.log(JSON.stringify(out));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_media_session_helpers_feature_detect_and_never_throw():
    mod = json.dumps((SRC / "chat-helpers.js").as_uri())
    r = subprocess.run(["node", "--input-type=module", "-e", NODE % {"mod": mod}],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    o = json.loads(r.stdout)
    assert o["bind"] is True and o["unbind"] is True and o["active"] is True
    assert o["calls"] == [["h", "togglemicrophone", "function"],
                          ["h", "togglemicrophone", "object"],      # null handler = unbind
                          ["m", False]]
    assert o["none"] == [False, False]
    assert o["noActive"] is False
    assert o["throws"] == [False, False]
    assert "Muted" in o["label"]


# ── browser: the component ──

sync_api = pytest.importorskip("playwright.sync_api")
pytest.importorskip("uvicorn")

from web_components.alice_chat.tests import fake_backend  # noqa: E402

# Captures the page's togglemicrophone handler so the test can "press the
# crown", and records setMicrophoneActive calls.
INIT = """(() => {
  window.__ms = {handler: null, active: []};
  const ms = navigator.mediaSession;
  if (!ms) return;
  const orig = ms.setActionHandler.bind(ms);
  ms.setActionHandler = (a, h) => { if (a === 'togglemicrophone') window.__ms.handler = h; try { orig(a, h); } catch {} };
  ms.setMicrophoneActive = (v) => { window.__ms.active.push(v); };
})();"""

# Loud speech-shaped frames straight into the capture path, as the
# ScriptProcessor would deliver them.
FEED = """(n) => {
  const ac = document.querySelector('#ac'); const mic = ac._mic; const R = mic.rate;
  for (let k = 0; k < 40; k++) ac._onPcm(mic, new Float32Array(2048).fill(0.0003));   // room floor
  for (let k = 0; k < n; k++) {
    const f = new Float32Array(2048);
    for (let i = 0; i < f.length; i++) { const t = (k * 2048 + i) / R; let y = 0;
      for (let h = 1; h * 140 < 4000; h++) y += Math.exp(-((h * 140 - 700) ** 2) / 45000) * Math.sin(2 * Math.PI * h * 140 * t);
      f[i] = 0.3 * y; }
    ac._onPcm(mic, f);
  }
}"""


@pytest.fixture
def page():
    try:
        with sync_api.sync_playwright() as _p:
            _p.chromium.launch().close()
    except Exception:  # pragma: no cover
        pytest.skip("Chromium can't launch here")
    app = fake_backend.make_app(Path(tempfile.mkdtemp()), seed=6)
    url, stop = fake_backend.serve(app)
    with sync_api.sync_playwright() as p:
        b = p.chromium.launch(args=["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"])
        ctx = b.new_context(viewport={"width": 390, "height": 760}, permissions=["microphone"])
        ctx.add_init_script(INIT)
        pg = ctx.new_page()
        pg.goto(f"{url}/?voice=1")
        pg.wait_for_function("() => document.querySelector('#ac')?._convBar")
        # Count what would reach STT / the turn machine; no real /transcribe.
        pg.evaluate("""() => { const ac = document.querySelector('#ac');
          window.__stt = 0; window.__vad = [];
          ac._transcribe = async () => { window.__stt += 1; return {text: 'hello alice'}; };
          const d = ac._convDispatch.bind(ac);
          ac._convDispatch = (ev) => { if (ev.type.startsWith('vad_')) window.__vad.push(ev.type); return d(ev); }; }""")
        yield pg
        b.close()
    stop()


def _shot(pg, name):
    d = os.environ.get("ALICE_CHAT_SHOTS")
    if d:
        Path(d).mkdir(parents=True, exist_ok=True)
        pg.screenshot(path=str(Path(d) / f"{name}.png"))


def _state(pg):
    return pg.evaluate("""() => { const ac = document.querySelector('#ac'); const r = ac.shadowRoot;
      const b = r.querySelector('.conv-mute'); const c = ac._conv;
      return {conv: !!c, muted: !!(c && c.muted), bar: ac._convBar.dataset.state,
              pressed: b.getAttribute('aria-pressed'), btn: b.textContent.trim(),
              visible: b.getBoundingClientRect().width > 0,
              tracks: ac._mic && ac._mic.stream ? ac._mic.stream.getAudioTracks().map(t => t.enabled) : null,
              label: ac._convLabelEl.textContent, stt: window.__stt, vad: window.__vad.slice(),
              active: window.__ms.active.slice(), hasHandler: typeof window.__ms.handler === 'function'}; }""")


def _converse(pg):
    pg.evaluate("() => document.querySelector('#ac')._convStart()")
    pg.wait_for_function("() => { const ac = document.querySelector('#ac'); return ac._mic && ac._mic.stream; }")
    pg.evaluate("() => { const m = document.querySelector('#ac')._mic; m.live = true; document.querySelector('#ac')._convPaint(); }")


def test_mute_gates_capture_and_keeps_conversation(page):
    pg = page
    _converse(pg)
    s = _state(pg)
    assert s["conv"] and s["visible"] and s["pressed"] == "false" and s["btn"] == "Mute"
    assert s["hasHandler"], "togglemicrophone handler registered (Chromium has the API)"
    assert s["active"][-1] is True
    _shot(pg, "conv-unmuted")

    # Mute: track disabled, frames dropped → no VAD start, no STT.
    pg.click("#ac .conv-mute")
    s = _state(pg)
    assert s["muted"] and s["pressed"] == "true" and s["btn"] == "Unmute"
    assert s["bar"] == "muted" and "Muted" in s["label"]
    assert s["tracks"] == [False]
    assert s["active"][-1] is False
    assert s["conv"]
    pg.evaluate(FEED, 60)   # ~2.5 s of loud speech while muted
    pg.wait_for_timeout(200)
    s = _state(pg)
    assert s["vad"] == [] and s["stt"] == 0
    _shot(pg, "conv-muted")

    # Mute must not stop Alice's playback.
    stopped = pg.evaluate("""() => { const ac = document.querySelector('#ac'); let n = 0;
      const o = ac._stopSpeaking; ac._stopSpeaking = (...a) => { n += 1; return o.apply(ac, a); };
      ac._convSetMuted(false); ac._convSetMuted(true); ac._stopSpeaking = o; return n; }""")
    assert stopped == 0

    # Headset press (togglemicrophone) unmutes; speech flows again.
    pg.evaluate("() => window.__ms.handler({action: 'togglemicrophone'})")
    s = _state(pg)
    assert not s["muted"] and s["conv"] and s["tracks"] == [True] and s["active"][-1] is True
    pg.evaluate(FEED, 30)
    s = _state(pg)
    assert s["vad"] == ["vad_start"]


def test_mute_mid_utterance_sends_what_was_heard_then_stops(page):
    pg = page
    _converse(pg)
    pg.evaluate(FEED, 30)
    assert _state(pg)["vad"] == ["vad_start"]                                # an utterance is open
    pg.evaluate("() => window.__ms.handler({action: 'togglemicrophone'})")   # crown press → mute
    pg.wait_for_function("() => window.__stt >= 1")
    s = _state(pg)
    assert s["muted"] and s["vad"] == ["vad_start", "vad_end"] and s["stt"] == 1
    pg.evaluate(FEED, 60)
    pg.wait_for_timeout(200)
    assert _state(pg)["stt"] == 1


def test_ending_conversation_unbinds_headset_action(page):
    pg = page
    _converse(pg)
    pg.evaluate("() => document.querySelector('#ac')._convStop('off')")
    s = _state(pg)
    assert not s["conv"] and not s["hasHandler"] and s["active"][-1] is False
    # A new conversation starts unmuted.
    pg.evaluate("() => document.querySelector('#ac')._convStart()")
    pg.wait_for_function("() => document.querySelector('#ac')._mic?.stream")
    s = _state(pg)
    assert s["conv"] and not s["muted"] and s["tracks"] == [True] and s["hasHandler"]
    pg.evaluate("() => document.querySelector('#ac')._convStop('off')")
