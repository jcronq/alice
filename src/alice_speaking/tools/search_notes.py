"""``search_notes``: Alice looks something up in her own notes.

The notes are private. The tool only runs in a turn whose reply is read by
people who may see them, which is the same decision the automatic lookup makes
(:mod:`alice_speaking.retrieval.cue_query`): the daemon answers it through
``may_see_notes`` for the turn that is running now. Everywhere else the tool
says that it isn't available and searches nothing. In a group turn driven by a
guest the daemon's tool gate refuses the call before it gets here. A note that may not be known to everybody
who reads the reply is left out (:mod:`alice_speaking.retrieval.readers`).
"""

from __future__ import annotations

from typing import Any, Callable, Iterable

from claude_agent_sdk import SdkMcpTool, tool

from core.config.personae import Personae, placeholder as placeholder_personae

from ..infra.config import Config
from ..retrieval import note_search
from ..retrieval.readers import Sight, closed

MaySeeNotes = Callable[[], bool]
#: Is the running turn a private one on the phone? Then no log says which notes were found.
IsPrivate = Callable[[], bool]

REFUSAL = (
    "Not available in this conversation: the notes are private, and not everyone "
    "who may read the reply is known to be allowed to see them. Nothing was "
    "searched. Answer without them, and don't look for them another way."
)


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _dates(hit: note_search.NoteHit) -> str:
    if hit.updated and hit.updated != hit.created:
        return f"{hit.created or '?'}, updated {hit.updated}"
    return hit.created or "no date"


def render(query: str, result: note_search.SearchResult, vault: Any) -> str:
    if result.outcome == "no_words":
        return "Nothing to search for: use a few specific words you'd expect in the note."
    if result.outcome == "unavailable":
        return (
            "The note search isn't working right now, so nothing was searched. "
            f"This doesn't mean there is no note. Grep in {vault} still works."
        )
    stale = (
        f"\n(The index is from {result.stale_since}; newer notes are missing.)"
        if result.stale_since
        else ""
    ) + (f"\n{result.left_out}" if result.left_out else "")
    if not result.hits:
        return (
            f"No note fits {query!r}. Try once with other words the note might use, "
            f"or say you have nothing written down about it.{stale}"
        )
    parts = ["Best match first. These matched on words, so some may be off the subject."]
    if result.self_study:
        parts.append("They are from the pages about your own memory, not from the everyday notes.")
    for n, hit in enumerate(result.hits, start=1):
        parts.append(f"{n}. {hit.title} ({_dates(hit)})\n   {hit.path}")
        parts.extend(f"   > {line}" for line in hit.lines)
    parts.append(f"Read the file for the whole note.{stale}")
    return "\n".join(parts)


def build(
    cfg: Config, *, may_see_notes: MaySeeNotes, personae: Personae | None = None,
    is_private: IsPrivate = lambda: False, on_found: Callable[[Iterable[str]], None] = lambda paths: None,
    sight: Callable[[], Sight] = closed,
) -> list[SdkMcpTool[Any]]:
    agent = (personae or placeholder_personae()).agent.name

    @tool(
        name="search_notes",
        description=(
            f"Search {agent}'s own notes and get the best matches: title, date, the "
            f"passage that fits and the file to read. Use it before answering when a "
            f"message leans on something from before, or before stating a fact about "
            f"the person, their house or their projects. Search with 2 to 6 words the "
            f"note itself would contain, not the person's phrasing. At most two "
            f"searches per message. Pages in which {agent} studies her own memory and thinking "
            f"are apart: they come up only if nothing else fits, or with self_study."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Words expected in the note"},
                "limit": {
                    "type": "integer",
                    "description": (
                        f"How many notes (default {note_search.DEFAULT_LIMIT}, "
                        f"at most {note_search.MAX_LIMIT})"
                    ),
                },
                "self_study": {
                    "type": "boolean",
                    "description": "Search only the pages about her own memory and thinking (default false)",
                },
            },
            "required": ["query"],
        },
    )
    async def search_notes(args: dict) -> dict:
        if not may_see_notes():
            return _ok(REFUSAL)
        query = str(args.get("query") or "").strip()
        try:
            limit = int(args["limit"])
        except (KeyError, TypeError, ValueError):
            limit = None
        cue_cfg = cfg.speaking.get("cue_runner") or {}
        result = await note_search.search_notes(
            query, {**cue_cfg, "observability": False} if is_private() else cue_cfg,
            mind_dir=cfg.mind_dir, limit=limit, sight=(seen := sight()),
            self_study=args.get("self_study") is True or str(args.get("self_study")).lower() == "true",
        )
        # Someone else may have joined the conversation during the search.
        if not may_see_notes() or sight().readers != seen.readers:
            return _ok(REFUSAL)
        on_found([str(hit.path) for hit in result.hits])
        return _ok(render(query, result, cfg.mind_dir / "cortex-memory"))

    return [search_notes]


__all__ = ["MaySeeNotes", "REFUSAL", "build", "render"]
