"""Pure helpers behind "⚡ Send now" on a queued bubble and the touch
composer's typing collapse (``src/chat-helpers.js``), run under node."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

SCRIPT = r"""
import * as ux from %(mod)s;
const q = {from: "jason", queued: true, at: "2026-12-21T15:09:30Z", text: "bible"};
const out = {
  can: ux.canSendNow(q, "/api/chat/send-now"),
  noUrl: ux.canSendNow(q, ""),
  notQueued: ux.canSendNow({...q, queued: false}, "/u"),
  alice: ux.canSendNow({...q, from: "alice"}, "/u"),
  pending: ux.canSendNow({...q, _pending: true}, "/u"),
  attach: ux.canSendNow({...q, attachments: [{name: "a.png"}]}, "/u"),
  nullRow: ux.canSendNow(null, "/u"),
  o202: ux.sendNowOutcome(202, {}),
  o200: ux.sendNowOutcome(200, {}),
  o409: ux.sendNowOutcome(409, {}),
  oDelivered: ux.sendNowOutcome(400, {delivered: true}),
  o500: ux.sendNowOutcome(500, {detail: "boom"}),
  oNet: ux.sendNowOutcome(0, {}),
  vIdle: ux.sendNowView(undefined),
  vSending: ux.sendNowView("sending"),
  vReq: ux.sendNowView("requested"),
  vErr: ux.sendNowView("error"),
  tFocusTouch: ux.composerTyping({touch: true, focused: true}),
  tTextTouch: ux.composerTyping({touch: true, hasText: true}),
  tBlurEmpty: ux.composerTyping({touch: true}),
  tDesktop: ux.composerTyping({touch: false, focused: true, hasText: true}),
  tVoice: ux.composerTyping({touch: true, focused: true, voiceActive: true}),
  tDefault: ux.composerTyping(),
};
console.log(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def r(tmp_path_factory):
    script = tmp_path_factory.mktemp("node") / "t.mjs"
    script.write_text(SCRIPT % {"mod": json.dumps((SRC / "chat-helpers.js").as_uri())})
    proc = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_can_send_now_only_jasons_queued_text_rows(r):
    assert r["can"] is True
    for k in ("noUrl", "notQueued", "alice", "pending", "attach", "nullRow"):
        assert r[k] is False, k


def test_send_now_outcome(r):
    assert r["o202"]["state"] == "requested" and r["o200"]["state"] == "requested"
    assert r["o409"]["state"] == "delivered" and r["oDelivered"]["state"] == "delivered"
    assert r["o500"] == {"state": "error", "note": "Couldn't send now (boom)."}
    assert r["oNet"]["state"] == "error" and "network error" in r["oNet"]["note"]


def test_send_now_view(r):
    assert r["vIdle"] == {"tag": "Queued · waiting for current step", "btn": "⚡ Send now", "disabled": False}
    assert r["vErr"]["disabled"] is False  # retry allowed
    assert r["vSending"]["disabled"] is True
    assert r["vReq"]["disabled"] is True and "next step" in r["vReq"]["tag"]


def test_composer_typing_collapse_rule(r):
    assert r["tFocusTouch"] is True
    assert r["tTextTouch"] is True        # keyboard down, text kept: stays compact
    assert r["tBlurEmpty"] is False       # blur with an empty box: everything back
    assert r["tDesktop"] is False         # fine pointer: toolbar never hides
    assert r["tVoice"] is False           # voice mode / recording owns the composer
    assert r["tDefault"] is False
