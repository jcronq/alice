# How far out each passage of a page may go

A vault page collects notes from different people and for different ears. So the ring ([`note_owner.md`](note_owner.md)) stands with
each passage. Code: `src/core/passages.py`, tests: `tests/test_passages.py`.

## The page

Its frontmatter counts for all of its text that has no mark of its own:

```yaml
ring: contributors
```

**A page without `ring:` is closed**: nothing of its unmarked text is shown to anybody outside the house.

## The passage

A callout. Obsidian shows it as a box with the first line as its title:

```markdown
> [!told] friends · by pat · 2026-12-30 · 20261230-101500-keyboard
> The new layout is out for testing.
>
> - It learns from what you type.
> - It works without a connection.
```

| Part of the first line | What can stand there |
|---|---|
| ring | `personal`, `parents` (or `home admins`), `home`, `family`, `friends`, `contributors`, `public`. For what was said to stay between the two: `between us` |
| `by` | the id of whoever told it; several: `pat + sam`; nobody (a program, a job): `nobody`; can't be told: `somebody unknown` |
| day | `2026-12-30`, or `undated` |
| note | the note it came from: letters, digits, `-`, `_`, `.`; no spaces |

- The parts are separated by ` · ` (space, middle dot, space), all four, in this order, nothing after them.
- **Every line begins with `>`**, empty ones too. Lists, headings, tables and code go in like this as well.
- A blank line (without `>`) before and after. Two passages never touch.
- It stands at the edge of the page: not in a list, not in another quotation, not in a code block.

A passage with a mark goes by its mark, also if the page is in another ring, further in or further out.

## Several rings on one page

Give the page the ring of its **most private** unmarked text, or none, and mark what may go further out. Then something that is forgotten stays closed.
Headings and the title count as unmarked text: they are shown only to whoever may know the page's ring.

```markdown
---
title: Keyboard
ring: contributors
---

# Keyboard

The model is trained every night on the machine in the cellar.

> [!told] friends · by somebody unknown · undated · by-hand
> Version 1.2 is out. It suggests whole phrases.

> [!told] parents · by nobody · 2026-12-29 · 20261229-180000-costs
> What the training costs in electricity.
```

## In doubt it is closed

| What is found | How it counts |
|---|---|
| a mark that can't be read (a part missing, a ring that isn't one) | nobody gets to see the passage |
| a mark in a list, in a quotation, in the middle of a line | the same, for the whole paragraph |
| a line stuck to the end of a passage, without a blank line | the inner one of the passage's and the page's ring |
| a mark in a code block | it can only close, not open |
| two `ring:` lines in the frontmatter | the inner one |
| a heading or line with `(pat, home)` behind it, as filing wrote them before | only inwards; on a page without a ring it stays closed |
| in `dailies/` | each line by who told it and the ring behind it: `- released it (pat, friends)`, or `(system, friends)` if nobody did; without both, closed |

## Checking and writing

```
PYTHONPATH=src python3 -m core.passages PAGE.md …      # each passage with its lines and ring; exit 1 if a mark can't be read
```

```python
from core.passages import block, read, widens
block(text, NoteFields(of=("pat",), ring="friends"), day="2026-12-30", note="20261230-101500-keyboard")   # the passage with its mark
read(page_text)          # every passage: text, fields, ring, first and last line, marked, broken
widens(before, after)    # why an edit would let something out, or ""
```

`block` quotes each line and takes out what looks like a mark in the text itself, so nothing that somebody has said can open its own passage.

## Who writes them

Off unless `"memory_worker": {"mark_passages": true}` in `alice.config.json`; it counts from the next run. Then (`src/alice_thinking/filing.py`):

- **The memory worker** puts each note it adds to a page into a passage of its own. The page's own ring stays as it is. Heading: only the day; the note's name
  stands in the mark. What is personal still gets a page of its own beside one of other people.
- **Thinking**, when she files, uses a command that does the same: `python3 -m alice_thinking.filing NOTE --page SLUG` or `--new FOLDER/SLUG`. After each wake code looks at the
  pages she has named in her calls: text she has added by hand to an open page, a mark no note stands behind, a ring moved outwards, a page she has opened herself.
  All that is closed to outside the house (`parents`); `passages_closed` in the log names the pages. A page she changes in a shell loop without naming it isn't seen.
- **A daily line** always ends with a name and the ring.

Whether on or off: splitting a page can't cut a passage; merging two pages keeps each passage's ring, and a page's own ring only moves inwards; what is combined from two pages (stage D)
leaves out the passages meant for fewer people than the page; an edit with Alice's file tools that would let something out is refused.
