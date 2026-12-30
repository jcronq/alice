# Whose a note is

Every note carries who it came from, in what setting, and how far out it may go. Alice's lookups go by it:
[who is shown which note](#who-is-shown-which-note).

| Field | Says |
|---|---|
| `of` | The person's principal id; `system` when nobody was behind it; `unknown` for somebody Alice couldn't tell. A list if there were several. |
| `heard` | `alone`, `group`, `call`, `voice`, `game` or `system`. In the vault it can be a list. |
| `group` | Which group: the Signal group id, or `channel:<id>` on Discord. |
| `ring` | How far out it may go (below). |
| `between_us` | They said it is between them and Alice. Then `ring` is the innermost, and `confidential: true` stands beside it, by which `outbound_privacy` knows a confidence. |

`principal:` (the display name, on notes from the game) is as before.

## The rings

`src/core/note_rings.yaml` holds them in order, with a sentence and two examples each: personal, parents, home,
family, friends, contributors, public. Somebody in a ring may see the notes of that ring and of every ring further
out; `personal` is only for the person in `of`. Another ring can be put in anywhere in that file. Notes store the
name, never the position.

* The model chooses the ring (`append_note`), and code checks it. None, or one that isn't in the list, is
  `personal`; for a note of `system` or `unknown` it is `parents`.
* `between_us: true` makes it personal, whatever ring was given.
* A ring only moves inwards. An edit of a note or a vault page with Alice's file tools, or a job's, that would move
  it out is refused, as is one that takes `between_us` off or gives something personal to somebody else. An old note
  counts as `parents` here.
* Outwards only for the person in `of`, or all of them if there are several, by saying so to Alice; what is of `system`, for the
  owner ([`passages.md`](passages.md#further-out)). What is of `unknown` can't be moved out.

## Who sets the others

Code, from the running turn: `src/alice_speaking/note_owner.py`. The model can't choose them; a tag with a line
break in it, or a note written as a file with its own `of:`, changes nothing.

| How a note comes in | `of` | `heard` |
|---|---|---|
| Signal, direct | who wrote | `alone` |
| Signal group, Discord channel | who wrote | `group`, with `group` |
| Discord direct, mail, another Alice | who wrote | `alone` |
| Command line | whose socket it is; the owner for an agent of the owner's | `alone` (`voice` and `unknown` if it was spoken) |
| Console, typed | who is signed in; `unknown` for a message from CozyHem | `alone` |
| Console, spoken | the recognised voice, also "probably"; `unknown` for a voice nobody knows, one too short to tell, or several at once; who is signed in if voice ID is off | `voice` |
| Phone call | the same, by the voice. On a call that the console calls private, a word too short to tell is his whose phone it is | `call` |
| Minutes of a call | whose phone it was | `call` |
| Text conversation of a local app | whose it is | `alone` |
| The game | who owns the account | `game` |
| Conversation gone quiet (flush) | everybody who spoke in it since the last flush | as they were |
| Job, its result, its markers and its pending-verify note | as the turn that started it | the same |
| A turn in a copy of her session (`session_fork.md`) | as that turn, also when its record comes back | the same |
| A conversation's own session (`talk_session.md`), from the first page to its record | whose phone it is; the voice, once somebody speaks | `call` |
| Surface, emergency, GitHub watcher, dispatcher, state-db backup and check | `system` | `system` |
| Anything nobody told the code about | `unknown` | `system` |

If somebody else's message comes into a running turn, both are listed. `Write` and `write_file` into `inner/notes/`
are stamped after the fact, in jobs too.

What is said is noted like what is written, on a private call too ([signal_calls.md](signal_calls.md#what-she-notes-from-a-call)). Only a Fireside
talk leaves nothing. A job begun in a private conversation leaves no pending-verify note, and its markers say nothing of whose it was.

## On the way into the vault

* A new vault note gets the note's fields. Splitting, merging and combining notes keeps them and lists everybody.
* Nothing goes on a page that more people may see than it (`NoteFields.may_go_on`; a page without fields counts as
  `parents`): a `Target:` note then becomes a note of its own beside the page, with a link. With `memory_worker.mark_passages`
  it stays on the page, as a passage with a ring of its own, unless it is personal. The other way round it goes
  on, and the page keeps its ring. What is personal never becomes part of a note of other people, nor of a page without `of`.
* Two notes are merged only if they are in the same ring, an old one only with an old one. A new note made of two gets the
  innermost ring, that of its marked passages too; personal ones of different people aren't combined.
* Nor does the name of a note stand where more people may see it: loose notes aren't linked from such a page, and it isn't
  told that one of them corrects it.
* Behind a line in a daily or a section heading stand the name (unless it is the owner's) and always the ring:
  `(pat, home)`, `(home)`, `(personal)`, `(pat, between us)`. A line without a ring is an old one.
* An event carries `heard`, `ring`, `between_us` and `confidential` beside its `subject`, and what was said in `data.text`.
  The memory worker and thinking both write it with `src/alice_thinking/note_event.py`, together with its line in the daily.
* A page without `of` stays without it when something is added: with only the new name on it, it would look like that
  person's. If the page has one and the addition doesn't, `unknown` joins the list.
* An event's `subject` is the one person of the note. Otherwise it is `unknown`, never silently the owner. With
  several people they stand in the event's `of`.
* Thinking, when it drains instead of the memory worker, is told the same in its prompt
  (`src/alice_thinking/prompts/prelude.md`). There it is an instruction: code doesn't check its edits.

* With `memory_worker.mark_passages`, a note that goes onto an existing page keeps a ring of its own there: [`passages.md`](passages.md).

## Who is shown which note

This holds for the automatic lookup, `search_notes` and `read_memory` (`src/alice_speaking/retrieval/readers.py`). Whether a turn may look
anything up at all is decided as before, by `cue_runner.private_principals`. Of what is found, a note is shown only if **everybody** who reads or
hears the answer may know it:

| The note | Who may know it |
|---|---|
| without `of`, `ring` or `between_us` (an old one) | everybody who could look it up before |
| `personal`, or between us | only the people in `of` |
| any other ring | the people in `of`, and everybody whose ring is that one or further in |

* **Whose ring is which** is in one setting, read for every turn: `"people_rings": {"sam": "home"}` under `speaking`. Who isn't in it: the owner and the
  `private_principals` are `parents`, an agent has the ring of the person it acts for, and everybody else has none and knows only what is `public`. A ring
  that doesn't exist counts as none. **A ring alone opens the lookup to nobody.**
* **Who reads the answer** is told by the turn, never by the model. In the console it is whose chat it is and who spoke. Somebody who can't be named also
  counts, and then only `public` notes are left beside the old ones: a voice nobody enrolled, a group, a call that isn't private, table
  mode, a message typed in CozyHem. If somebody else's message joins the turn, they read too. A job keeps the readers of the turn that started it.
* **Alice's own turns** (a thought, an alarm, a job nobody asked for) have no readers and see everything, `search_notes` included.
* Alice reads "2 notes are somebody else's", without titles, and that it is only for her to know.
* In a daily and in `events.jsonl` single lines are left out, by their mark and their fields.
* The index (`inner/state/cortex-index.db`) carries the fields. It is built again by itself on the first start after the update. What counts is the note
  as it stands now; the index only for one that can't be read where it was.

**What this doesn't cover.** `Read`, `Grep` and the shell open any file. In turns for other people they are closed by
[other_people.md](other_people.md) if that is switched on; between the owner and the `private_principals` there is only what Alice is told. What she has seen in one
person's turn stays in her session, too. And a section somebody added to an old page is shown with the page.

## What stays without

Old notes: nobody guesses. Notes written by a shell command, by a pi harness's own file tool, or by thinking and
CozyLobe themselves. What Alice notes down in one person's turn from something she saw in another (unseen group messages, the
summary of a condensed session) stands under the person whose turn it is, or under nobody.

`scripts/count_note_owners.py` counts notes with and without the fields. It reads only, and prints no names.
