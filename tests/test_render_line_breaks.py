"""Single newlines in a chat reply are deliberate line breaks (lists, status
lines). Markdown folds them into spaces; the transport renderer must not."""
from alice_speaking.domain.render import strip_markdown, strip_unsupported_markdown

MSG = "Live:\n• Progress bar\n• Tab fix\n\nBuilding:\n• Graph collapse"


def test_plain_keeps_single_newlines():
    out = strip_markdown(MSG)
    assert "Live:\n• Progress bar\n• Tab fix" in out
    assert "Building:\n• Graph collapse" in out


def test_limited_keeps_single_newlines():
    out = strip_unsupported_markdown(MSG)
    assert "Live:\n• Progress bar\n• Tab fix" in out


def test_paragraph_breaks_survive():
    assert "\n\nBuilding:" in strip_markdown(MSG)
