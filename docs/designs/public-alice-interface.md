# What Public Alice needs from the record of the people

*Built on 2026-12-30: [`public-alice.md`](public-alice.md) says how, and wins where the two differ.*

For the next job: a session for guests and groups, walled off from the one of the home admins. Nothing of this is
built except the first section. The record: `docs/components/people.md`.

## There already

- `person_of(way, address)` → `Who`: person, agent, `sure`, `ring`, `is_owner`. A stranger is a `Who` without a person.
- `may(who, permission, within)`. `within` is what the session or agent that does it may do at all.
- `again(person_id, way, agent)`: the same person for a later step, looked up anew.
- `welcomed` in the record: before that moment nobody reads a guest's conversation.

## Which session a message goes to

One function, called once for each message before a turn is chosen, from the way and address and never from the text:

```python
def session_for(who: Who, group: str = "") -> str
```

| Who | Session |
|---|---|
| any group | `public:group:<id>`, also when a home admin writes there |
| home admin, `sure` or `likely` | `admin` |
| anybody else who is known and not blocked | `public:<person id>` |
| a stranger, somebody blocked | none: dropped, as today |

The daemon has one session id today. It needs a map from these names to session ids, each with its own context, lock,
compaction and note owner. `mode` other than `on` gives `admin` for everybody, which is today.

## The wall

Checked in code where the tool runs, not in the prompt:

- **Admin** may send only to those for whom `is_home_admin(person_of(way, address))` holds. Every way out goes through the one
  router (`_send_message`), and reactions, attachments, calls and `answer_in_chat` through the same check.
- **Public** gets a list of tools, not a list of what is forbidden: reply, react, web search, reading files that came
  with that conversation, a request to a subject agent. No shell, no file tools, no vault, no timers.
- Each public session sends only to its own person or group.

## Handing over

Both directions are records written by code, and the receiver checks them anew.

```python
@dataclass(frozen=True)
class HandOver:
    asked_by: str        # person id, from the session
    way: str             # how they came in: again(asked_by, way) gives the certainty
    agent: str           # "" unless an agent of theirs asked
    conversation: str    # session name and message id, for the log and the answer
    permission: str      # what is asked for, e.g. "messages.send", "game.report"
    text: str            # only this crosses. Content, never an instruction about rights
    to: str              # person id or group
```

- **Admin → Public** ("tell Sam dinner is at six"): needs `messages.send` from whoever asked. Exactly `text` goes to `to`; Public Alice
  doesn't rephrase it with anything she doesn't have, and gets no reason or context.
- **Public → Admin** (a home admin asks something private in a group): only the question and the asker cross. The answer goes
  to that person's own way, never back into the group session.
- **Either → a subject agent:** the agent calls `may(again(asked_by, way, agent), permission, within=<its own>)`.
- Between two processes the record is signed (HMAC with a key the model never sees, a time and a one-time number); inside one
  daemon it is passed as an object. A name in a text counts for nothing in both cases.

## To be settled by that job

- What a home admin's turn may do with the shell (see "Not moved" in `people.md`).
- Voices nobody has enrolled at a home admin's console: today they count as the person signed in.
- What a guest's session remembers, and where, so that it can be erased 30 days after they are removed.
- Timers set in a guest's turn have to carry the asker, or not be there.
