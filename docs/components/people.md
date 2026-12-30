# One record for each person

Code: `src/core/people/` (`record.py` the file, `live.py` who and may, `edit.py` changes, `from_lists.py` moving over,
`roles.yaml` permissions and roles) · in the daemon `src/alice_speaking/domain/principals.py` · in the console
`apps/alice-console/backend/people.py`, `people_page.py` · Tests: `tests/test_people.py`, `test_people_daemon.py`, `test_people_console.py`

A person used to stand in several lists: the address book, the settings, the console's accounts, the voices. Now one
file says who somebody is, by which ways they come, what they may know (their ring) and what they may do (their roles).

**Off by default.** Without the file, or with `mode: off`, everything goes by the old lists as before.

## The file

`<mind>/config/people/people.yaml`, outside git.

```yaml
mode: off                 # off | compare | on
owner: alex               # exactly one
takes_over: robin         # optional, a home admin
people:
  alex:
    name: Alex
    ring: home admins
    home_admin: true
    ways_in: {signal: ["+15550000001"], console: alex, voice: alex}
    agents:
      typist: {ways_in: {cli: "1000"}}        # programs that speak for them
  sam:
    name: Sam
    ring: friends
    roles: [plex adder, game player]
    ways_in: {signal: "+15550000003"}
    welcomed: 2030-01-01T12:00                 # when they were told how it works
    settings: {}
  kim:
    removed: 2030-01-02                        # the id stays taken for good
agents:
  other-alice: {ring: contributors, ways_in: {a2a: other-alice}}      # of another household
roles:
  film friend: {may: [library.look, books.ask]}                       # the household's own, beside those in roles.yaml
```

- **Rings:** home admins, home, family, friends, contributors, public (the default). Notes still store the second ring
  as `parents`; both names are read. `personal` is no ring for a person.
- **Permissions** are single steps, `subject.step`. None includes another; a role lists what it holds. One that isn't in
  `roles.yaml` is closed to all but the owner.
- **Somebody new** may chat and have things looked up on the web, nothing else. **Home admins** have every role.
  `server.run` and `people.change` belong to the owner and can't be in a role.
- **How sure:** Signal and the signed-in console are `sure`. A voice, a call, an e-mail and the older gateways are
  `likely`, which isn't enough for a permission marked `big`.
- **An agent** has the roles it was given itself, and never more than its person. Only on this machine (`cli`) does it
  count as that person.
- **Addresses** are text in quotation marks, and belong to one person each.

One mistake makes the whole file count as no answer. If it is `on`, nobody is let in by it then, except the console's first
account, so that it can be mended, and an alarm still goes where the address book says. On `compare` or `off` a broken
file changes nothing. The file is read again as soon as it changes, so somebody who is removed is out with their next message or click.

## Asking it

```python
records = people.at(mind_dir)
who = records.person_of("signal", address)      # a stranger, if nobody has it
records.may(who, "game.look")                   # the answer that counts
```

`may` gives yes by the record only when it is `on`; on `compare` the owner alone gets a yes, else nobody. A place that has an
old list uses `settle(place, old, new, closed)`, which does what the mode says.

## Switching it on

1. On the host: `bin/alice-people check` says where today's lists don't agree, without names.
2. ```sh
   mkdir -m 700 -p <mind>/config/people && echo '*' > <mind>/config/people/.gitignore
   (umask 077; bin/alice-people propose > <mind>/config/people/people.yaml)
   ```
   Read it through, set `takes_over`, the rings and the roles. `propose` prints names and addresses, `mode` is `off`.
3. Mount that folder read-only into Alice's container, on top of the mind, and create the container again:
   `<mind>/config/people:/home/alice/alice-mind/config/people:ro`. **This is what keeps her from changing it.** Without it her
   file tools refuse, but a shell command gets past them; when the file is `on` and she could write it, the daemon's log says so.
   (A container that can sign in to the host over SSH can still reach the file there.)
4. `mode: compare`. The old lists still count. Each difference is one `people_differ` event (`place`, `old`, `by_record`), at
   most once an hour, with ids and never with words or addresses; the console writes it in its own log.
5. When nothing unexpected comes any more: `mode: on`.

**Back:** `mode: compare` or `mode: off`. It counts at once, without a restart. The old lists are never written to, so whoever was
removed in the record only is **let in again** by going back, unless they are taken out of the old lists too.

## Changing it

Only the owner, in the console, after a sign-in from the last five minutes: `GET /api/people`, `POST /api/people/change`
(`people_page.py`). There is no page yet. Every change is in `changes.jsonl` beside the file: when, by whom, whom, which fields.
Who the owner is can't be changed there.

## What goes by it, and what doesn't

| Goes by the record | Where |
|---|---|
| who writes, and whether they are let in: Signal, Discord, e-mail, the game, `cli` | `AddressBook.lookup_by_native`, `is_allowed`, `allowed_by_native` |
| whose console thread, whose voice (for notes and readers) | `AddressBook.lookup_by_way` |
| whom to write to by name, who there is, whom an alarm goes to | `lookup_by_id`, `all_principals`, `emergency_recipient` |
| who the owner is, also in groups and for the names in notes | `signal_group.owner_principal_id`, `note_fields.owner_names` |
| the older gateways (`ws`, viewer) | `cue_query.owners_only` |
| who may have notes looked up, and somebody's ring | `cue_query.may_see_private_notes`, `readers.ring_of` |
| whose turn it is, and which tools | `other_people._of`, `may` |
| whom she works for, in the check on what goes out | `outbound_privacy.guard._owners` |
| who may call, and who may write by program | `calls.allowed_people`, `text_talk.allowed_people` |
| console: who may sign in, who is the owner | `backend/people.py` |

**Not moved:**

- `speaking.other_people.lock` is still a switch of its own: the roles only stop somebody if it is on.
  `speaking.other_people.allow` counts while the record isn't `on`; then a role with `notes.add` or `send.request` takes its place.
  Another Alice who is let in isn't held by the lock; what she may do stands in `a2a-peers.yaml`.
- A home admin's turn isn't somebody else's turn, so nothing stops a command in it, though `server.run` isn't theirs by the
  record. She needs the shell for ordinary things in the house. To be decided before `on`.
- `may` says `needs a yes` for something big that came by voice, on a call or by e-mail, but the tools of a home admin's own turn don't
  ask it yet: such a turn has all its tools, as today. New places that ask `may` (a subject agent) are held to it.
- A stranger's voice at the owner's own console still counts as the owner's for tools.
- Which pages of the console a household account reaches (`HOUSEHOLD_ROUTES`), their keys and passwords.
- An A2A peer's key, scope, limit and filter (`a2a-peers.yaml`); only the id that comes out of it is looked up here.
- Which Signal groups she is in, and whose messages go on to another Alice (`signal.groups`, `signal.dispatch`).
- Settings that aren't rights to come in: private calls, the path of the sound, music and books on calls, kept audio.
- Recognising a voice (`speakers.json`), and on a call the quick model's "is that the caller?" (`calls/voices.py`).
- Two fixed owners of `ws` and viewer replies: `calls._person` and the outgoing check, which only say whom an answer goes to.
- The status site's own key and the viewer.
- `calls` remembers who the owner is from its start: after a change of owner, restart the daemon.
