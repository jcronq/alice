"""Table mode (rules expert at the game table): is the table asking a rules
question right now?

<alice-chat> keeps a diarized transcript of the table and, after new lines
land, posts the lines since Alice last answered to
``POST /api/voice/table/classify``. Two stages, so the local model isn't
run per utterance:

1. ``rules_cue`` — a cheap word heuristic (questions, rules vocabulary,
   dispute phrases). No cue → no.
2. Cue → one short call to the local model (backend/local_llm.py) for a
   yes/no. Model unavailable → the heuristic decides alone, and only a
   *strong* cue (an explicit "rule"/"legal"/"allowed"/"how does X work")
   counts.

Being addressed by name ("Alice, …") is decided in the browser
(chat-helpers.js ``addressesAlice``) and never reaches this route.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from . import local_llm as _llm

log = logging.getLogger("alice-console.table")

MAX_LINES = 40
MAX_LINE_CHARS = 400
LLM_TIMEOUT_S = 8.0

_STRONG = re.compile(
    r"\b(rules?|ruling|rulebook|errata|faq|legal|illegal|allowed|"
    r"how does (?:that|this|it|\w+) work|is that (?:legal|allowed|a thing)|"
    r"can you (?:even )?do that|what does (?:the|it|that) (?:card|rule|book|datasheet|rule ?book) say)\b",
    re.I)
_QUESTION = re.compile(
    r"\?|\b(can (?:i|you|we|he|she|they|it)|could (?:i|you|we)|do (?:i|you|we|they)|"
    r"does|is it|is that|are you sure|how (?:does|do|many|much|far|long)|what happens|"
    r"wait|hold on)\b", re.I)
_DISPUTE = re.compile(
    r"\b(i don'?t think (?:you|that|it|we)|that'?s not how|pretty sure|no you can'?t|"
    r"you can'?t do that|i thought (?:you|it)|isn'?t it|doesn'?t it|are you sure)\b", re.I)

_VOCAB = {
    "generic": (
        "roll", "reroll", "dice", "turn", "round", "phase", "range", "line of sight",
        "cover", "damage", "modifier", "bonus", "penalty", "ability", "card", "stack",
    ),
    "dnd5e": (
        "action", "bonus action", "reaction", "advantage", "disadvantage", "saving throw",
        "save", "spell slot", "concentration", "opportunity attack", "attack of opportunity",
        "proficiency", "grapple", "initiative", "hit points", "armor class", "cantrip",
        "ritual", "short rest", "long rest", "sneak attack", "crit", "critical", "spell",
        "multiclass", "inspiration", "prone", "flanking", "difficult terrain", "dm",
        "cast", "casting", "attack", "hit", "hits", "spell attack",
    ),
    "w40k10": (
        "stratagem", "command point", "cp", "wound roll", "hit roll", "save", "invuln",
        "invulnerable", "feel no pain", "mortal wound", "charge", "fight first",
        "overwatch", "objective", "oc", "battle-shock", "battleshock", "leader",
        "deep strike", "reserves", "lethal hits", "sustained hits", "devastating wounds",
        "precision", "advance", "fall back", "datasheet", "detachment", "melee", "pile in",
        "consolidate", "engagement range", "toughness", "strength", "ap",
    ),
}


def _vocab_hits(text: str, game: str) -> int:
    t = f" {text.lower()} "
    words = _VOCAB["generic"] + _VOCAB.get(game, _VOCAB["dnd5e"] + _VOCAB["w40k10"])
    return sum(1 for w in words if re.search(rf"\b{re.escape(w)}\b", t))


def rules_cue(lines: list[str], game: str) -> str:
    """"strong" / "weak" / "" for the newest lines (the last 6)."""
    recent = " ".join(lines[-6:])
    if not recent.strip():
        return ""
    if _STRONG.search(recent):
        return "strong"
    q = bool(_QUESTION.search(recent))
    d = bool(_DISPUTE.search(recent))
    v = _vocab_hits(recent, game)
    if (q or d) and v:
        return "weak"
    return ""


CLASSIFY_SYSTEM = (
    "You listen to people playing a tabletop game. Decide whether the newest lines of the "
    "transcript contain a question or disagreement about how the game's RULES work that a "
    "rules expert should answer now (e.g. 'can I do X', 'how does Y work', 'that's not how "
    "that works'). Banter, strategy talk, story/role-play, dice results, scheduling and "
    "snack talk are NOT rules questions. Reply with JSON only: "
    '{"rules": true|false, "why": "<= 12 words"}'
)


def _clean_lines(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for x in raw[-MAX_LINES:]:
        if isinstance(x, dict):
            sp = " ".join(str(x.get("speaker") or "").split())[:40]
            tx = " ".join(str(x.get("text") or "").split())[:MAX_LINE_CHARS]
            if tx:
                out.append(f"{sp}: {tx}" if sp else tx)
        elif isinstance(x, str) and x.strip():
            out.append(" ".join(x.split())[:MAX_LINE_CHARS])
    return out


async def classify(lines: list[str], game: str, game_label: str) -> dict[str, Any]:
    cue = rules_cue(lines, game)
    if not cue:
        return {"rules": False, "via": "prefilter", "cue": ""}
    user = (f"Game: {game_label or 'a tabletop game'}\nTranscript (oldest first; the newest "
            "lines are last):\n" + "\n".join(lines))
    try:
        reply = await _llm.chat(CLASSIFY_SYSTEM, user, max_tokens=60, timeout=LLM_TIMEOUT_S)
        obj = _llm.parse_json_object(reply)
        rules = obj.get("rules")
        if isinstance(rules, str):
            rules = rules.strip().lower() in ("true", "yes")
        return {"rules": bool(rules), "via": "llm", "cue": cue,
                "why": " ".join(str(obj.get("why") or "").split())[:120]}
    except _llm.LocalLLMUnavailable as e:
        log.info("table: classifier model unavailable (%s); heuristic only", e)
        return {"rules": cue == "strong", "via": "heuristic", "cue": cue}


router = APIRouter(prefix="/api/voice/table")


@router.post("/classify")
async def table_classify(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="json body required")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="json object required")
    lines = _clean_lines(body.get("lines"))
    game = str(body.get("game") or "")[:20]
    label = " ".join(str(body.get("game_label") or "").split())[:80]
    return JSONResponse(await classify(lines, game, label))
