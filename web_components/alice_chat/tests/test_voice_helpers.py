"""Voice-mode pure helpers in ``src/chat-helpers.js`` (run under node)."""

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
const out = {};
out.tap = ux.pttReleaseAction(120);
out.hold = ux.pttReleaseAction(900);
out.edge = ux.pttReleaseAction(ux.PTT_HOLD_MS);
out.mimeChrome = ux.pickRecorderMime(t => t.startsWith("audio/webm"));
out.mimeSafari = ux.pickRecorderMime(t => t === "audio/mp4");
out.mimeNone = ux.pickRecorderMime(() => false);
out.mimeNoFn = ux.pickRecorderMime(undefined);
out.ext = ["audio/mp4", "audio/webm;codecs=opus", "audio/ogg", "", "audio/wav"].map(ux.audioFileExt);
out.insecure = ux.micUnavailableReason({secure: false, hasGetUserMedia: true, hasRecorder: true});
out.noRec = ux.micUnavailableReason({secure: true, hasGetUserMedia: true, hasRecorder: false});
out.ok = ux.micUnavailableReason({secure: true, hasGetUserMedia: true, hasRecorder: true});
const sent = Date.parse("2026-12-19T20:00:00Z") / 1000;
const row = (o) => ({from: "alice", text: "hi", at: "2026-12-19T20:00:05Z", id: "r1", ...o});
const base = {speakOn: true, voiceSentAt: sent, spoken: new Set()};
out.speak = ux.shouldSpeakRow(row({}), base);
out.speakNumericAt = ux.shouldSpeakRow(row({at: sent + 3}), base);
out.off = ux.shouldSpeakRow(row({}), {...base, speakOn: false});
out.typed = ux.shouldSpeakRow(row({}), {...base, voiceSentAt: 0});
out.jason = ux.shouldSpeakRow(row({from: "jason"}), base);
out.old = ux.shouldSpeakRow(row({at: "2026-12-19T19:00:00Z"}), base);
out.skew = ux.shouldSpeakRow(row({at: "2026-12-19T19:59:55Z"}), base);
out.empty = ux.shouldSpeakRow(row({text: "  "}), base);
out.repeat = ux.shouldSpeakRow(row({}), {...base, spoken: new Set([ux.spokenKey(row({}))])});
console.log(JSON.stringify(out));
"""


def _run() -> dict:
    mod = json.dumps((SRC / "chat-helpers.js").as_uri())
    r = subprocess.run(["node", "--input-type=module", "-e", SCRIPT % {"mod": mod}],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_voice_helpers():
    o = _run()
    assert (o["tap"], o["hold"], o["edge"]) == ("latch", "send", "send")
    assert o["mimeChrome"] == "audio/webm;codecs=opus"
    assert o["mimeSafari"] == "audio/mp4"
    assert o["mimeNone"] == "" and o["mimeNoFn"] == ""
    assert o["ext"] == [".m4a", ".webm", ".ogg", ".webm", ".wav"]
    assert "https" in o["insecure"] and o["noRec"] and o["ok"] == ""
    assert o["speak"] and o["speakNumericAt"] and o["skew"]
    for k in ("off", "typed", "jason", "old", "empty", "repeat"):
        assert o[k] is False, k
