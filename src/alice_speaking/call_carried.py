"""A message they went on talking after: does a later one carry it?

In the console's conversation mode the browser sends ``cut`` as soon as it hears him
speak again, and what he says then goes out with the words that are still unanswered
in it. So the first message needs no answer of its own. If nothing came of it (a cough, an
"okay"), her turn has been ended all the same, and it sends the same words once more as a new
message: that one is answered, and the first needs nothing either. But that later message may
never come: he ends the conversation, the page closes, it was the baby. Then the
first one is still waiting for an answer, and nobody else will give it.
"""

from __future__ import annotations

import json
import logging
import pathlib
from typing import Optional

log = logging.getLogger(__name__)

#: So long after he was heard again the next message may still be on its way: it comes when he has finished,
#: and the browser lets one sentence run for 30 s (``CONV_MAX_UTTER_MS``). With 15 s, whoever talked longer
#: got an answer to the first half while still talking, and a second one after that (2026-12-30, three times).
STILL_TALKING_S = 45.0
#: How ``status_site.server.spoken_over_note`` begins what was said before.
_BEFORE = "you haven't answered it yet"
_AFTER = "\n\nAttachments"


def _rows(chat_log: Optional[pathlib.Path]) -> list[dict]:
    out = []
    try:
        lines = chat_log.read_text(encoding="utf-8").splitlines()[-400:] if chat_log else []
    except OSError:
        lines = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def is_carried(surface: pathlib.Path, handled_dir: pathlib.Path, chat_log: Optional[pathlib.Path], at: str) -> bool:
    """Has the message from ``at``, waiting as ``surface``, been answered, or is it part of
    a later one? Not knowing is a no: an answer too many is better than none."""
    rows = _rows(chat_log)
    if any(r.get("from") == "alice" and r.get("in_reply_to") == at for r in rows):
        return True
    his = [(r.get("at"), str(r.get("text") or "").strip(), r.get("input")) for r in rows if r.get("from") != "alice"]
    said = {text for when, text, _ in his if when == at} - {""}
    if not said:
        return False
    after = max(i for i, (when, _, _) in enumerate(his) if when == at) + 1
    if any(text in said and how == "voice" for _, text, how in his[after:]):
        return True                        # the same words again
    days = sorted((d for d in handled_dir.glob("*") if d.is_dir()), reverse=True)[:2]
    for folder in (surface.parent, *days):
        for later in folder.glob("*status-chat*.md"):
            if later.name <= surface.name:
                continue
            try:
                body = later.read_text(encoding="utf-8")
            except OSError:
                continue
            _, found, before = body.partition(_BEFORE)
            before = before.split(_AFTER, 1)[0]
            if found and any(f"\n{x}\n" in before for x in said):
                return True
    return False
