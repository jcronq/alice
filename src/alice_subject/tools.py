"""Her tools beside those of Claude Code. None of them reaches a person."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from claude_agent_sdk import create_sdk_mcp_server, tool

from core.note_fields import checked_ring, innermost, rings

from .repo import RepoError
from .store import DECLINED, DONE, FAILED

if TYPE_CHECKING:
    from .agent import SubjectAgent

SERVER = "subject"
#: From Claude Code. A list of what there is, because new ones come with every version, and some send messages.
BUILT_IN = ("Read", "Write", "Edit", "MultiEdit", "NotebookEdit", "Glob", "Grep", "LS", "Bash", "BashOutput", "KillShell",
            "KillBash", "TaskOutput", "TaskStop", "Agent", "Task", "TodoWrite", "TaskCreate", "TaskGet", "TaskList",
            "TaskUpdate", "WebSearch", "WebFetch", "ToolSearch")
OWN = ("finish_request", "publish_change", "looked_at", "tell_household")
ALLOWED = (*BUILT_IN, *(f"mcp__{SERVER}__{n}" for n in OWN))
MAX_NEWS, NEWS_A_DAY = 300, 3
_STATES = {"done": DONE, "declined": DECLINED, "failed": FAILED}


async def gate(hook_input: Any, _id: Any, _context: Any) -> dict[str, Any]:
    """Before every tool, also those of helpers: only what is on the list."""
    name = (hook_input or {}).get("tool_name", "")
    if name in ALLOWED:
        return {}
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": f"There is no {name} for you."}}


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _no(text: str) -> dict[str, Any]:
    return {**_ok(text), "is_error": True}


def build(agent: "SubjectAgent") -> dict[str, Any]:
    @tool("finish_request", "End the request you are working on. The reason or answer is passed on to whoever asked.", {
        "type": "object", "required": ["state", "answer", "ring"], "properties": {
            "state": {"type": "string", "enum": list(_STATES)},
            "answer": {"type": "string", "description": "In plain words, as it can be passed on. Short."},
            "ring": {"type": "string", "enum": [r.name for r in rings()],
                     "description": "The tightest ring of anything in the answer. A spoiler makes it that note's ring."},
            "decision": {"type": "string", "description": "What was decided about the subject, if anything was"},
            "written_in": {"type": "string", "description": "The file in the repository where that decision stands, with branch: branch:path"},
        }})
    async def finish_request(args: dict) -> dict:
        now = agent.current
        if now is None:
            return _no("There is no request to end.")
        state, answer = _STATES.get(args.get("state", "")), str(args.get("answer") or "").strip()
        if state is None or not answer:
            return _no("It needs a state (done, declined, failed) and an answer.")
        ring = checked_ring(args.get("ring")) or rings()[0].name
        theirs = now.ring or rings()[-1].name
        if innermost(ring, theirs) != theirs:
            return _no(f"Whoever asked may only know what is out to {theirs}, and this is for {ring}. Answer without it. "
                       "You may say that there is something you can't tell them.")
        if state == DONE and str(args.get("decision") or "").strip() and agent.subject.repo:
            branch, _, path = str(args.get("written_in") or "").partition(":")
            if not path or not await agent.repo.holds(branch, path):
                return _no("That decision stands nowhere in the subject. Write it into the repository, publish it, and give "
                           "written_in as branch:path. If this request may change nothing, say in the answer what should be decided.")
        agent.finish(state, answer)
        return _ok("It is passed on. Write down what you want to keep, then stop.")

    @tool("publish_change", "Put a branch of your copy of the repository up as a draft pull request.", {
        "type": "object", "required": ["branch", "title", "text"], "properties": {
            "branch": {"type": "string", "description": "The branch in repo/, with everything committed"},
            "title": {"type": "string"}, "text": {"type": "string", "description": "What changes and why, what was tested, what wasn't"}}})
    async def publish_change(args: dict) -> dict:
        now = agent.current
        if now is None or not now.kind.changes:
            return _no("Nothing may be changed here: there is no request for it, or not from somebody who may.")
        if agent.refused(now):
            return _no("Whoever asked may not do that any more. End the request.")
        try:
            url = await agent.repo.publish(str(args["branch"]), str(args["title"]), str(args["text"]), now.kind.changes)
        except (RepoError, OSError) as exc:
            return _no(f"Not put up: {exc}")
        agent.events.emit("subject_published", request=now.id, url=url)
        return _ok(f"It is up as a draft: {url}. Name it in your answer.")

    @tool("looked_at", "Write down what you have looked into and what came of it, so that you don't do it again.", {
        "type": "object", "required": ["topic", "outcome"], "properties": {
            "topic": {"type": "string"}, "outcome": {"type": "string"},
            "again_because": {"type": "string", "description": "What had changed, if it was looked at before"}}})
    async def looked_at(args: dict) -> dict:
        topic, outcome = str(args.get("topic") or "").strip(), str(args.get("outcome") or "").strip()
        if not topic or not outcome:
            return _no("It needs a topic and an outcome.")
        before = agent.looked.same(topic)
        if before and not str(args.get("again_because") or "").strip():
            return _no(f"You looked at that on {before['day']}: {before['topic']}: {before['outcome']}. If something has changed since, "
                       "say what in again_because. Otherwise take something else.")
        agent.looked.add(topic, outcome)
        return _ok("Written down.")

    @tool("tell_household", "One or two sentences for the household's Alice, only if it changes something for them.", {"text": str})
    async def tell_household(args: dict) -> dict:
        text = " ".join(str(args.get("text") or "").split())
        if not text or len(text) > MAX_NEWS:
            return _no(f"One or two sentences, at most {MAX_NEWS} characters. The rest belongs into your vault.")
        if agent.requests.news_today() >= NEWS_A_DAY:
            return _no("That was enough for today. Write it into your vault.")
        agent.requests.news(text)
        return _ok("It will be read.")

    return {SERVER: create_sdk_mcp_server(name=SERVER, version="1", tools=[finish_request, publish_change, looked_at, tell_household])}
