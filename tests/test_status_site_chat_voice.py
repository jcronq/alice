"""Status-site chat: voice-originated messages (``input: "voice"``) are
stored with the marker and Speaking's surface says the text is a speech
transcript that may be misheard."""
from __future__ import annotations

import pytest

from status_site import server
from status_site.sources import chat_shim


@pytest.fixture
def cfg(tmp_path):
    status = tmp_path / "status"
    (status / "threads").mkdir(parents=True)
    (status / "index.md").write_text("# Overview\n")
    (status / "pages.json").write_text('[{"slug":"index","title":"Overview"}]')
    return server.Config(
        status_dir=status, surface_dir=tmp_path / "surface", upload_dir=tmp_path / "uploads",
        key="k", port=0, host="127.0.0.1",
        upload_dir_alias="/home/alice/alice-mind/inner/status-uploads", max_upload=1024 * 1024,
    )


def test_handle_chat_stores_marker_and_warns_speaking(cfg):
    server.handle_chat(cfg, {"key": "k", "text": "all in all in", "input": "voice"})
    server.handle_chat(cfg, {"key": "k", "text": "typed one"})
    rows = server.read_chat(cfg)
    assert rows[-2]["input"] == "voice" and "input" not in rows[-1]
    docs = sorted(p.read_text() for p in cfg.surface_dir.glob("*status-chat*.md"))
    voice_doc = next(d for d in docs if "all in all in" in d.split("Recent chat")[0])
    typed_doc = next(d for d in docs if "typed one" in d.split("Recent chat")[0])
    assert "input: voice" in voice_doc and server.CHAT_VOICE_NOTE in voice_doc
    assert server.CHAT_VOICE_NOTE not in typed_doc


def test_the_voice_mode_reaches_speaking_or_the_message_is_refused(cfg):
    """Speaking keeps private notes out of a talk with others there: the mode
    is never dropped on the way."""
    server.handle_chat(cfg, {"key": "k", "text": "over tea", "voice_mode": "fireside"})
    [doc] = [p.read_text() for p in cfg.surface_dir.glob("*status-chat*.md")]
    assert "\nvoice_mode: fireside\n" in doc.split("\n---", 1)[0] + "\n"
    with pytest.raises(server.ReplyError) as refused:
        server.handle_chat(cfg, {"key": "k", "text": "over tea", "voice_mode": "unheardof"})
    assert refused.value.code == 400 and len(server.read_chat(cfg)) == 1


@pytest.mark.parametrize("thread", [None, "katie"])
def test_a_voice_note_waits_for_no_answer(cfg, thread):
    """Left by holding the circle in the phone app. The app's own "Note: " is for a console that doesn't know notes."""
    to = {"key": "k", "input": "voice", "note": True, "speaker": "jason", **({"thread": thread} if thread else {})}
    server.handle_chat(cfg, {**to, "text": "Note: Order the paint."})
    server.handle_chat(cfg, {**to, "text": "Note (said Tue Dec 30, 14:05): Tomorrow is fine."})
    now, late = server.read_chat(cfg, thread=thread)
    assert (now["text"], now["note"], now["speaker"]) == ("Order the paint.", True, "jason")
    assert (late["text"], late["note"]) == ("Tomorrow is fine.", "said Tue Dec 30, 14:05")
    docs = [p.read_text() for p in cfg.surface_dir.glob("*status-chat*.md")]
    for doc in docs:
        assert "\nreply_expected: false\n" in doc and "\ninput: voice\n" in doc and "Voice note:" in doc
        assert server.CHAT_VOICE_NOTE not in doc and "Note: " not in doc and "identified by voice" in doc
    assert sum("let go (said Tue Dec 30, 14:05). " in d for d in docs) == 1


def test_only_a_note_is_a_note(cfg):
    for d in ({"text": "Note: mine"}, {"text": "Note: mine", "note": True}, {"text": "Note: mine", "input": "voice"},
              {"text": "Note: mine", "input": "voice", "note": "yes"}):
        server.handle_chat(cfg, {"key": "k", **d})
        assert server.read_chat(cfg)[-1]["text"] == "Note: mine" and "note" not in server.read_chat(cfg)[-1]
    assert all("\nreply_expected: true\n" in p.read_text() for p in cfg.surface_dir.glob("*status-chat*.md"))
    with pytest.raises(server.ReplyError):
        server.handle_chat(cfg, {"key": "k", "text": "", "input": "voice", "note": True})


def test_render_chat_surface_voice_note(tmp_path, monkeypatch):
    class C:
        page_url = staticmethod(lambda page="": f"http://x/?p={page}")
    doc = server.render_chat_surface(C(), text="yes", prior=[], voice=True)
    assert "input: voice" in doc
    assert server.CHAT_VOICE_NOTE + "\nyes" in doc
    typed = server.render_chat_surface(C(), text="yes", prior=[])
    assert "input: voice" not in typed and server.CHAT_VOICE_NOTE not in typed


def test_shim_passes_only_voice_marker():
    assert chat_shim.translate_send_body({"text": "a", "input": "voice"})["input"] == "voice"
    assert "input" not in chat_shim.translate_send_body({"text": "a", "input": "other"})
    assert "input" not in chat_shim.translate_send_body({"text": "a"})


def test_console_and_status_site_share_the_note():
    import importlib
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps" / "alice-console"))
    try:
        main = importlib.import_module("backend.main")
    except ImportError as e:
        pytest.skip(f"alice-console deps missing: {e}")
    assert main.CHAT_VOICE_NOTE == server.CHAT_VOICE_NOTE
    assert main.CHAT_NOTE_NOTE == server.CHAT_NOTE_NOTE
    for text in ("Note: a", "Note (part 1 of 2): a", "Note (a(b)): a", "note: a", "Notes: a", ""):
        assert main.chat_note(text) == server.chat_note(text)
