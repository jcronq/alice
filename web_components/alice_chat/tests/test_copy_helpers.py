"""Copy (message menu): ``copyTextOf`` turns a rendered bubble body into the
plain text he sees — no markdown syntax, no HTML, no attachment chrome —
and ``copyToClipboard`` picks the API or the synchronous textarea fallback.
Run under node against plain-object DOM stand-ins."""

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
// Minimal DOM stand-ins: h(tag, className, ...children); strings are text nodes.
const h = (tag, cls, ...kids) => ({nodeType: 1, nodeName: tag.toUpperCase(), className: cls || "",
  childNodes: kids.map(k => typeof k === "string" ? {nodeType: 3, nodeValue: k} : k)});
const out = {};

// marked-style output: paragraphs, inline formatting, a list, a code block.
out.md = ux.copyTextOf(h("div", "body",
  h("p", "", "Here is the ", h("strong", "", "wifi"), " password:"), "\n",
  h("p", "", h("code", "", "hunter2!"), "\n"), "\n",
  h("ul", "", "\n", h("li", "", "one"), "\n", h("li", "", "two ", h("em", "", "items")), "\n"), "\n",
  h("pre", "", h("code", "", "def f():\n    return 1\n")), "\n",
  h("p", "", "line one", h("br", ""), "\nline two"),
));

// Chrome is skipped: attachments, buttons, images, reply quote, timestamp.
out.chrome = ux.copyTextOf(h("div", "chat-bubble alice",
  h("div", "reply-quote", h("b", "", "↩ Jason"), " “quoted”"),
  h("div", "body", h("p", "", "Just the text")),
  h("span", "ts", h("time", "", "9:41 PM")),
  h("button", "msg-actions-btn", "⋯"),
  h("div", "bubble-attachments", h("a", "attachment-link", h("img", "attachment")),
    h("div", "attachment-chip bubble-attachment-chip", "photo.jpg · 2 MB")),
));

// Tables: cells tab-separated, rows on their own lines.
out.table = ux.copyTextOf(h("div", "body", h("table", "",
  h("thead", "", h("tr", "", h("th", "", "Lift"), h("th", "", "Weight"))),
  h("tbody", "", h("tr", "", h("td", "", "Bench"), h("td", "", "105")),
                 h("tr", "", h("td", "", "Squat"), h("td", "", "135"))))));

// Whitespace hygiene: nbsp, zero-width, runs of blank lines.
out.ws = ux.cleanCopyText("\n\na\u00a0b\u200b  \n\n\n\nc  \n");
out.indent = ux.cleanCopyText("\n    x = 1\n");
out.empty = ux.copyTextOf(h("div", "body"));

// Clipboard routing.
const calls = [];
const fakeDoc = () => {
  const ta = {value: "", setAttribute() {}, style: {}, focus() {}, select() {}, setSelectionRange() {},
              remove() { calls.push("remove"); }};
  return {body: {appendChild(x) { calls.push("append:" + x.value); }}, activeElement: null,
          createElement() { return ta; },
          execCommand(c) { calls.push("exec:" + c); return true; }};
};
const secure = {isSecureContext: true, document: fakeDoc(),
                navigator: {clipboard: {writeText: (s) => { calls.push("api:" + s); return Promise.resolve(); }}}};
const insecure = {isSecureContext: false, document: fakeDoc(), navigator: {}};
const rejecting = {isSecureContext: true, document: fakeDoc(),
                   navigator: {clipboard: {writeText: () => Promise.reject(new Error("denied"))}}};
out.secure = await ux.copyToClipboard("pw1", secure);
out.secureCalls = calls.splice(0);
// The fallback must run synchronously (inside the tap): calls are recorded
// before the promise is awaited.
const p = ux.copyToClipboard("pw2", insecure);
out.insecureSync = calls.slice();
out.insecure = await p;
calls.splice(0);
out.rejected = await ux.copyToClipboard("pw3", rejecting);
out.rejectedCalls = calls.splice(0);
out.noDoc = await ux.copyToClipboard("x", {isSecureContext: false, navigator: {}});
console.log(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def result(tmp_path_factory):
    script = tmp_path_factory.mktemp("copy") / "t.mjs"
    script.write_text(SCRIPT % {"mod": json.dumps((SRC / "chat-helpers.js").as_uri())})
    r = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_rendered_markdown_to_plain_text(result):
    assert result["md"] == (
        "Here is the wifi password:\n\n"
        "hunter2!\n\n"
        "one\ntwo items\n\n"
        "def f():\n    return 1\n\n"
        "line one\nline two"
    )


def test_attachment_and_bubble_chrome_skipped(result):
    assert result["chrome"] == "Just the text"


def test_table_cells_tab_separated(result):
    assert result["table"] == "Lift\tWeight\nBench\t105\nSquat\t135"


def test_whitespace_cleanup(result):
    assert result["ws"] == "a b\n\nc"
    assert result["indent"] == "    x = 1"      # leading code indentation kept
    assert result["empty"] == ""


def test_clipboard_api_in_secure_context(result):
    assert result["secure"] is True
    assert result["secureCalls"] == ["api:pw1"]


def test_textarea_fallback_is_synchronous_when_insecure(result):
    assert result["insecureSync"] == ["append:pw2", "exec:copy", "remove"]
    assert result["insecure"] is True


def test_rejected_api_falls_back(result):
    assert result["rejected"] is True
    assert result["rejectedCalls"] == ["append:pw3", "exec:copy", "remove"]
    assert result["noDoc"] is False
