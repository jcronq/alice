# What Public Alice knows

Behind the wall ([`public_alice.md`](public_alice.md)) a guest or a group used to meet somebody who knew nothing. With this she knows what they may know, and no more.
Code: `src/alice_speaking/wall/knows.py`, `wall/asking.py`. Tests: `tests/test_public_knows.py` (attacks), `test_public_talk.py` (twenty conversations), with an invented
vault (`public_vault.py`).

| `speaking.public_knows` | |
|---|---|
| `off` (default) | as before: she knows nothing of the notes |
| `on` | she looks things up by ring, knows what's new and what was said in the chat |
| `ask` | also: if that finds nothing, she has the admin session find it out |

It counts from the next message. The admin session's tool `answer_guest` is there whenever `speaking.public_alice` isn't `off`. Without marks on the passages
([`passages.md`](passages.md), `memory_worker.mark_passages`) there is little to know.

## Who may know what

| Who reads the answer | Gets |
|---|---|
| one guest | what is in their ring or further out, and what they alone have told her for themselves |
| a group | what the member furthest out may know. Somebody who isn't in the record: only `public` |
| home admins among themselves in a group | `family` and further out. What belongs to the house stays with the admin session |

The rings go outwards: family, friends, contributors, public. **So friends also see what is for contributors, but not the other way round.** Between the two of them
(`between_us`), and anything in `personal`, `parents` or `home`: nobody, here.

- The index holds only what is further out than the house, one list for each ring, and a question is held only against the lists that count. So "not there" and "not allowed"
  are the same empty answer, after the same work.
- Before a passage is shown, its page is looked at as it is now. A ring that was moved inwards counts at once, also for what a session has been told before: it begins anew.
- A page's title and headings are shown, and help to find something, only if they may know the page's own ring. Paths, hidden comments and links to pages that aren't theirs
  are taken out. A passage with a key, number, address or private network address in it isn't taken in at all.
- Notes that wait in `inner/notes/` count too, by their `ring`.

## What she is given

1. **Each message:** up to three passages that fit. Then the tool `look_up`, up to five.
2. **What's new:** up to ten sentences of the last three weeks, news and releases first, for each ring. Made by code, not by a model, once a day, and again when a passage from a page
   or note tagged `news` or `release` comes in. A session gets it when it begins and when it has changed.
3. **This chat:** `look_in_chat` finds what was said here, months ago too, and in no other chat. In a group only from the time the last guest joined: what was said before isn't theirs.
   Somebody counts as there since their first message, or since they were first seen among the members.
4. **How she is:** `soul/public.md`, but only word for word as the owner has approved it: `speaking.public_voice` holds the start of its SHA-256 (16 digits or more). After any change she
   goes back to the plain manner, and `public_voice_not_approved` is in the log.
5. **What she can do**, from the tools that are really there. She says "that's not mine to tell" about people and the house without looking anything up.

**Somebody joins in the middle:** before each answer it is looked up again who is there. If somebody may not hear what this session knows, nothing more is said out of it, and the message is
answered by a new one.

**A home admin in a group** is never told "that's not mine to tell": for them she hands it on to the admin session, which knows everything, and what isn't fit for
the group comes to them alone.

## Finding out (`ask`)

She says "Let me find out." and comes back later. Meanwhile a copy of the admin session gets the question: one line of text from outside, with person, chat and ring attached by code. In
that copy only the search of the notes works, without anybody's personal ones, and `answer_guest`. The other her never hears of it.

| The copy says | What happens |
|---|---|
| `tell` | the ring is checked (theirs or further out), then the outgoing check. The answer is filed as a new note with that ring, and the guest hears it. The next one finds it by looking |
| `ask_first_home`, or the answer has words about people, health, money, work or the house in it | the owner sees the exact words and says yes with a 👍, or doesn't |
| `nothing`, `refuse`, or it breaks off | nothing |

**For everything but an answer the guest hears the same sentence, ten minutes after the question.** So also while the owner is thinking about it; if he says yes later, the answer still comes.

Not asked at all, and answered at once:

- anything about people, health, money, work, children, the house or where somebody is, by the words of the question or of what they wrote themselves;
- what doesn't touch the title of a page they may know;
- more than three questions a day for a person;
- a subject that brought nothing in the last seven days, for that person and in that chat, in whatever words. Whether it was a no or there was nothing makes no difference.

Home admins (they have `ask_home`), other households' assistants and groups with a stranger in them don't have it.

## Cost

Counted on the invented vault, four characters to a token. A first message of a session: about 850 tokens more than behind the bare wall (rules 390, what's new 325, a passage or two 120);
one after that: up to 200 where something fits, else nothing. A lookup is one more step and brings 30 to 200 tokens there, at most about 1,100 with long passages. No model is asked for any of it. A question to the admin session costs a copy of it: its whole context read from the cache, once for each step (usually two or three), at most three questions a day for each person.

## What stays open

- The wrong ring on a passage is a leak that nothing here can notice. Friends hear all that is marked `friends` or `contributors`.
- `personal` is shown to whoever told it. If her own remark about somebody was filed under their name, they could read it.
- The copy that answers has the admin session's whole context. What it writes is checked by its ring, by words and by the outgoing check, if that is on.
- Somebody who joins in the half second between the last look and the message going out.

## Events

`guest_question` (person, session, whether it was asked), `guest_question_over` (how, how long), `public_voice_not_approved`. Never a text.
