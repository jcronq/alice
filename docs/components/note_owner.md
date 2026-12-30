# Whose a note is

Every note carries who it came from and in what setting, so that notes can later be shown by person.
**It only records.** Nothing is hidden, refused or locked by it.

| Field | Says |
|---|---|
| `of` | The person's principal id; `system` when nobody was behind it; `unknown` for somebody Alice couldn't tell. A list if there were several. |
| `heard` | `alone`, `group`, `call`, `voice`, `game` or `system`. In the vault it can be a list. |
| `group` | Which group: the Signal group id, or `channel:<id>` on Discord. |

`principal:` (the display name, on notes from the game) is as before.

## Who sets them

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

A job begun in a private conversation leaves no pending-verify note, and its markers say nothing of whose it was.

## On the way into the vault

* A new vault note gets the note's fields. Splitting, merging and combining notes keeps them and lists everybody.
* A line in a daily, or a section added to a page, names the person unless it is the owner's own.
* A page without `of` stays without it when something is added: with only the new name on it, it would look like that
  person's. If the page has one and the addition doesn't, `unknown` joins the list.
* An event's `subject` is the one person of the note. Otherwise it is `unknown`, never silently the owner. With
  several people they stand in the event's `of`.
* Thinking, when it drains instead of the memory worker, is told the same in its prompt.

## What stays without

Old notes: nobody guesses. Notes written by a shell command, by a pi harness's own file tool, or by thinking and
CozyLobe themselves. What Alice notes down in one person's turn from something she saw in another (unseen group messages, the
summary of a condensed session) stands under the person whose turn it is, or under nobody.

`scripts/count_note_owners.py` counts notes with and without the fields. It reads only, and prints no names.
