"""Fireside mode (Alice sits in on a talk between people): should she speak
now, and if so, what kind of move?

<alice-chat> keeps the diarized talk in memory (never stored) and,
after a burst of new lines or a long pause, posts a rolling window to
``POST /api/voice/fireside/decide``. The answer is one of

    hold        say nothing (the default, by far the most common answer)
    reflect     mirror back what each person said: a point landed, or a
                feeling or need ("I feel…", "I need…") was missed
    deescalate  interruption bursts, overlapping speech, raised voices,
                criticism / contempt / defensiveness / stonewalling
    rebalance   one person has most of the talk time, or the other went quiet
    checkin     a long silence mid-session
    close       they sound like they're wrapping up
    respond     someone spoke to Alice by name
    safety      somebody seems to be in danger (``fireside_danger``): goes
                before everything else, also before a question to Alice, the
                cooldown and "only speak when we ask". ``danger`` in the answer
                says of what kind (self / partner / child / other), ``asked``
                whether they also asked her something in the same breath

Danger is looked for in every window with new speech: the words first (a
strong hit is the answer, no model call), then one small local-model call that
asks only that. It runs beside the other decision, and where somebody waits for
an answer (``respond``) it isn't waited for: the answer says
``danger_check: "pending"`` and the page asks ``POST /danger`` meanwhile.

The other moves have three stages, so the local model weighs them on a cue only:

1. ``features`` + ``cues`` — cheap, deterministic text features over the
   *fresh* lines (those since Alice last spoke; older ones are context
   only, so an escalation she already addressed can't re-trigger her).
2. ``gate`` — hysteresis: a minimum gap after each intervention that grows
   with every one (MIN_GAP_S × BACKOFF^n, capped). Inside it only
   ``respond`` / a *strong* de-escalation cue pass.
3. A cue → one short local-model call that picks hold or one of the cued
   moves (hold-biased prompt). Model unavailable → only strong cues act.

Talk time per speaker comes from the lines' ``ms`` (the client splits each
clip's speech time by word share) or word counts.

Session state (``session`` in the request; kept by the browser in memory
only, never persisted here): the roster (who has actually spoken all
session), the mode (``solo`` = 1:1 with one person, ``group``),
standing instructions people gave ("it's just me", "only speak when we
ask", "jump in more"; ``instructions``) and Alice's last replies. Solo mode
answers each finished thought (endpointed by the client: a pause after the
utterance, never mid-thought); a second adult voice reverts to group rules.
Unrecognized short / child voices are background: never one of the people, never
in talk-time balance.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from . import affect as _affect
from . import fireside_danger as _danger
from . import local_llm as _llm

log = logging.getLogger("alice-console.fireside")

MAX_LINES = 30
MAX_HISTORY = 200        # earlier utterances' affect, for per-speaker baselines
ACOUSTIC_MAX = 3         # voice alone never makes a *strong* de-escalation cue
MAX_LINE_CHARS = 400
LLM_TIMEOUT_S = 8.0
# Words that might mean danger, and somebody waits for an answer: this long for
# the model's word on it. Without such words the answer doesn't wait at all.
DANGER_WAIT_S = 2.0

# Hysteresis: after the n-th intervention, wait MIN_GAP_S * BACKOFF**n
# (≤ MAX_GAP_S) before another non-urgent one.
MIN_GAP_S = 45.0
BACKOFF = 1.4
MAX_GAP_S = 180.0
# Rebalance: one voice holds this share of the fresh talk…
DOMINANCE = 0.8
# …over at least this much of it (words) and this many lines.
REBALANCE_MIN_WORDS = 70
REBALANCE_MIN_LINES = 5
# Check-in: this long quiet after at least CHECKIN_MIN_LINES fresh lines.
CHECKIN_QUIET_S = 75.0
CHECKIN_MIN_LINES = 6

ACTIONS = ("hold", "reflect", "deescalate", "rebalance", "checkin", "close", "respond", "safety")
SPEAK = frozenset(ACTIONS) - {"hold"}

# Spoken TO Alice ("Alice, …", "hey Alice", "…, Alice?"), not about her
# ("did you ask Alice to order…").
_ALICE = re.compile(
    r"^\W*(?:(?:hey|hi|ok|okay|so|um|uh)\W+)?alice\b|\balice\s*[,?!]|,\s*alice\b", re.I)
_CRITICISM = re.compile(
    r"\b(you always|you never|you don'?t ever|what'?s wrong with you|why can'?t you ever|"
    r"you'?re so (?:selfish|lazy|useless|careless)|you only care about|typical you)\b", re.I)
_CONTEMPT = re.compile(
    r"\b(pathetic|ridiculous|grow up|get over it|oh please|give me a break|are you serious|"
    r"you'?re (?:an idiot|stupid|a joke|unbelievable|impossible|a child)|"
    r"whatever|oh,? great|nice one|real mature|like you(?:'d| would)? know)\b", re.I)
_DEFENSIVE = re.compile(
    r"\b(it'?s not my fault|that'?s not true|i didn'?t (?:do|say) (?:that|anything)|"
    r"yeah,? but|well,? you|but you|what about (?:you|when you)|not my problem|"
    r"i was just|don'?t blame me|that'?s not what happened)\b", re.I)
_STONEWALL = re.compile(
    r"\b(i'?m done|i don'?t want to talk|forget it|never ?mind|leave me alone|"
    r"i'?m not doing this|this is pointless|can we not|i give up)\b"
    r"|^\s*(?:fine|okay|ok|sure|whatever)[.!]?\s*$", re.I)
_BID = re.compile(
    r"\b(i feel|i felt|i'?m feeling|i need|i needed|it hurts?|it hurt|i miss|i'?m scared|"
    r"i'?m worried|i get (?:lonely|anxious|overwhelmed)|i just want|makes me feel|"
    r"i wish (?:you|we)|i'?m (?:exhausted|overwhelmed|lonely|sad))\b", re.I)
_ACK = re.compile(
    r"\b(i hear you|that makes sense|i didn'?t (?:know|realize)|i'?m sorry|you'?re right|"
    r"i get (?:it|that)|i understand|thank you for (?:telling|saying)|i see what you mean|"
    r"so you(?:'re| are)? (?:saying|feeling)|i can see (?:that|why))\b", re.I)
_DISMISS = re.compile(
    r"^\s*(?:but|well|okay,? but|ok,? but|anyway|so|that'?s not|whatever|come on|"
    r"you'?re overreacting|it'?s not a big deal|you'?re being dramatic)\b"
    r"|\b(overreacting|not a big deal|being dramatic|too sensitive|anyway)\b", re.I)
_CLOSE = re.compile(
    r"\b(let'?s (?:stop|wrap(?: it)? up|call it|end) (?:here|there|for (?:today|tonight|now))?|"
    r"(?:i think )?we'?re (?:done|good) for (?:today|tonight|now)|good place to stop|"
    r"that'?s enough for (?:today|tonight|now)|we should (?:stop|wrap up)|"
    r"wrap (?:this|it) up|end (?:the|this) session)\b", re.I)


# Standing instructions people give Alice mid-session (session memory only).
_INSTR = {
    "solo": re.compile(
        r"\b(?:it'?s|it is) (?:just|only) (?:me|you and (?:me|i)|me and you)\b"
        r"|\b(?:just|only) (?:you and (?:me|i)|me and you)\b"
        r"|\bi'?m (?:here )?(?:alone|by myself|on my own)\b"
        r"|\bno ?one else(?:'s| is) here\b|\bone[- ]on[- ]one\b|\bjust the two of us\b", re.I),
    "quiet": re.compile(
        r"\bonly (?:speak|talk|respond|answer|chime in|jump in|say something|pipe up)(?: up)? "
        r"(?:when|if) (?:we|i|someone|one of us) (?:ask|call|say your name|address)"
        r"|\b(?:don'?t|do not) (?:interrupt|jump in|chime in|butt in)\b"
        r"|\b(?:stay|keep) quiet\b|\bwait (?:until|till) (?:we|i) ask\b", re.I),
    "active": re.compile(
        r"\b(?:jump|chime|step|speak) (?:in|up) more\b|\bfeel free to (?:jump|chime|step|speak) (?:in|up)\b"
        r"|\byou can (?:jump|chime|step) in\b|\bdecide for yourself\b"
        r"|\bdon'?t wait (?:for (?:us|me) )?to (?:ask|be asked)\b|\byou don'?t have to wait\b", re.I),
}
_OPPOSITE = {"quiet": "active", "active": "quiet", "solo": "group", "group": "solo"}
INSTRUCTIONS = ("solo", "group", "quiet", "active")
# Instruction-ish words in a line spoken to Alice that no regex caught: the
# local model classifies it (on demand, one line per decide).
_INSTR_LOOSE = re.compile(
    r"\b(only|just|don'?t|stop|wait|jump|chime|speak|respond|reply|listen|interrupt|quiet|"
    r"alone|yourself|joining|here)\b", re.I)
# A thought that isn't finished: trails off on a conjunction / filler.
_MID_THOUGHT = re.compile(
    r"(?:\b(?:and|but|so|because|cause|or|like|um+|uh+|then|if|which|that|the|a|to|with|of|"
    r"i mean|you know)|,|-|…|\.\.\.)\s*$", re.I)
SOLO_AUTO_S = 20.0          # auto 1:1 after this long with one voice…
SOLO_SHARE = 0.95           # …holding this share of the adult talk
SOLO_PENDING_MS = 6000.0    # an unknown voice with this much talk may be a second person: no auto 1:1
SECOND_VOICE_N = 3          # an unrecognized voice counts as a person after this many clips…
SECOND_VOICE_MS = 10000.0   # …and this much talk
SOLO_PAUSE_S = 8.0          # a trailing-off line still gets an answer after this long a pause
BACKGROUND = "Other voice (possibly a child)"


def _words(text: str) -> int:
    return len(re.findall(r"[A-Za-z0-9']+", text or ""))


def _is_overlap(speaker: str) -> bool:
    return "overlap" in (speaker or "").lower()


def _base_name(speaker: str) -> str:
    """"Jason?" / "Jason (overlapping)" → "Jason"; "(overlapping)" → ""."""
    s = re.sub(r"\(.*?\)", "", speaker or "").strip().rstrip("?").strip()
    return s


def clean_lines(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for x in raw[-MAX_LINES:]:
        if not isinstance(x, dict):
            continue
        tx = " ".join(str(x.get("text") or "").split())[:MAX_LINE_CHARS]
        if not tx:
            continue
        sp = " ".join(str(x.get("speaker") or "").split())[:40] or "Speaker"
        try:
            ms = max(0.0, float(x.get("ms") or 0))
        except (TypeError, ValueError):
            ms = 0.0
        out.append({"speaker": sp, "text": tx, "ms": ms, "loud": bool(x.get("loud")),
                    "fresh": x.get("fresh", True) is not False,
                    "affect": _affect.clean_affect(x.get("affect"))})
    return out


def clean_history(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out = []
    for h in raw[-MAX_HISTORY:]:
        if isinstance(h, dict) and (af := _affect.clean_affect(h.get("affect"))):
            out.append({"speaker": " ".join(str(h.get("speaker") or "").split())[:40], "affect": af})
    return out


def first_fresh(lines: list[dict[str, Any]]) -> int:
    """Index of the first line heard since Alice last spoke (each posted
    line carries ``fresh``; older ones are context)."""
    return next((i for i, l in enumerate(lines) if l.get("fresh", True)), len(lines))


def talk_stats(lines: list[dict[str, Any]], names: list[str]) -> dict[str, Any]:
    """Per-person talk share over ``lines`` (ms when every line has it,
    else words). Overlapped / unknown speech counts for nobody."""
    use_ms = bool(lines) and all(l.get("ms") for l in lines)
    per: dict[str, float] = {p: 0.0 for p in names}
    nlines: dict[str, int] = {p: 0 for p in names}
    words: dict[str, int] = {p: 0 for p in names}
    for l in lines:
        name = _base_name(l["speaker"])
        if _is_overlap(l["speaker"]) and not name:
            continue
        key = next((p for p in names if p.lower() == name.lower()), None)
        if key is None:
            continue
        w = _words(l["text"])
        per[key] += l["ms"] if use_ms else w
        nlines[key] += 1
        words[key] += w
    total = sum(per.values())
    share = {p: (per[p] / total if total else 0.0) for p in names}
    return {"unit": "ms" if use_ms else "words", "share": share, "lines": nlines,
            "words": words, "total_words": sum(words.values()),
            "ms": {p: round(per[p]) for p in names} if use_ms else None}


def features(lines: list[dict[str, Any]], fresh_from: int, names: list[str],
             history: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    fresh = lines[max(0, min(fresh_from, len(lines))):]
    tail = fresh[-8:]
    f: dict[str, Any] = {"fresh": len(fresh)}
    f["alice"] = any(_ALICE.search(l["text"]) for l in fresh[-3:])
    f["criticism"] = sum(1 for l in tail if _CRITICISM.search(l["text"]))
    f["contempt"] = sum(1 for l in tail if _CONTEMPT.search(l["text"]))
    f["defensive"] = sum(1 for l in tail if _DEFENSIVE.search(l["text"]))
    f["stonewall"] = sum(1 for l in tail if _STONEWALL.search(l["text"]))
    f["overlap"] = sum(1 for l in tail if _is_overlap(l["speaker"]))
    f["loud"] = sum(1 for l in tail if l.get("loud"))
    # Interruption bursts: quick back-and-forth of short turns.
    alt = 0
    for a, b in zip(tail, tail[1:]):
        if (_base_name(a["speaker"]) != _base_name(b["speaker"])
                and _words(a["text"]) <= 4 and _words(b["text"]) <= 4):
            alt += 1
    f["bursts"] = alt
    # Voice (prosody + speech emotion) against each speaker's own baseline.
    # When it's there it replaces the client's crude "loud" flag.
    aff = None
    if any(l.get("affect") for l in fresh):
        older = [{"speaker": l["speaker"], "affect": l["affect"]}
                 for l in lines[:max(0, min(fresh_from, len(lines)))] if l.get("affect")]
        aff = _affect.summarize(fresh, (history or []) + older, names)
    f["affect"] = aff
    acoustic = 0
    if aff and aff["flags"]["baseline"]:
        fl = aff["flags"]
        f["loud"] = 0
        f["bursts"] = alt = alt + fl["cut_ins"]
        heated = [p for p in fl["elevated"] if not (aff["per"][p].get("v", 0) >= 0.12)]  # excited ≠ heated
        # A withdrawn person's low valence is shutting down, not heat.
        upset = [p for p in fl["upset"] if p not in fl["withdrawn"]]
        acoustic = min(ACOUSTIC_MAX, len(heated) + (1 if fl["rising_both"] and heated else 0)
                       + len(upset))
        if fl.get("shared_laugh"):   # laughing together is connection, not heat
            acoustic = 0
    f["acoustic"] = acoustic
    f["withdrawn"] = (aff["flags"]["withdrawn"] if aff else [])
    f["escalation"] = (2 * f["contempt"] + f["criticism"] + f["defensive"] + f["stonewall"]
                       + f["overlap"] + f["loud"] + (alt // 2) + acoustic)
    # A feeling or need put into words, and whether the other person met it.
    missed = landed = 0
    for i, l in enumerate(fresh):
        if not _BID.search(l["text"]):
            continue
        who = _base_name(l["speaker"]).lower()
        reply = next((r for r in fresh[i + 1:i + 3] if _base_name(r["speaker"]).lower() != who), None)
        if reply is None:
            continue
        if _ACK.search(reply["text"]):
            landed += 1
        elif _DISMISS.search(reply["text"]) or _DEFENSIVE.search(reply["text"]) or _CONTEMPT.search(reply["text"]):
            missed += 1
    f["missed_points"] = missed
    f["landed"] = landed
    f["close"] = any(_CLOSE.search(l["text"]) for l in fresh[-3:])
    st = talk_stats(fresh, names)
    f["talk"] = st
    top = max(names, key=lambda p: st["share"][p]) if names else ""
    f["dominant"] = top
    f["dominant_share"] = round(st["share"].get(top, 0.0), 2) if top else 0.0
    quiet = [p for p in names if st["lines"][p] == 0]
    f["silent_person"] = quiet[0] if len(quiet) == 1 and len(fresh) >= 8 else ""
    return f


def cues(f: dict[str, Any], quiet_s: float) -> dict[str, str]:
    """Candidate moves → "strong" / "weak". Empty → hold without a model call."""
    c: dict[str, str] = {}
    if f["alice"]:
        c["respond"] = "strong"
    esc = f["escalation"]
    lexical = esc - f.get("acoustic", 0)
    if (esc >= 4 and lexical >= 2) or f["contempt"] >= 2 or (f["overlap"] >= 2 and esc >= 3):
        c["deescalate"] = "strong"
    elif esc >= 2:
        c["deescalate"] = "weak"
    st = f["talk"]
    if f["silent_person"] or (f["dominant_share"] >= DOMINANCE
                               and st["total_words"] >= REBALANCE_MIN_WORDS
                               and f["fresh"] >= REBALANCE_MIN_LINES):
        c["rebalance"] = "strong" if (f["dominant_share"] >= 0.9 or f["silent_person"]) else "weak"
    elif f.get("withdrawn") and "deescalate" not in c:
        c["rebalance"] = "weak"    # one person has gone flat / quiet vs their own baseline
    if f["missed_points"] or f["landed"]:
        c["reflect"] = "weak"
    if f["close"]:
        c["close"] = "weak"
    if quiet_s >= CHECKIN_QUIET_S and f["fresh"] >= CHECKIN_MIN_LINES and not c:
        c["checkin"] = "strong"
    return c


def required_gap(interventions: int) -> float:
    return min(MAX_GAP_S, MIN_GAP_S * (BACKOFF ** max(0, interventions)))


def gate(c: dict[str, str], since_last_s: float | None, interventions: int,
         scale: float = 1.0) -> tuple[dict[str, str], str]:
    """Drop the cues the cooldown doesn't allow. Returns (cues, note).
    ``scale`` < 1: they asked her to jump in more."""
    if since_last_s is None:
        return c, ""
    gap = required_gap(interventions) * scale
    if since_last_s >= gap:
        return c, ""
    urgent = {k: v for k, v in c.items()
              if k == "respond" or (k == "deescalate" and v == "strong")}
    return urgent, (f"cooldown {since_last_s:.0f}/{gap:.0f}s" if len(urgent) < len(c) else "")


DECIDE_SYSTEM = (
    "You are the judgment of a calm, neutral listener who is sitting in on a talk between people who "
    "talk to EACH OTHER. A good listener is mostly silent: people need room to talk, pause, "
    "disagree and make up on their own, and an interruption that isn't needed breaks their flow. "
    "Speaking up when it wasn't needed is a much worse mistake than staying quiet a bit too long. "
    "Choose hold unless the newest lines clearly call for one of the listed moves:\n"
    "- reflect: one person opened up (a feeling or need) and the other brushed past it or "
    "got defensive, OR an important point just clearly landed and is worth naming.\n"
    "- deescalate: the exchange is heating up (interrupting, talking over each other, raised "
    "voices, blame, contempt, defensiveness, shutting down). Voice signals are measured against "
    "each person's own normal; voices rising for both people while the words get sharper or "
    "terser is heating up, but excited or happy energy is not.\n"
    "- rebalance: one person has done nearly all the talking, or the other has gone quiet / "
    "flat / withdrawn.\n"
    "- close: they are explicitly wrapping up the conversation.\n"
    "Ordinary disagreement, calm turn-taking, problem-solving, logistics, jokes and mild "
    "frustration are hold. Laughter matters: laughing together or warmly is connection (hold). "
    "A laugh while describing something painful can be nervousness or deflection, and a sarcastic "
    "laugh, or one right after the other said something hard, can land as contempt; read which from "
    "the words. The kind of laugh in the voice line is a guess. Reply with JSON only: "
    '{"action": "<one of the allowed actions>", "why": "<= 15 words"}'
)


def _signals(f: dict[str, Any], c: dict[str, str]) -> str:
    st = f["talk"]
    share = ", ".join(f"{p} {round(v * 100)}%" for p, v in st["share"].items())
    bits = [f"talk share ({st['unit']}): {share}"]
    for k in ("criticism", "contempt", "defensive", "stonewall", "overlap", "loud", "bursts",
              "missed_points", "landed"):
        if f.get(k):
            bits.append(f"{k}={f[k]}")
    if f["silent_person"]:
        bits.append(f"{f['silent_person']} has said nothing recently")
    if f.get("affect") and f["affect"]["text"]:
        bits.append("voice (vs each speaker's own baseline): " + f["affect"]["text"])
    bits.append("cues: " + ", ".join(f"{k} ({v})" for k, v in c.items()))
    return "; ".join(bits)


async def _ask_model(lines: list[dict[str, Any]], fresh_from: int, f: dict[str, Any],
                     c: dict[str, str], names: list[str], sess: dict[str, Any] | None = None,
                     instr: list[str] | None = None) -> dict[str, Any]:
    allowed = ["hold"] + [k for k in c if k not in ("respond", "checkin")]
    out = []
    for i, l in enumerate(lines):
        mark = "  " if i < fresh_from else "> "
        out.append(f"{mark}{l['speaker']}: {l['text']}")
    ctx = ""
    if instr:
        ctx += "Standing instructions from them this session: " + ", ".join(
            INSTR_TEXT[i] for i in instr if i in INSTR_TEXT) + "\n"
    recent = (sess or {}).get("alice_recent") or []
    if recent:
        ctx += "The listener's last replies (a dialogue may be under way):\n" + "\n".join(
            f"  Listener: {r}" for r in recent) + "\n"
    user = (f"People: {' and '.join(names) or 'two people'}\n"
            f"Allowed actions: {', '.join(allowed)}\n"
            f"Signals: {_signals(f, c)}\n" + ctx +
            "Transcript (oldest first; lines marked > are new since the listener last spoke; "
            "speaker labels come from voice ID and may be wrong; '(overlapping)' means both "
            "talked at once):\n" + "\n".join(out))
    reply = await _llm.chat(DECIDE_SYSTEM, user, max_tokens=60, timeout=LLM_TIMEOUT_S)
    obj = _llm.parse_json_object(reply)
    act = str(obj.get("action") or "").strip().lower().replace("-", "").replace("_", "")
    act = {"deescalation": "deescalate"}.get(act, act)
    if act not in allowed:
        act = "hold"
    return {"action": act, "why": " ".join(str(obj.get("why") or "").split())[:140]}


INSTR_TEXT = {
    "solo": "it's just one person with the listener (1:1)",
    "group": "both people are here",
    "quiet": "only speak when asked by name",
    "active": "feel free to jump in more",
}
INSTR_SYSTEM = (
    "People are having a talk and Alice is listening in. Someone said a line to her. Does it set a "
    "standing instruction for how she should behave for the rest of the talk? Options: "
    "solo (only one person is here with her: 'it's just me'), group (a second person is "
    "joining / is here), quiet (only speak when asked), active (speak up / jump in more), none. "
    'Reply with JSON only: {"instruction": "<one option>"}'
)


def clean_session(raw: Any) -> dict[str, Any]:
    """The browser's per-session state (memory only, never stored here)."""
    raw = raw if isinstance(raw, dict) else {}
    mode = str(raw.get("mode") or "auto").lower()
    voices: dict[str, dict[str, float]] = {}
    if isinstance(raw.get("voices"), dict):
        for k, v in list(raw["voices"].items())[:20]:
            name = _base_name(" ".join(str(k or "").split())[:40])
            if name and isinstance(v, dict):
                cur = voices.setdefault(name, {"n": 0.0, "ms": 0.0})
                cur["n"] += _num(v.get("n"), 0.0) or 0.0
                cur["ms"] += _num(v.get("ms"), 0.0) or 0.0
    instr = [i for i in (raw.get("instructions") or []) if i in INSTRUCTIONS] \
        if isinstance(raw.get("instructions"), list) else []
    recent = [" ".join(str(r or "").split())[:300] for r in (raw.get("alice_recent") or [])
              if str(r or "").strip()][-2:] if isinstance(raw.get("alice_recent"), list) else []
    return {"mode": mode if mode in ("solo", "group") else "auto", "voices": voices,
            "instructions": instr[-4:], "alice_recent": recent,
            "stopped": raw.get("stopped") is True,
            "elapsed_s": _num(raw.get("elapsed_s"), 0.0) or 0.0,
            "pause_s": _num(raw.get("pause_s"), 0.0) or 0.0}


def _add_instr(cur: list[str], new: str) -> list[str]:
    out = [i for i in cur if i not in (new, _OPPOSITE.get(new))]
    return out + [new]


async def instructions(fresh: list[dict[str, Any]], prior: list[str], *,
                       use_model: bool = True) -> list[str]:
    """Standing instructions so far: ``prior`` plus any in the fresh lines
    (regex first; one model call on demand for an instruction-ish line
    spoken to Alice that no regex caught). Latest wins on conflicts."""
    cur = list(prior)
    unsure = None
    for l in fresh:
        hit = False
        for k, rx in _INSTR.items():
            if rx.search(l["text"]):
                cur, hit = _add_instr(cur, k), True
        if not hit and _ALICE.search(l["text"]) and _INSTR_LOOSE.search(l["text"]):
            unsure = l
    if unsure is not None and use_model and unsure is fresh[-1]:
        try:
            reply = await _llm.chat(INSTR_SYSTEM, unsure["text"][:MAX_LINE_CHARS], max_tokens=20,
                                    timeout=LLM_TIMEOUT_S)
            k = str(_llm.parse_json_object(reply).get("instruction") or "").strip().lower()
            if k in INSTRUCTIONS:
                cur = _add_instr(cur, k)
        except (_llm.LocalLLMUnavailable, ValueError) as e:
            log.info("fireside: instruction check skipped (%s)", type(e).__name__)
    return cur


def roster(voices: dict[str, dict[str, float]], names: list[str],
           lines: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Who is really in the session. A given / enrolled name counts on its
    first line; an unrecognized voice only once it keeps talking
    (≥ SECOND_VOICE_N clips and > SECOND_VOICE_MS). Everything else —
    short clips, a toddler's "Unrecognized voice" — is background."""
    try:
        from . import speaker as _speaker
        known = {str(v.get("display") or k).lower() for k, v in (_speaker.enrolled() or {}).items()
                 if isinstance(v, dict)} | {k.lower() for k in (_speaker.enrolled() or {})}
    except Exception:  # speaker module unavailable: the given names only
        known = set()
    known |= {p.lower() for p in names}
    v = {k: dict(x) for k, x in voices.items()}
    if not v:   # older client: what the posted window shows
        for l in lines:
            n = _base_name(l["speaker"])
            if n and not _is_overlap(l["speaker"]):
                x = v.setdefault(n, {"n": 0.0, "ms": 0.0})
                x["n"] += 1
                x["ms"] += l.get("ms") or 0.0
    people, background, pending, adult_ms = [], [], 0.0, {}
    for name, x in sorted(v.items(), key=lambda kv: -kv[1]["ms"]):
        if name.lower() in known or (x["n"] >= SECOND_VOICE_N and x["ms"] > SECOND_VOICE_MS):
            who = next((p for p in names if p.lower() == name.lower()), name)
            if who not in people:
                people.append(who)
            adult_ms[who] = adult_ms.get(who, 0.0) + x["ms"]
        else:
            background.append(name)
            pending = max(pending, x["ms"])
    return {"people": people, "background": background, "pending_ms": pending,
            "adult_ms": adult_ms}


def session_mode(ro: dict[str, Any], sess: dict[str, Any], instr: list[str]) -> str:
    """solo | group. A second adult voice always means group (whatever was
    said or flagged before); otherwise an explicit flag / instruction; else
    auto: one voice ≥ SOLO_SHARE of the talk after SOLO_AUTO_S."""
    if len(ro["people"]) >= 2:
        return "group"
    said = next((i for i in reversed(instr) if i in ("solo", "group")), None)
    if said:
        return said
    if sess["mode"] in ("solo", "group"):
        return sess["mode"]
    ms = ro["adult_ms"]
    total = sum(ms.values())
    if (len(ro["people"]) == 1 and sess["elapsed_s"] >= SOLO_AUTO_S and total
            and max(ms.values()) / total >= SOLO_SHARE and ro["pending_ms"] < SOLO_PENDING_MS):
        return "solo"
    return "group"


def solo_decide(fresh: list[dict[str, Any]], person: list[str], c: dict[str, str],
                instr: list[str], pause_s: float) -> tuple[str, str, str]:
    """1:1: answer each finished thought; never mid-thought."""
    if "respond" in c:
        return "respond", "prefilter", ""
    if "quiet" in instr:
        return "hold", "prefilter", "1:1, asked to speak only when asked"
    who = person[0].lower() if person else ""
    mine = [l for l in fresh if _base_name(l["speaker"]).lower() == who]
    if not mine:
        return "hold", "prefilter", "1:1, nothing new from them"
    if _MID_THOUGHT.search(mine[-1]["text"]) and pause_s < SOLO_PAUSE_S:
        return "hold", "prefilter", "1:1, mid-thought"
    return "respond", "prefilter", "1:1, they finished a thought"


REASONS = {
    "respond": "spoken to by name",
    "safety": "",        # the page shows the reason, and both can read it
    "deescalate": "the exchange is escalating",
    "rebalance": "one person is doing most of the talking",
    "reflect": "a point to reflect back",
    "checkin": "a long pause",
    "close": "wrapping up",
}
# Without the model only these act (strong cues, never a weak guess).
_HEURISTIC_ORDER = ("respond", "deescalate", "rebalance", "checkin")


async def decide(lines: list[dict[str, Any]], *, names: list[str], fresh_from: int = 0,
                 since_last_s: float | None = None, interventions: int = 0,
                 quiet_s: float = 0.0, use_model: bool = True,
                 history: list[dict[str, Any]] | None = None,
                 session: dict[str, Any] | None = None) -> dict[str, Any]:
    sess = clean_session(session)
    fresh = lines[max(0, min(fresh_from, len(lines))):]
    ro = roster(sess["voices"], names, lines)
    danger = _danger.scan(_named(fresh, ro), background=BACKGROUND)
    strong = bool(danger and danger["level"] == "strong")
    # The model's look at the same lines, beside whatever else is weighed.
    check = (asyncio.create_task(_ask_danger(_named(lines, ro), fresh_from))
             if use_model and fresh and not strong else None)
    try:
        return await _decide(lines, fresh, sess, ro, danger, check, names=names, fresh_from=fresh_from,
                             since_last_s=since_last_s, interventions=interventions, quiet_s=quiet_s,
                             use_model=use_model, history=history)
    finally:
        if check is not None and not check.done():
            check.cancel()


def _named(lines: list[dict[str, Any]], ro: dict[str, Any]) -> list[dict[str, Any]]:
    """Background voices (unrecognized short / child clips) under one label."""
    bg = set(ro["background"])
    return [({**l, "speaker": BACKGROUND} if _base_name(l["speaker"]) in bg else l) for l in lines]


async def _ask_danger(lines: list[dict[str, Any]], fresh_from: int) -> str | None:
    """The model's word: a kind, "" for none, None when it can't be had."""
    try:
        return await _danger.ask(lines, fresh_from)
    except _llm.LocalLLMUnavailable as e:
        log.info("fireside: danger check without the model (%s)", type(e).__name__)
        return None


async def _decide(lines: list[dict[str, Any]], fresh: list[dict[str, Any]], sess: dict[str, Any],
                  ro: dict[str, Any], danger: dict[str, Any] | None, check: asyncio.Task | None, *,
                  names: list[str], fresh_from: int, since_last_s: float | None, interventions: int,
                  quiet_s: float, use_model: bool,
                  history: list[dict[str, Any]] | None) -> dict[str, Any]:
    strong = bool(danger and danger["level"] == "strong")
    instr = await instructions(fresh, sess["instructions"], use_model=use_model and not strong)
    mode = session_mode(ro, sess, instr)
    people = ro["people"] or names
    lines = _named(lines, ro)     # background voices are context only
    talkers = (people[:1] if mode == "solo" else names)
    f = features(lines, fresh_from, talkers, history)
    c_all = cues(f, quiet_s)
    if mode == "solo":   # 1:1: talk share / silent person mean nothing
        c_all.pop("rebalance", None)
    # "Only speak when we ask", or a talk she stopped because of danger: she
    # answers when named and doesn't help them carry on.
    if "quiet" in instr or (sess["stopped"] and mode == "group"):
        c_all = {k: v for k, v in c_all.items() if k == "respond"}
    gap_scale = 0.5 if "active" in instr else 1.0
    c, gate_note = gate(c_all, since_last_s, interventions, scale=gap_scale)
    base = {"talk": f["talk"], "signals": {k: f[k] for k in (
        "criticism", "contempt", "defensive", "stonewall", "overlap", "loud", "bursts",
        "missed_points", "landed", "dominant", "dominant_share", "silent_person", "acoustic",
        "withdrawn")},
        "cues": c_all, "gate": gate_note,
        "affect": (f["affect"] or {}).get("text", ""),
        "affect_detail": (f["affect"] or {}).get("per", {}),
        "session": {"mode": mode, "instructions": instr, "people": ro["people"],
                    "background": ro["background"]}}

    base["asked"] = "respond" in c_all

    def result(action: str, via: str, why: str = "", **more: Any) -> dict[str, Any]:
        return {**base, "danger": None, **more, "action": action, "speak": action in SPEAK, "via": via,
                "reason": why or REASONS.get(action, "")}

    def safety(d: dict[str, Any]) -> dict[str, Any]:
        return result("safety", "llm" if d["via"] == "llm" else "prefilter", danger=d)

    if strong:
        return safety(danger)
    if mode == "solo":
        plan = solo_decide(fresh, people[:1], c, instr, sess["pause_s"] or quiet_s)
    elif not c:
        plan = ("hold", "cooldown" if gate_note else "prefilter", gate_note or "nothing calls for her")
    elif "respond" in c or "checkin" in c:
        plan = ("respond" if "respond" in c else "checkin", "prefilter", "")
    else:
        plan = None
    if plan and plan[0] == "respond" and check is not None:   # somebody is waiting
        if danger:
            await asyncio.wait({check}, timeout=DANGER_WAIT_S)
        if not check.done():
            return result(*plan, danger_check="pending")
    # The other question to the model meanwhile, so that neither waits for the other.
    move = asyncio.create_task(_move(lines, fresh_from, f, c, names, sess, instr, use_model)) if plan is None else None
    try:
        found = _danger.merge(danger, await check or "") if check is not None else None
        if found:
            return safety(found)
        return result(*(plan or await move))
    finally:
        if move is not None and not move.done():
            move.cancel()


async def _move(lines: list[dict[str, Any]], fresh_from: int, f: dict[str, Any], c: dict[str, str],
                names: list[str], sess: dict[str, Any], instr: list[str],
                use_model: bool) -> tuple[str, str, str]:
    """Hold or one of the cued moves: the model, or without it the strong cues."""
    if use_model:
        try:
            m = await _ask_model(lines, fresh_from, f, c, names, sess, instr)
            return m["action"], "llm", m["why"]
        except _llm.LocalLLMUnavailable as e:
            log.info("fireside: model unavailable (%s); heuristic only", e)
    for k in _HEURISTIC_ORDER:
        if c.get(k) == "strong":
            return k, "heuristic", ""
    return "hold", "heuristic", "only weak cues and no model"


def _names(raw: Any) -> list[str]:
    out: list[str] = []
    if isinstance(raw, list):
        for p in raw[:2]:
            n = " ".join(str(p or "").split())[:40]
            if n and n.lower() not in (x.lower() for x in out):
                out.append(n)
    return out or default_names()


def default_names() -> list[str]:
    """The two names the setup sheet starts with: ``ALICE_CONSOLE_FIRESIDE_NAMES``
    ("Pat,Sam") in the host's console.env, else placeholders."""
    out = [" ".join(n.split())[:40] for n in os.environ.get("ALICE_CONSOLE_FIRESIDE_NAMES", "").split(",")]
    return [n for n in out if n][:2] or ["Person A", "Person B"]


def _num(v: Any, default: float | None) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return default
    return x if x >= 0 else default


router = APIRouter(prefix="/api/voice/fireside")

# Warm the speech-emotion + laughter models when a session starts: the GPU worker loads
# on first use (~3.7-4.3 s) and the first real clip would miss the 2 s affect
# budget. One second of silence through /emotion makes alice-voice-gpu load
# it; its own idle reaper (5 min) still unloads it, nothing pins it here.
WARM_CLIP_S = 1.0
WARM_DEDUPE_S = 30.0
_warm_lock = threading.Lock()
_warm_state = {"running": False, "at": 0.0}


def _warm_emotion() -> None:
    """Load the speech-emotion and laughter models (each on its own: one
    failing doesn't stop the other)."""
    from . import gpu_voice as _gpu
    from .voice import wav_bytes

    silence = wav_bytes([0.0] * int(16000 * WARM_CLIP_S), 16000)
    try:
        for name, fn in (("speech-emotion", _gpu.emotion), ("laughter", _gpu.laughter)):
            t0 = time.perf_counter()
            try:
                fn(silence)
                log.info("fireside: %s model warm (%.1f s)", name, time.perf_counter() - t0)
            except _gpu.GpuVoiceUnavailable as e:
                log.info("fireside: %s warm skipped (%s)", name, e)
            except Exception as e:  # never surfaces: warming is best-effort
                log.warning("fireside: %s warm failed: %s", name, e)
    finally:
        with _warm_lock:
            _warm_state["running"] = False


def warm(*, start=None) -> str:
    """Kick off a background warm; → "started" | "running" | "recent" | "off".
    ``start`` (tests) replaces the thread start."""
    from . import gpu_voice as _gpu

    if not _gpu.configured():
        return "off"
    now = time.monotonic()
    with _warm_lock:
        if _warm_state["running"]:
            return "running"
        if _warm_state["at"] and now - _warm_state["at"] < WARM_DEDUPE_S:
            return "recent"
        _warm_state.update(running=True, at=now)
    (start or (lambda fn: threading.Thread(target=fn, name="fireside-warm", daemon=True).start()))(_warm_emotion)
    return "started"


@router.get("/names")
async def fireside_names() -> JSONResponse:
    return JSONResponse({"names": default_names()})


@router.post("/warm")
async def fireside_warm() -> JSONResponse:
    """Fire-and-forget: returns at once, the load runs in a thread."""
    return JSONResponse({"ok": True, "warm": warm()}, status_code=202)


@router.post("/decide")
async def fireside_decide(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="json body required")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="json object required")
    lines = clean_lines(body.get("lines"))
    return JSONResponse(await decide(
        lines,
        names=_names(body.get("names")),
        fresh_from=first_fresh(lines),
        since_last_s=_num(body.get("since_last_s"), None),
        interventions=int(_num(body.get("interventions"), 0) or 0),
        quiet_s=_num(body.get("quiet_s"), 0.0) or 0.0,
        history=clean_history(body.get("history")),
        session=body.get("session"),
    ))


@router.post("/voice")
async def fireside_voice(request: Request) -> JSONResponse:
    """The voice-cue line for a turn the decider didn't pick (spoken to by
    name, Ask, opening, closing): prosody + speech emotion vs each speaker's
    own baseline, and whether the words say danger, which would change what the
    turn is for. No model call."""
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="json body required")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="json object required")
    lines = clean_lines(body.get("lines"))
    fresh_from = first_fresh(lines)
    danger = _danger.scan(lines[fresh_from:])
    return JSONResponse({"affect": voice_text(lines, fresh_from, _names(body.get("names")),
                                              clean_history(body.get("history"))),
                         "danger": danger if danger and danger["level"] == "strong" else None})


@router.post("/danger")
async def fireside_danger(request: Request) -> JSONResponse:
    """Only the look for danger, words and model, for lines that got their
    answer, or no decision, without it. ``{"danger": null | {kind, also, …}}``."""
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="json body required")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="json object required")
    lines = clean_lines(body.get("lines"))
    fresh_from = first_fresh(lines)
    lines = _named(lines, roster(clean_session(body.get("session"))["voices"], _names(body.get("names")), lines))
    danger = _danger.scan(lines[fresh_from:], background=BACKGROUND)
    if fresh_from < len(lines) and not (danger and danger["level"] == "strong"):
        danger = _danger.merge(danger, await _ask_danger(lines, fresh_from) or "")
    return JSONResponse({"danger": danger})


def voice_text(lines: list[dict[str, Any]], fresh_from: int, names: list[str],
               history: list[dict[str, Any]] | None = None) -> str:
    fresh = lines[max(0, min(fresh_from, len(lines))):]
    if not any(l.get("affect") for l in fresh):
        return ""
    older = [{"speaker": l["speaker"], "affect": l["affect"]} for l in lines[:fresh_from] if l.get("affect")]
    return _affect.summarize(fresh, (history or []) + older, names)["text"]
