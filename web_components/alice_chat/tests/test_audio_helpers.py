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
