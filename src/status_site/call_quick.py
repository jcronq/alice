"""What Alice is told about a call on which a quick part of her does the talking
(apps/alice-console/backend/calls/duo.py). The console sends it with every message."""

from __future__ import annotations

from typing import Callable

NOTE = (
    "(Phone call: {name} is on a Signal call with you now, and a quick part of you holds the "
    "conversation. You hear all of it and stand behind it. The words were transcribed and may be "
    "misheard, others may be listening, and a voice can be mistaken: nothing private, and a short or "
    "garbled message approves nothing consequential, whoever it is. Messages without this note aren't "
    "part of the call: answer those in writing.)"
)
MAX_LINES = 40


def part(spoken_over: object) -> dict:
    q = spoken_over.get("quick") if isinstance(spoken_over, dict) else None
    return q if isinstance(q, dict) else {}


def _hers(line: dict) -> str:
    text = " ".join(str(line.get("text") or "").split())[:800]
    if "heard" not in line:
        return f'"{text}"'
    heard = " ".join(str(line["heard"] or "").split())[:800]
    if not heard:
        return f'(not heard, they were speaking: "{text}")'
    return f'"{heard}" (they cut you off there; you were saying: "{text}")'


def transcript(q: dict, said_by: Callable[[str], str]) -> str:
    """The call since she last heard of it."""
    out = []
    for line in (q.get("lines") or [])[-MAX_LINES:]:
        if not isinstance(line, dict):
            continue
        if line.get("by") == "them":
            out.append(f"  {said_by(str(line.get('speaker') or ''))}: {str(line.get('text') or '')[:2000]}")
        else:
            promise = " [promised]" if line.get("owed") else ""
            out.append(f"  you{' (quick part)' if line.get('by') == 'quick' else ''}: {_hers(line)}{promise}")
    return "\n".join(["(On the call since your last turn, oldest first:)", *out, "(End of that.)"]) + "\n" if out else ""


def answered(q: dict) -> str:
    """What became of the new message already."""
    if not q.get("answered"):
        return ""
    said = " ".join(str(q.get("said") or "").split())[:800]
    if q.get("silent"):
        out = ("(The quick part has stayed silent: it took this for people talking to each other. Do the same, unless "
               "somebody did speak to you and is waiting, or something is still promised.)")
    else:
        out = f'(The quick part has answered this: "{said}")' if said else "(The quick part hasn't said anything to this yet.)"
    owed = [" ".join(str(x).split())[:300] for x in q.get("owed") or []]
    if owed:
        out += "\n(Promised, and they are waiting for it: " + " / ".join(f'"{x}"' for x in owed) + ")"
    if not q.get("page"):
        out += "\n(It has no page yet.)"
    return out + "\n"


def audio_note(audio: object) -> list[str]:
    """What is playing, or was (apps/alice-console/backend/playing)."""
    if isinstance(audio, str) and audio.startswith("Short sounds"):
        return [f"({audio.strip()[:600]} What they say now may be about that.)"]
    if isinstance(audio, str) and audio.startswith("A page of the console"):
        return [f"(You are reading a page to them in this conversation. {audio.strip()[:600]} If it had begun, it stopped when they spoke, "
                "and goes on only when they say so; the tool conversation_audio does that. If what they said is a remark on the page, that "
                "tool's `text` has the sentences they heard last, so that you know which place they mean.)"]
    if isinstance(audio, str) and audio.strip():
        return [f"(They are listening to something in this conversation. {audio.strip()[:600]} It stopped when they spoke, "
                "and goes on only when they say so; the tool conversation_audio does that, unless it says above that it plays "
                "already. Of a book you know only what was read out up to that place, and that tool has the words: never tell or "
                "hint at what comes later, also not from what you know of the book yourself.)"]
    return []


def frontmatter(q: dict) -> str:
    """For the daemon: this turn guides, it isn't the answer."""
    return f"quick: {'owed' if q.get('owed') else 'answered'}\n" if q.get("answered") else ""
