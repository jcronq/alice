"""Counselor mode (a couples counselor in the room): should Alice speak now,
and if so, what kind of move?

<alice-chat> keeps the couple's diarized talk in memory (never stored) and,
after a burst of new lines or a long pause, posts a rolling window to
``POST /api/voice/counsel/decide``. The answer is one of

    hold        say nothing (the default, by far the most common answer)
    reflect     mirror back what each person said: a point landed, or a
                bid for connection ("I feel…", "I need…") was missed
    deescalate  interruption bursts, overlapping speech, raised voices,
                criticism / contempt / defensiveness / stonewalling
    rebalance   one person has most of the talk time, or the other went quiet
    checkin     a long silence mid-session
    close       the couple sound like they're wrapping up
    respond     someone spoke to Alice by name
    safety      the window suggests abuse, threats or danger: no joint
                counselling move; pause gently, offer individual resources

Three stages, so the local model runs on a cue, never per utterance:

1. ``features`` + ``cues`` — cheap, deterministic text features over the
   *fresh* lines (those since Alice last spoke; older ones are context
   only, so an escalation she already addressed can't re-trigger her).
2. ``gate`` — hysteresis: a minimum gap after each intervention that grows
   with every one (MIN_GAP_S × BACKOFF^n, capped). Inside it only
   ``respond`` / ``safety`` / a *strong* de-escalation cue pass.
3. A cue → one short local-model call that picks hold or one of the cued
   moves (hold-biased prompt). Model unavailable → only strong cues act.

Talk time per speaker comes from the lines' ``ms`` (the client splits each
clip's speech time by word share) or word counts.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from . import affect as _affect
from . import local_llm as _llm

log = logging.getLogger("alice-console.counsel")

MAX_LINES = 30
MAX_HISTORY = 200        # earlier utterances' affect, for per-speaker baselines
ACOUSTIC_MAX = 3         # voice alone never makes a *strong* de-escalation cue
MAX_LINE_CHARS = 400
LLM_TIMEOUT_S = 8.0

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
_SAFETY = re.compile(
    r"\b(hit me|hits me|hit you again|hurt me|hurts me|hurt you|i'?ll hurt|choked? me|"
    r"shoved? me|pushed me|slapped|punch(?:ed)? me|threw .{0,20} at me|"
    r"afraid of (?:you|him|her)|scared of (?:you|him|her)|"
    r"kill (?:you|me|myself)|end it all|hurt myself|don'?t want to (?:be alive|live)|"
    r"you'?ll regret|or else|i know where you|won'?t let me (?:leave|see|have)|"
    r"took my (?:phone|keys|money))\b", re.I)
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


# A safety phrase in a joking line ("I'll kill you if you spoil it, haha")
# is only a weak cue: the model decides, the heuristic never acts on it.
_JOKING = re.compile(r"\b(haha+|lol|lmao|kidding|joking|i swear|jk)\b|😂", re.I)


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


def talk_stats(lines: list[dict[str, Any]], partners: list[str]) -> dict[str, Any]:
    """Per-partner talk share over ``lines`` (ms when every line has it,
    else words). Overlapped / unknown speech counts for nobody."""
    use_ms = bool(lines) and all(l.get("ms") for l in lines)
    per: dict[str, float] = {p: 0.0 for p in partners}
    nlines: dict[str, int] = {p: 0 for p in partners}
    words: dict[str, int] = {p: 0 for p in partners}
    for l in lines:
        name = _base_name(l["speaker"])
        if _is_overlap(l["speaker"]) and not name:
            continue
        key = next((p for p in partners if p.lower() == name.lower()), None)
        if key is None:
            continue
        w = _words(l["text"])
        per[key] += l["ms"] if use_ms else w
        nlines[key] += 1
        words[key] += w
    total = sum(per.values())
    share = {p: (per[p] / total if total else 0.0) for p in partners}
    return {"unit": "ms" if use_ms else "words", "share": share, "lines": nlines,
            "words": words, "total_words": sum(words.values()),
            "ms": {p: round(per[p]) for p in partners} if use_ms else None}


def features(lines: list[dict[str, Any]], fresh_from: int, partners: list[str],
             history: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    fresh = lines[max(0, min(fresh_from, len(lines))):]
    tail = fresh[-8:]
    f: dict[str, Any] = {"fresh": len(fresh)}
    f["alice"] = any(_ALICE.search(l["text"]) for l in fresh[-3:])
    f["safety"] = [l["text"] for l in fresh if _SAFETY.search(l["text"])][:3]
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
        aff = _affect.summarize(fresh, (history or []) + older, partners)
    f["affect"] = aff
    acoustic = 0
    if aff and aff["flags"]["baseline"]:
        fl = aff["flags"]
        f["loud"] = 0
        f["bursts"] = alt = alt + fl["cut_ins"]
        heated = [p for p in fl["elevated"] if not (aff["per"][p].get("v", 0) >= 0.12)]  # excited ≠ heated
        # A withdrawn partner's low valence is shutting down, not heat.
        upset = [p for p in fl["upset"] if p not in fl["withdrawn"]]
        acoustic = min(ACOUSTIC_MAX, len(heated) + (1 if fl["rising_both"] and heated else 0)
                       + len(upset))
    f["acoustic"] = acoustic
    f["withdrawn"] = (aff["flags"]["withdrawn"] if aff else [])
    f["escalation"] = (2 * f["contempt"] + f["criticism"] + f["defensive"] + f["stonewall"]
                       + f["overlap"] + f["loud"] + (alt // 2) + acoustic)
    # A bid for connection, and whether the other partner met it.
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
    f["missed_bids"] = missed
    f["landed"] = landed
    f["close"] = any(_CLOSE.search(l["text"]) for l in fresh[-3:])
    st = talk_stats(fresh, partners)
    f["talk"] = st
    top = max(partners, key=lambda p: st["share"][p]) if partners else ""
    f["dominant"] = top
    f["dominant_share"] = round(st["share"].get(top, 0.0), 2) if top else 0.0
    quiet = [p for p in partners if st["lines"][p] == 0]
    f["silent_partner"] = quiet[0] if len(quiet) == 1 and len(fresh) >= 8 else ""
    return f


def cues(f: dict[str, Any], quiet_s: float) -> dict[str, str]:
    """Candidate moves → "strong" / "weak". Empty → hold without a model call."""
    c: dict[str, str] = {}
    if f["safety"]:
        c["safety"] = "weak" if all(_JOKING.search(t) for t in f["safety"]) else "strong"
    if f["alice"]:
        c["respond"] = "strong"
    esc = f["escalation"]
    lexical = esc - f.get("acoustic", 0)
    if (esc >= 4 and lexical >= 2) or f["contempt"] >= 2 or (f["overlap"] >= 2 and esc >= 3):
        c["deescalate"] = "strong"
    elif esc >= 2:
        c["deescalate"] = "weak"
    st = f["talk"]
    if f["silent_partner"] or (f["dominant_share"] >= DOMINANCE
                               and st["total_words"] >= REBALANCE_MIN_WORDS
                               and f["fresh"] >= REBALANCE_MIN_LINES):
        c["rebalance"] = "strong" if (f["dominant_share"] >= 0.9 or f["silent_partner"]) else "weak"
    elif f.get("withdrawn") and "deescalate" not in c:
        c["rebalance"] = "weak"    # one partner has gone flat / quiet vs their own baseline
    if f["missed_bids"] or f["landed"]:
        c["reflect"] = "weak"
    if f["close"]:
        c["close"] = "weak"
    if quiet_s >= CHECKIN_QUIET_S and f["fresh"] >= CHECKIN_MIN_LINES and not c:
        c["checkin"] = "strong"
    return c


def required_gap(interventions: int) -> float:
    return min(MAX_GAP_S, MIN_GAP_S * (BACKOFF ** max(0, interventions)))


def gate(c: dict[str, str], since_last_s: float | None, interventions: int) -> tuple[dict[str, str], str]:
    """Drop the cues the cooldown doesn't allow. Returns (cues, note)."""
    if since_last_s is None:
        return c, ""
    gap = required_gap(interventions)
    if since_last_s >= gap:
        return c, ""
    urgent = {k: v for k, v in c.items()
              if k in ("respond", "safety") or (k == "deescalate" and v == "strong")}
    return urgent, (f"cooldown {since_last_s:.0f}/{gap:.0f}s" if len(urgent) < len(c) else "")


DECIDE_SYSTEM = (
    "You are the judgment of a couples counselor who is sitting with two partners while they "
    "talk to EACH OTHER. A good counselor is mostly silent: couples need room to talk, pause, "
    "disagree and repair on their own, and an interruption that isn't needed breaks their flow. "
    "Speaking up when it wasn't needed is a much worse mistake than staying quiet a bit too long. "
    "Choose hold unless the newest lines clearly call for one of the listed moves:\n"
    "- reflect: one partner made a real bid (a feeling or need) and the other brushed past it or "
    "got defensive, OR an important point just clearly landed and is worth naming.\n"
    "- deescalate: the exchange is heating up (interrupting, talking over each other, raised "
    "voices, blame, contempt, defensiveness, shutting down). Voice signals are measured against "
    "each person's own normal; voices rising for both people while the words get sharper or "
    "terser is heating up, but excited or happy energy is not.\n"
    "- rebalance: one partner has done nearly all the talking, or the other has gone quiet / "
    "flat / withdrawn.\n"
    "- close: they are explicitly wrapping up the conversation.\n"
    "- safety: someone describes being hurt, threatened or afraid of their partner (not jokes "
    "or figures of speech).\n"
    "Ordinary disagreement, calm turn-taking, problem-solving, logistics, jokes and mild "
    "frustration are hold. Reply with JSON only: "
    '{"action": "<one of the allowed actions>", "why": "<= 15 words"}'
)


def _signals(f: dict[str, Any], c: dict[str, str]) -> str:
    st = f["talk"]
    share = ", ".join(f"{p} {round(v * 100)}%" for p, v in st["share"].items())
    bits = [f"talk share ({st['unit']}): {share}"]
    for k in ("criticism", "contempt", "defensive", "stonewall", "overlap", "loud", "bursts",
              "missed_bids", "landed"):
        if f.get(k):
            bits.append(f"{k}={f[k]}")
    if f["silent_partner"]:
        bits.append(f"{f['silent_partner']} has said nothing recently")
    if f.get("affect") and f["affect"]["text"]:
        bits.append("voice (vs each speaker's own baseline): " + f["affect"]["text"])
    bits.append("cues: " + ", ".join(f"{k} ({v})" for k, v in c.items()))
    return "; ".join(bits)


async def _ask_model(lines: list[dict[str, Any]], fresh_from: int, f: dict[str, Any],
                     c: dict[str, str], partners: list[str]) -> dict[str, Any]:
    allowed = ["hold"] + [k for k in c if k not in ("respond", "checkin")]
    out = []
    for i, l in enumerate(lines):
        mark = "  " if i < fresh_from else "> "
        out.append(f"{mark}{l['speaker']}: {l['text']}")
    user = (f"Partners: {' and '.join(partners) or 'two people'}\n"
            f"Allowed actions: {', '.join(allowed)}\n"
            f"Signals: {_signals(f, c)}\n"
            "Transcript (oldest first; lines marked > are new since the counselor last spoke; "
            "speaker labels come from voice ID and may be wrong; '(overlapping)' means both "
            "talked at once):\n" + "\n".join(out))
    reply = await _llm.chat(DECIDE_SYSTEM, user, max_tokens=60, timeout=LLM_TIMEOUT_S)
    obj = _llm.parse_json_object(reply)
    act = str(obj.get("action") or "").strip().lower().replace("-", "").replace("_", "")
    act = {"deescalation": "deescalate"}.get(act, act)
    if act not in allowed:
        act = "hold"
    return {"action": act, "why": " ".join(str(obj.get("why") or "").split())[:140]}


REASONS = {
    "respond": "spoken to by name",
    "safety": "possible safety concern",
    "deescalate": "the exchange is escalating",
    "rebalance": "one person is doing most of the talking",
    "reflect": "a point to reflect back",
    "checkin": "a long pause",
    "close": "wrapping up",
}
# Without the model only these act (strong cues, never a weak guess).
_HEURISTIC_ORDER = ("safety", "respond", "deescalate", "rebalance", "checkin")


async def decide(lines: list[dict[str, Any]], *, partners: list[str], fresh_from: int = 0,
                 since_last_s: float | None = None, interventions: int = 0,
                 quiet_s: float = 0.0, use_model: bool = True,
                 history: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    f = features(lines, fresh_from, partners, history)
    c_all = cues(f, quiet_s)
    c, gate_note = gate(c_all, since_last_s, interventions)
    base = {"talk": f["talk"], "signals": {k: f[k] for k in (
        "criticism", "contempt", "defensive", "stonewall", "overlap", "loud", "bursts",
        "missed_bids", "landed", "dominant", "dominant_share", "silent_partner", "acoustic",
        "withdrawn")},
        "cues": c_all, "gate": gate_note,
        "affect": (f["affect"] or {}).get("text", ""),
        "affect_detail": (f["affect"] or {}).get("per", {})}

    def result(action: str, via: str, why: str = "") -> dict[str, Any]:
        return {**base, "action": action, "speak": action in SPEAK, "via": via,
                "reason": why or REASONS.get(action, "")}

    if not c:
        return result("hold", "cooldown" if gate_note else "prefilter",
                      gate_note or "nothing calls for the counselor")
    if "respond" in c:
        return result("respond", "prefilter")
    if "checkin" in c:
        return result("checkin", "prefilter")
    if use_model:
        try:
            m = await _ask_model(lines, fresh_from, f, c, partners)
            # A safety cue the model waves off still shapes the framing if
            # anything else is said, but doesn't force a turn on its own.
            return result(m["action"], "llm", m["why"])
        except _llm.LocalLLMUnavailable as e:
            log.info("counsel: model unavailable (%s); heuristic only", e)
    for k in _HEURISTIC_ORDER:
        if c.get(k) == "strong":
            return result(k, "heuristic")
    return result("hold", "heuristic", "only weak cues and no model")


def _partners(raw: Any) -> list[str]:
    out: list[str] = []
    if isinstance(raw, list):
        for p in raw[:2]:
            n = " ".join(str(p or "").split())[:40]
            if n and n.lower() not in (x.lower() for x in out):
                out.append(n)
    return out or ["Jason", "Katie"]


def _num(v: Any, default: float | None) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return default
    return x if x >= 0 else default


router = APIRouter(prefix="/api/voice/counsel")

# Warm the speech-emotion model when a session starts: the GPU worker loads
# on first use (~3.7-4.3 s) and the first real clip would miss the 2 s affect
# budget. One second of silence through /emotion makes alice-voice-gpu load
# it; its own idle reaper (5 min) still unloads it, nothing pins it here.
WARM_CLIP_S = 1.0
WARM_DEDUPE_S = 30.0
_warm_lock = threading.Lock()
_warm_state = {"running": False, "at": 0.0}


def _warm_emotion() -> None:
    from . import gpu_voice as _gpu
    from .voice import wav_bytes

    t0 = time.perf_counter()
    try:
        _gpu.emotion(wav_bytes([0.0] * int(16000 * WARM_CLIP_S), 16000))
        log.info("counsel: speech-emotion model warm (%.1f s)", time.perf_counter() - t0)
    except _gpu.GpuVoiceUnavailable as e:
        log.info("counsel: speech-emotion warm skipped (%s)", e)
    except Exception as e:  # never surfaces: warming is best-effort
        log.warning("counsel: speech-emotion warm failed: %s", e)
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
    (start or (lambda fn: threading.Thread(target=fn, name="counsel-warm", daemon=True).start()))(_warm_emotion)
    return "started"


@router.post("/warm")
async def counsel_warm() -> JSONResponse:
    """Fire-and-forget: returns at once, the load runs in a thread."""
    return JSONResponse({"ok": True, "warm": warm()}, status_code=202)


@router.post("/decide")
async def counsel_decide(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="json body required")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="json object required")
    lines = clean_lines(body.get("lines"))
    return JSONResponse(await decide(
        lines,
        partners=_partners(body.get("partners")),
        fresh_from=first_fresh(lines),
        since_last_s=_num(body.get("since_last_s"), None),
        interventions=int(_num(body.get("interventions"), 0) or 0),
        quiet_s=_num(body.get("quiet_s"), 0.0) or 0.0,
        history=clean_history(body.get("history")),
    ))
