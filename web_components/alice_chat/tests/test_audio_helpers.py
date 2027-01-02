"""``isAudioAttachment`` / ``ACCEPT`` in ``src/chat-helpers.js`` (node):
which attachments get the inline <audio> player."""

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
const a = (name, content_type) => ux.isAudioAttachment({name, content_type});
const out = {
  wav: a("memo.wav", "audio/wav"), mp3: a("song.mp3", "audio/mpeg"),
  m4a: a("Voice Memo.m4a", "audio/x-m4a"), ogg: a("clip.ogg", "audio/ogg"),
  params: a("x.ogg", "audio/ogg; codecs=opus"),
  byExt: a("memo.m4a", ""), octet: a("memo.mp3", "application/octet-stream"),
  file: ux.isAudioAttachment({name: "memo.wav", type: "audio/wav"}),
  video: a("clip.mp4", "video/mp4"), webm: a("clip.webm", ""),
  png: a("x.png", "image/png"), pdfNamedMp3: a("trick.mp3", "application/pdf"),
  none: ux.isAudioAttachment(null),
  videoStillVideo: ux.isVideoAttachment({name: "clip.webm"}),
  accept: ux.ACCEPT,
};
console.log(JSON.stringify(out));
"""


def test_audio_attachment_detection(tmp_path):
    js = tmp_path / "t.mjs"
    js.write_text(SCRIPT % {"mod": json.dumps((SRC / "chat-helpers.js").as_uri())})
    out = json.loads(subprocess.run(["node", str(js)], capture_output=True, text=True,
                                    check=True, timeout=30).stdout)
    for k in ("wav", "mp3", "m4a", "ogg", "params", "byExt", "octet", "file"):
        assert out[k] is True, k
    for k in ("video", "webm", "png", "pdfNamedMp3", "none"):
        assert out[k] is False, k
    assert out["videoStillVideo"] is True
    for tok in ("audio/*", ".m4a", ".mp3", ".wav", ".ogg"):
        assert tok in out["accept"].split(",")


SPEAKER_SCRIPT = r"""
import * as ux from %(mod)s;
console.log(JSON.stringify({
  katie: ux.speakerLabel("katie"), unknown: ux.speakerLabel("unknown"),
  short: ux.speakerLabel("short"), none: ux.speakerLabel(undefined),
  tapUnknown: ux.convNeedsTap({speaker: "unknown"}), tapShort: ux.convNeedsTap({speaker: "short"}),
  tapKnown: ux.convNeedsTap({speaker: "katie"}), tapOff: ux.convNeedsTap(null),
  multi: ux.speakerLabel("multiple"),
  note: [undefined, true, "said Tue Dec 30, 14:05"].map(ux.noteLabel),
  call: [null, "short", "katie", "unknown", "probably:katie"].map(s => ux.speakerLabel(s, "Jason").text),
  tapMultiKnown: ux.convNeedsTap({speaker: "multiple", all_known: true}),
  tapMultiStranger: ux.convNeedsTap({speaker: "multiple", all_known: false}),
}));
"""


def test_speaker_chip_and_conversation_hold(tmp_path):
    js = tmp_path / "s.mjs"
    js.write_text(SPEAKER_SCRIPT % {"mod": json.dumps((SRC / "chat-helpers.js").as_uri())})
    out = json.loads(subprocess.run(["node", str(js)], capture_output=True, text=True,
                                    check=True, timeout=30).stdout)
    assert out["katie"] == {"text": "Katie (voice)", "kind": "known"}
    assert out["note"] == ["", "note · ", "note, said Tue Dec 30, 14:05 · "]
    assert out["unknown"]["text"] == "unrecognized voice"
    assert out["short"]["kind"] == "short"
    assert out["none"] == {"text": "voice", "kind": ""}
    assert out["call"] == ["somebody on Jason's phone"] * 2 + [
        "Katie (voice)", "unrecognized voice", "low confidence: Katie (voice)"]
    assert out["tapUnknown"] and out["tapShort"]
    assert not out["tapKnown"] and not out["tapOff"]
    assert out["multi"] == {"text": "several voices (voice)", "kind": "multiple"}
    assert not out["tapMultiKnown"] and out["tapMultiStranger"]
