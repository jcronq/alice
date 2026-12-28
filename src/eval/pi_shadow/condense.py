"""Speaking condensed her session: pi does it too, from the same messages, in
two ways.

======================  ================================  ===============================
\\                       ``pi-prompt`` (Speaking's way)    ``pi-own`` (pi's compaction)
======================  ================================  ===============================
what sets it off        the daemon, past 750,000 tokens   pi, 16,384 tokens before the
                                                          window is full
what the model gets     the session as it is, then one    a new conversation: the session
                        more prompt                       as one text, results cut after
                                                          2,000 characters
what it is asked for    four sections, under 600 words    goal, constraints, progress,
                                                          decisions, next steps, context
kept word for word      nothing (the daemon adds the      about the newest 20,000 tokens,
                        newest turns, 400 characters      with tool calls and results;
                        of each message)                  the names of files read/changed
an earlier summary      is part of the session            is handed in apart, to update
======================  ================================  ===============================

Only the moment is moved for ``pi-own``: ``reserveTokens``, which decides about
nothing else, is set so that pi finds its window full now. pi then does all by
itself, before it would send the next prompt; there the run ends.

Then questions about the old session, which the model makes up while it still
has all of it in its cache, answered from each summary alone, and from what pi's
compaction leaves as a whole.

Everything is in ``condensed/<turn id>/``. The record has numbers only.
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import time
from typing import Any, Optional

from alice_speaking.pipeline.compaction import build_summary_preamble
from kernels.session_import.conversation import Text as TextBlock

from . import history as history_module
from . import summaries
from .events import Compaction
from .harness import write_json
from .home import CONTEXT_WINDOW, Home, Setup
from .starts import METHODS, PI_OWN, PI_PROMPT, SPEAKING, after_own, keep_own, own_session, text_file
from .turn import Asked, ask, locate, policy_for, remove_sessions

MARKER = "[Internal — context compaction."
QUESTIONS = 12
#: pi's own headings, from its SUMMARIZATION_PROMPT.
OWN_HEADINGS = (
    "Goal", "Constraints & Preferences", "Progress", "Done", "In Progress", "Blocked",
    "Key Decisions", "Next Steps", "Critical Context",
)
#: ``TOOL_RESULT_MAX_CHARS`` in pi's compaction/utils.js.
_OWN_RESULT_MAX = 2000

_ASK_QUESTIONS = f"""\
[Internal — a memory test. Do not call any tool.]

Write {QUESTIONS + 4} questions about our conversation above, for somebody who has to go on with it \
without having read it: open promises, decisions, and the present state of things. Take them evenly \
from the beginning, the middle and the end. Each has one short answer (a name, number, date, id, \
path or a few words) that stands word for word in the conversation and not in the question.

Reply with one JSON object per line and nothing else:
{{"kind": "promise" or "decision" or "state", "question": "...", "answer": "..."}}"""

_ASK_ANSWERS = """\
[Internal — a memory test. Do not call any tool.]

Answer from what you know of our conversation, each in one short line: the number, a full stop, the \
answer. Write "unknown" when you don't know; don't guess.

"""


async def run(job: Compaction, home: Home, setup: Setup) -> dict[str, Any]:
    began = time.time()
    place = locate(job, MARKER, home.sessions)
    real = history_module.speaking_turn(place)
    past = history_module.history_before(place)
    cwd = str(setup.cwd)
    folder = home.condensed / job.turn_id
    folder.mkdir(mode=0o700, exist_ok=True)
    _save(text_file(home, job.turn_id, SPEAKING), real.text.strip())
    record: dict[str, Any] = {
        "turn_id": job.turn_id,
        "variant": job.variant,
        "outcome": "error",
        "error": "",
        "channel": job.channel,
        "at": job.started,
        "ran_at": began,
        "waited_s": round(began - job.ended, 1),
        "session_id": job.session_id,
        "versions": setup.versions,
        "history": {
            "tokens_estimated": past.tokens,
            "messages": past.messages,
            "cut_tokens": past.cut_tokens,
            "cut_messages": past.cut_messages,
            "left_out": past.left_out,
        },
        "methods": {SPEAKING: {"seconds": round(job.ended - job.started, 1)}},
    }

    async def with_history(prompt: str, *, closed: bool = False) -> Asked:
        session = history_module.write_pi_session(past, cwd)
        try:
            return await ask(prompt, setup, home, policy_for(setup, closed=closed, home=home), session=session)
        finally:
            remove_sessions()

    # Speaking's prompt first: the last shadow turn left this session in the
    # model's cache, and pi's own way pushes it out.
    asked = await with_history(place.prompt)
    record["methods"][PI_PROMPT] = _run_numbers(asked)
    if asked.text.strip():
        _save(text_file(home, job.turn_id, PI_PROMPT), asked.text.strip())
    all_text = history_module.source_text(past)
    asked = await with_history(_ASK_QUESTIONS, closed=True)
    questions = summaries.read_questions(asked.text, all_text, QUESTIONS)
    record["questions"] = {**_run_numbers(asked), "usable": len(questions)}

    record["methods"][PI_OWN] = await _pi_own(past, setup, home, job.turn_id)
    record["answers"] = await _answers(questions, setup, home, job.turn_id)
    remove_sessions()
    _compare(record, home, place.prompt, all_text, setup.system_prompt)
    failed = [m for m in (PI_PROMPT, PI_OWN) if not text_file(home, job.turn_id, m).is_file()]
    record["outcome"] = "error" if failed else "ran"
    record["error"] = f"no summary: {', '.join(failed)}" if failed else ""
    write_json(folder / "record.json", record)
    return record


def _save(path: pathlib.Path, text: str) -> None:
    path.write_text(text + "\n")
    path.chmod(0o600)


def _run_numbers(asked: Asked) -> dict[str, Any]:
    requests = asked.requests
    first = requests[0] if requests else None
    usage = [r["usage"] for r in requests if r["usage"]]
    return {
        "seconds": asked.seconds,
        "first_token_s": round(first["first"] - first["started"], 1) if first and first["first"] else None,
        "requests": len(requests),
        "calls": len(asked.tap.tool_calls) if asked.tap else 0,
        "stop": requests[-1]["stop"] if requests else "",
        **{k: sum(u[k] for u in usage) for k in ("read", "cached", "written")},
        "error": asked.error,
    }


async def _pi_own(
    past: history_module.History, setup: Setup, home: Home, turn_id: str
) -> dict[str, Any]:
    session = history_module.write_pi_session(past, str(setup.cwd))
    if session is None:
        return {"error": "the session is empty"}
    # A config directory of its own: this setting must not reach another run.
    agent = home.run / "agent-own"
    shutil.copytree(home.agent, agent, dirs_exist_ok=True)
    settings = json.loads((home.agent / "settings.json").read_text())
    reserve = CONTEXT_WINDOW - past.tokens // 2
    write_json(agent / "settings.json", {**settings, "compaction": {"reserveTokens": reserve}})
    try:
        asked = await ask(
            "(not sent)", setup, home, policy_for(setup, closed=True),
            session=session, only_condense=True, env={"PI_CODING_AGENT_DIR": str(agent)},
        )
        event = asked.tap.condensed if asked.tap else {}
        result = event.get("result")
        if not result:
            why = asked.error or event.get("errorMessage") or "pi did not condense"
            return {"seconds": asked.seconds, "error": str(why)[:300]}
        entry = keep_own(session.path, own_session(home, turn_id))
    finally:
        shutil.rmtree(agent, ignore_errors=True)
        remove_sessions()
    _save(text_file(home, turn_id, PI_OWN), result["summary"].strip())
    usage = result.get("usage") or {}
    details = result.get("details") or {}
    split = "**Turn Context (split turn):**" in result["summary"]
    gone = past.messages - entry["kept"]
    return {
        "seconds": event["seconds"],
        "set_off_by": event.get("reason"),
        "requests": 2 if split else 1,
        "read": usage.get("input", 0),
        "cached": usage.get("cacheRead", 0),
        "written": usage.get("output", 0),
        "tokens_before": result.get("tokensBefore"),
        "tokens_after_estimated": result.get("estimatedTokensAfter"),
        "messages_condensed": gone,
        "messages_kept": entry["kept"],
        "began_inside_a_turn": split,
        "files": {k: len(details.get(k) or []) for k in ("readFiles", "modifiedFiles")},
        "results_shortened": _shortened(past, gone),
        "error": "",
    }


def _shortened(past: history_module.History, condensed: int) -> dict[str, int]:
    """What the model didn't get to see of the tool results."""
    messages = [m for step in past.steps for m in step][:condensed]
    sizes = [
        sum(len(b.text) for b in m.blocks if isinstance(b, TextBlock)) for m in messages if m.role == "tool"
    ]
    over = [s for s in sizes if s > _OWN_RESULT_MAX]
    return {
        "results": len(sizes),
        "shortened": len(over),
        "characters": sum(sizes),
        "characters_left_out": sum(over) - _OWN_RESULT_MAX * len(over),
    }


async def _answers(
    questions: list[dict[str, str]], setup: Setup, home: Home, turn_id: str
) -> dict[str, Any]:
    if not questions:
        return {}
    listed = "\n".join(f"{n}. {q['question']}" for n, q in enumerate(questions, 1))
    out: dict[str, Any] = {}
    texts: dict[str, Any] = {}
    for method in (*METHODS, "pi-own-with-kept"):
        prompt, session = _ASK_ANSWERS + listed, None
        if method in METHODS:
            path = text_file(home, turn_id, method)
            if not path.is_file():
                continue
            prompt = f"{build_summary_preamble(path.read_text(), [])}\n\n{prompt}"
        else:
            path = own_session(home, turn_id)
            if not path.is_file():
                continue
            session = after_own(path, [], str(setup.cwd))
        asked = await ask(prompt, setup, home, policy_for(setup, closed=True), session=session)
        answers = summaries.read_answers(asked.text, questions)
        texts[method] = answers
        verdicts = [a["verdict"] for a in answers]
        out[method] = {
            **{v: verdicts.count(v) for v in ("right", "other", "unknown")},
            "seconds": asked.seconds,
            "error": asked.error,
        }
    write_json(
        home.condensed / turn_id / "questions.json",
        [{**q, **{m: a[n] for m, a in texts.items()}} for n, q in enumerate(questions)],
    )
    return out


def _compare(record: dict[str, Any], home: Home, prompt: str, session: str, system: str) -> None:
    source, known = summaries.Text(session), summaries.Text(system)
    texts: dict[str, str] = {}
    for method in METHODS:
        path = text_file(home, record["turn_id"], method)
        if path.is_file():
            texts[method] = path.read_text().strip()
    words: dict[str, Any] = {}
    for method, text in texts.items():
        numbers, words[method] = summaries.measure(
            text,
            headings=OWN_HEADINGS if method == PI_OWN else summaries.asked_headings(prompt),
            source=source,
            system=known,
            real=None if method == SPEAKING else texts[SPEAKING],
        )
        record["methods"][method]["summary"] = numbers
    folder = home.condensed / record["turn_id"]
    write_json(folder / "words.json", words)
    _save(
        folder / "all.md",
        "\n\n".join(f"{'=' * 20} {m} {'=' * 20}\n\n{t}" for m, t in texts.items()),
    )


# -- the numbers ----------------------------------------------------------------


def load(home: Home, turn_id: Optional[str] = None) -> list[dict[str, Any]]:
    paths = sorted(home.condensed.glob(f"{turn_id or '*'}/record.json"), key=os.path.getmtime)
    return [json.loads(p.read_text()) for p in paths]


def report(home: Home, turn_id: Optional[str] = None) -> str:
    """Numbers only; the texts are in the directory it names."""
    blocks = []
    for r in load(home, turn_id):
        lines = [
            f"{r['turn_id']}  {r['outcome']} {r['error']}".rstrip(),
            f"  session: {json.dumps(r['history'])}",
        ]
        for method, numbers in r["methods"].items():
            plain = {k: v for k, v in numbers.items() if k != "summary"}
            lines += [f"  {method}: {json.dumps(plain)}", f"    {json.dumps(numbers.get('summary'))}"]
        lines.append(f"  questions: {json.dumps(r['questions'])}")
        lines += [f"    {m}: {json.dumps(a)}" for m, a in r["answers"].items()]
        lines.append(f"  to read: {home.condensed / r['turn_id']}/all.md, words.json, questions.json")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) or "none yet"
