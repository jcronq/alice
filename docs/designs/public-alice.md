# Public Alice, walled off from Admin Alice

One session used to hold everybody. With `speaking.public_alice: "on"` the home admins keep that session, and every guest and
every group gets one of its own that never had anything from home in it. Code: `src/alice_speaking/wall/`. Off by default.

## The sessions

| Session | For | Can reach | Where it is |
|---|---|---|---|
| `admin` | home admins, and what is nobody's: thoughts, timers, results of jobs | everything, as today; sends to home admins only | as today |
| `public:person:<id>` | one guest | the list below, and only that person | `public/sessions/<hash>/` in the daemon's state folder |
| `public:group:<id>` | everybody in one group, home admins too | the list below, and only that group | the same, one each |

**A public session can:** reply, react, search the web, read files sent to it, ask a subject agent, and hand a home admin's own words
to `admin`. **Nothing else is there**, not refused but absent: no vault, notes, soul pages, summary, shell, jobs, timers, house.
There is no automatic lookup either, for anybody; rings would allow one, but a session that can't look can't look wrongly. Opening a web page
is left out too: search results come without this machine opening a connection to an address somebody chose.

It is a small loop of its own (`public.py`), not a copy of the daemon with things taken away. It holds no reference to vault, tools or turn state.

## Where each limit is

| Limit | Enforced in |
|---|---|
| Which session a message goes to | `route.py`, before any turn begins, from the way in and the record of people, never from a text |
| What a public session has | `harness.py`: the harness is started with this list of tools; a gate before every call checks name and file again; the process is in a box of the kernel (Landlock, seccomp) in which vault, home folder, other sessions and local ports don't exist |
| Whom a session can write to | `out.py`, asked by the one outbox and by the Signal client itself. Who speaks is a context variable that starts as `admin`, so code that forgets it can reach home admins only |
| Programs of the admin session, its jobs, files they leave | the Signal door (`infra/signal_door.py`): the only way to signal-cli. It lets through what the daemon signed, and unsigned only messages to home admins. Before that, `shell.py` recognises commands that send, and says what to do instead |
| What crosses | `handover.py`: `HandOver`, a record made by code: who asked, by which way, where, the text, to whom. Checked by the receiver: the person is looked up again |

**Pi:** the same list, gate and box, with Pi's own discovery of files switched off. If the box or the gate can't be set up, no public session
starts, on either harness.

## What happens to what comes in

| Event | Goes to |
|---|---|
| Signal, e-mail, Discord or console, from a home admin, alone | `admin`, as today |
| the same from a guest | their session |
| from a stranger, or somebody blocked or removed | dropped, as today |
| any message in a group | that group's session. Whether it gets a turn is decided as today (`signal_group.decide`); what isn't addressed is kept there as context |
| a call, or a conversation through a program on this machine | home admins only: a call is a copy of the admin session. Guests can't call until there is a public one |
| the game's chat | a home admin's account: `admin`. Anybody else: their session |
| another Alice | her session, as an agent of her household. Nothing in it can act |
| a finished job, a timer, a thought | `admin`. It belongs to whoever asked for it; if that is nobody, nothing of it can leave |
| a result from a subject agent | the session that asked. Requests from public sessions are kept apart from those of `admin` |
| the record of people is broken, off, or doesn't know | the owner by the old address book: `admin`. Everybody else: "Not right now." once an hour, no turn |

## An order in a group

The home admins work from groups. So nothing they write there is refused; it takes one step more:

1. The message goes to the group's session, which is small and answers in seconds, also while `admin` is busy.
2. If it needs home, she calls `ask_home(say, for)`: `say` appears in the group at once ("On it." or "That's private, I'll send it to you.").
   `for` is `work` or `private`.
3. **Code** takes that person's own messages of this turn, word for word, with the files they sent, and hands them to `admin`. Nothing the group's session
   wrote crosses, so nobody in the group can put words into an order. In anybody else's turn it does nothing, and a 👍 isn't words either.
4. `admin` gets it as a turn of that person, alone with them, joining a running turn of theirs like any message. It says from which group it came. What "that" refers to
   it can read (`read_outside`), as text from outside.
5. The answer: `send_message` goes to them directly. `hand_over(to="group", text)` goes into that group, word for word. Jobs begun there remember the group,
   so their results can go back the same way. No notes are put before her for such an order; she can still search.

**From private notes to the group.** If a turn has looked into notes or private files, or a job or a copy of her whose result it has, or if an order has joined
a turn about something else, `hand_over` to anybody outside doesn't send. Code sends the exact text to whoever asked,
alone: "👍 or *yes*, and this goes to …". Their 👍 on it, or that one word, sends exactly that text; nobody else's counts, and a changed draft needs a new one.
The model can also ask for this step itself. It can't skip it.

## Handing over from admin

Text and recipient, nothing else: no reason, no files. It needs somebody who asked and has `messages.send`; a thought or timer of nobody can't.
The outgoing privacy check reads it as today. The public session learns only that it said this. A text that contains instructions reaches a session that can do nothing.
At night it waits until morning unless they are talking with her right now.

## Looking at guests

`read_outside(who)` in `admin`, for a home admin's turn only: what was said in a session, marked as text from outside. Lines of a guest from before the time of their
welcome are left out, and strangers' lines always. Nothing comes by itself: group talk is no longer put before her next turn.

## A request to a subject agent

It carries the person from the session. From a group it also carries the ring of the member furthest out, and the agent answers for that ring: otherwise a home admin's
question would bring an answer for home admins into the group. A member who can't be told counts as public. If somebody further out has joined by the time the
answer comes, it isn't told. The answer is outside text for the public session.

## Failing

A turn that breaks off is tried once more, then: "Not right now." While the record can't be read, messages wait for it for up to six hours. The messages are kept until they are answered, so a restart loses none; each session goes on in its own.
Two people writing at once: one session, one turn at a time, each turn of one person. Sessions run beside each other, three at most.
A session above 60,000 tokens begins anew with the last 20 lines, taken by code. Nothing is ever condensed into `admin`.
Thirty days after somebody is removed their session is deleted.

## The switch

`speaking.public_alice`: `off`, `compare`, `on`; read at every message. `compare` answers as today and writes `wall_compare` events: place, session, tool or way, never a text. The admin session's
two tools are in its list then already, and say that they aren't switched on.
`on` needs the record of people switched `on`. Back: the switch. The public sessions stay on the disk, unused.

## What the wall doesn't stop

- A shell with the internet can always reach some service. Signal is closed by the door; e-mail and comments on GitHub only by recognising the command.
- Whoever is root on the host, or has a copy of Signal's keys, is behind the wall. A container that may sign in to the host can get there.
- `admin` and the home admins share one context, as decided. What it read in an earlier turn is still there: for that there is only the outgoing check, which reads the text.
- Whoever can change this code can change the wall, and `admin` can. The wall is against slips and against being talked into something, not against a takeover.
- Pages and mail read in `admin` can still carry instructions (step 8).
