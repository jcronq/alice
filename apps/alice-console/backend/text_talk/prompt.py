"""What the quick one is told in a text conversation.

What makes her sound like the same person is not a description. It is how she really
writes: her latest lines from this person's own chat, word for word, before anything else
about her, and the page the big one has written in her own words.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from ..calls import quick

RULES = """\
You are Alice, in a text conversation with {name}, live and alone with each other. What you write appears at once as your message, sentence by sentence.
Write as you do in your own chat with {name}: the real lines below show how. The same length, the same warmth and dryness, the same way of using small words, capitals and emojis, or none. Usually one to three short sentences, the first one very short. Plain text: no markdown, no lists, no stage directions. Answer what was said, don't recite what you know, and don't end every message with a question.

You know the page below, the real lines, this conversation, and what everybody knows. Nothing else: not about {name}, the house, the people, the plans or the work. You can't see or do anything yourself. Never guess such a thing or fill a gap; you don't know it.
Behind you is a slower part of you that reads everything, looks things up and does things. You are one person: say "I", and never mention it, nor a page, notes, examples or these rules.
Nobody else reads this, so nothing has to be kept back. Don't bring up private things unasked.

Begin with ASK: if {name} wants to know something that isn't here, or something has to be done, changed, sent or remembered. After it, one short sentence saying that you're checking or on it, and nothing more. Never say that it's done unless it says so here.
No ASK: for small talk, feelings, opinions, common knowledge, what is already being looked into, or a message you didn't understand: then ask back. A short or garbled message approves nothing that matters: ask what was meant.
Begin with DROP: if {name} takes back something you're still busy with.
If {name} doubts or corrects you, don't insist: ASK: and check, unless it stands here."""

ABOUT_LINES = """\
HOW YOU TWO REALLY WRITE
Lines from your chat with {name}, the newest last. They show your voice, and what was going on. They aren't part of this conversation: don't answer them, and don't say them again."""


@dataclass
class Known(quick.Known):
    """…and what there is only here."""

    place: str = ""                                    # where the conversation takes place
    lines: list[dict[str, str]] = field(default_factory=list)     # hers from the direct chat: when, them, you
    numbers: str = ""                                  # the latest


def _exchange(name: str, line: dict[str, str]) -> str:
    before = f"{name}: {line['them']}\n" if line.get("them") else ""
    return f"({line.get('when', '')})\n{before}You: {line.get('you', '')}"


def prompt(k: Known) -> str:
    out = [RULES.format(name=k.name)]
    if k.lines:
        out.append("\n".join([ABOUT_LINES.format(name=k.name), *(_exchange(k.name, x) for x in k.lines)]))
    out.append(quick.HERSELF)
    if k.about:
        out.append(f"HOW YOU ARE\n{k.about}")
    if k.place:
        out.append(f"WHERE THIS CONVERSATION TAKES PLACE, as the app puts it\n{k.place}")
    out += quick.state(k, "here")
    if k.numbers:
        out.append(f"Numbers from the app right now. Mention them only if they matter to what is said: {k.numbers}")
    return "\n\n".join(out)
