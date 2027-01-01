"""Services → Signal: does it work, from end to end, and if not, what does that mean for the owner?

The daemon writes what it sees into ``signal-health.json`` beside its logs (``src/alice_speaking/signal_health.py``);
here it becomes a colour and one plain sentence, and the same for each of the three parts: receiving, sending,
answering. Silence is never a fault: nobody may have written. ``{at}`` in a sentence stands for the time in ``at``,
which the browser writes in its own time zone.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

FILE_NAME = "signal-health.json"
GREEN, YELLOW, RED, UNKNOWN = "green", "yellow", "red", "unknown"
_RANK = {GREEN: 0, UNKNOWN: 1, YELLOW: 2, RED: 3}

#: The daemon writes every 30 s. A reload takes up to a few minutes if a turn is still running.
SILENT_S = 150.0
RESTART_S = 420.0
READER_S = 120.0
#: Short interruptions are everyday life.
GRACE_S = 90.0
LONG_S = 300.0

#: Same words as ``core.turn_failure.WORDS`` (a test compares them): this app may stand on another host.
WHY = {
    "safety": "a safety filter of the AI model stopped my answer",
    "limit": "the usage limit of the AI model is reached",
    "login": "my sign-in for the AI model isn't accepted any more",
    "timeout": "it took too long and was stopped",
    "restarting": "I was restarting",
    "unreachable": "the AI model can't be reached right now",
    "too_long": "our conversation has become too long for the AI model",
    "refused": "the AI model didn't accept the request",
    "not_sent": "Signal didn't take my message",
    "no_answer": "I came to the end without an answer",
    "other": "something went wrong on my side",
}
SENDING = {
    "rate": "Signal holds my messages back because there were too many",
    "captcha": "Signal wants proof that I'm no robot (a captcha)",
    "identity": "somebody has a new phone or safety number, and I haven't confirmed it",
    "not_on_signal": "somebody I wrote to isn't on Signal",
    "account": "Signal doesn't accept my number any more",
    "no_line": "Signal couldn't be reached",
    "other": "Signal didn't take the message",
}
#: They concern one person, not all of my messages.
_ONE_PERSON = {"identity", "not_on_signal"}


def _part(state: str, line: str, at: float | None = None, good: float | None = None) -> dict[str, Any]:
    return {"state": state, "line": line, "at": at, "last_good": good}


def _aged(since: float, now: float) -> str:
    return RED if now - since > LONG_S else YELLOW


def _receiving(r: dict[str, Any], doc: dict[str, Any], now: float) -> dict[str, Any]:
    good = r.get("last_good_at")
    if not r.get("linked", True):
        return _part(RED, "My number isn't linked to Signal, so no messages arrive.", good=good)
    if since := r.get("unreachable_since"):
        return _part(RED if now - since > GRACE_S else YELLOW, "Signal's program on the server hasn't answered since {at}, so no messages arrive.", since, good)
    if r.get("refused"):
        return _part(RED, "Signal doesn't accept my number any more, so no messages arrive.", good=good)
    if since := r.get("line_down_since"):
        return _part(_aged(since, now), "The line to Signal has been down since {at}. Messages arrive once it is back.", since, good)
    if doc.get("receives") is False:
        return _part(GREEN, "Messages come to me by way of another Alice.", good=good)
    # The file may be a little old itself; what counts is how it was when it was written.
    read = r.get("reader_at") or doc.get("started_at") or 0
    if (doc.get("updated_at") or now) - read > READER_S:
        return _part(RED, "Messages arrive on the server, but I haven't looked at them since {at}.", read, good)
    if (since := r.get("behind_since")) and now - since > GRACE_S:
        return _part(_aged(since, now), "I'm behind with reading messages since {at}.", since, good)
    if last := r.get("last_message_at"):
        return _part(GREEN, "Messages arrive. The last one came {at}.", last, good)
    return _part(GREEN, "Ready. No message has come yet.", good=good)


def _sending(s: dict[str, Any], doc: dict[str, Any], down: bool) -> dict[str, Any]:
    good, failures, why = s.get("last_good_at"), s.get("failures") or 0, str(s.get("why") or "other")
    if down:
        return _part(RED, "Nothing can go out while Signal's program doesn't answer.", good=good)
    if failures:
        line = SENDING.get(why, SENDING["other"])
        if why in _ONE_PERSON:
            return _part(YELLOW, f"A message didn't go out {{at}}: {line}.", s.get("since"), good)
        sure = failures > 1 or why in ("captcha", "account")
        return _part(RED if sure else YELLOW, f"My messages haven't gone out since {{at}}: {line}.", s.get("since"), good)
    if held := s.get("held") or 0:
        n = "1 message waits" if held == 1 else f"{held} messages wait"
        if s.get("quiet"):
            return _part(GREEN, f"All is well. {n} until quiet hours are over.", good=good)
        return _part(YELLOW, f"{n} to be sent.", good=good)
    return _part(GREEN, "My messages go out. The last one went {at}." if good else "Ready. Nothing has been sent yet.", good, good)


def _answering(a: dict[str, Any]) -> dict[str, Any]:
    good, failures, why = a.get("last_good_at"), a.get("failures") or 0, WHY.get(str(a.get("why")), WHY["other"])
    if failures == 1:
        return _part(YELLOW, f"The last message got no answer {{at}}: {why}.", a.get("since"), good)
    if failures:
        return _part(RED, f"{failures} messages in a row have got no answer since {{at}}: {why}.", a.get("since"), good)
    return _part(GREEN, "Messages get answers. The last time {at}." if good else "Ready. Nothing to answer so far.", good, good)


def _overall(parts: dict[str, dict[str, Any]], a: dict[str, Any], s: dict[str, Any]) -> tuple[str, str, float | None]:
    """The worst counts, and among equals the one that comes first on a message's way."""
    worst = max(parts.values(), key=lambda p: _RANK[p["state"]])
    if worst["state"] == GREEN:
        return GREEN, "Signal works: messages arrive, and I answer.", None
    if worst is parts["answering"] and worst["state"] == RED:
        return RED, f"Your messages arrive, but my replies have been stopped since {{at}}: {WHY.get(str(a.get('why')), WHY['other'])}.", worst["at"]
    if worst is parts["sending"] and worst["state"] == RED and s.get("failures"):
        why = SENDING.get(str(s.get("why")), SENDING["other"])
        return RED, f"Your messages arrive, but mine haven't gone out since {{at}}: {why}.", worst["at"]
    return worst["state"], worst["line"], worst["at"]


def judge(doc: dict[str, Any] | None, now: float, *, no_sign_in: bool = False) -> dict[str, Any]:
    """``doc``: what stands in the file, or ``None``. ``no_sign_in``: the daemon waits for one and does nothing else."""
    def only(state: str, line: str, at: float | None = None) -> dict[str, Any]:
        return {"state": state, "line": line, "at": at, "parts": [], "aside": None}

    if not isinstance(doc, dict) or doc.get("version") != 1:
        return only(UNKNOWN, "There is no word about Signal yet.")
    if not doc.get("enabled"):
        return only(UNKNOWN, "Signal isn't set up.")
    if no_sign_in:
        return only(RED, "I can't answer: I have no sign-in for the AI model. Your messages wait.")
    written = float(doc.get("updated_at") or 0)
    if doc.get("phase") == "restarting" and now - written <= RESTART_S:
        return only(YELLOW, "I'm restarting. Your messages wait, and I read them right after.")
    if now - written > SILENT_S:
        return only(RED, "I haven't been running since {at}. Your messages wait until I'm back.", written)
    r, s, a = (doc.get(k) or {} for k in ("receiving", "sending", "answering"))
    receiving = _receiving(r, doc, now)
    parts = {
        "receiving": receiving,
        "sending": _sending(s, doc, bool(r.get("unreachable_since")) and receiving["state"] == RED),
        "answering": _answering(a),
    }
    state, line, at = _overall(parts, a, s)
    aside = doc.get("aside") or {}
    n = aside.get("count") or 0
    return {
        "state": state, "line": line, "at": at,
        "parts": [{"key": k, "title": k.capitalize(), **p} for k, p in parts.items()],
        "aside": {
            "line": f"{'1 note to myself' if n == 1 else f'{n} notes to myself'} about finished or cut-off work "
                    f"{'was' if n == 1 else 'were'} set aside, the last one {{at}}: turns with {'it' if n == 1 else 'them'} "
                    f"failed twice. {'It is' if n == 1 else 'They are'} kept for two weeks.",
            "at": aside.get("last_at"),
        } if n else None,
    }


def view(state_dir: Path, *, no_sign_in: bool = False, now: float | None = None) -> dict[str, Any]:
    try:
        doc = json.loads((Path(state_dir) / FILE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = None
    return judge(doc, time.time() if now is None else now, no_sign_in=no_sign_in)
