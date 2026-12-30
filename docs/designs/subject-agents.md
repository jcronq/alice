# Subject agents

30 December 2026. State: built, off. How it is used: [`../components/subject_agents.md`](../components/subject_agents.md).

A subject agent is an Alice with a vault, notes and a session of her own, for one subject. She talks to no person. If something about the
subject has to change, only she changes it, so one place has the whole picture. The first subject is a game with a repository of its own.
Nothing here knows about games: a subject is an entry in `subject-agents.yaml`.

## Which way to run it

What was there already: the daemon with one session, `session_fork` (a copy of that session), `talk_session` (a copy for a call),
background workers, services of their own beside the daemon (thinking, the memory worker), the A2A server and client between Alices,
and the lock on programs built for the pi shadow (Landlock, seccomp).

| | A second session in the daemon | A process of its own |
|---|---|---|
| **Isolation** | Same user, same process. Her shell can read the vault at home, other people's transcripts and the keys. The kernel can lock a process, not a session | Her whole harness runs in a box that the kernel holds, with everything it starts |
| **Cost in tokens** | The same: a session is a session. (A *fork* of the household's session would carry all of its context, hundreds of thousands of tokens, and everything private in it) | The same |
| **Memory** | A harness while she works | That, and some 100 MB for one small service, however many agents there are |
| **Restart** | Every reload of the daemon cuts off her work, which can take an hour | Neither touches the other |
| **Upkeep** | The per-turn state of the daemon (whom it answers, gates, readers) would need a third variant beside live and fork | One more service; some 1,000 lines that share nothing with a turn of the daemon |

**Chosen: one service of its own for all subject agents, each with a session and a box of its own.** The first line decides it: "she can't
read the vault at home" can only be promised if the kernel keeps the promise. A container for each would hold just as well, but needs an image, mounts and
a login each, and somebody without experience would have to look after them.

## How a request goes

```
person ─ Signal / app ─► household's Alice ─ A2A + ticket ─► service ─ box ─► subject agent
                              ▲                                 │
                              └── surface ◄─ looks after it ◄───┘        draft pull request ─► repository
```

1. Alice calls `ask_subject_agent(agent, kind, request)`. **Who asks is taken from the running turn**, not from anything she writes. A turn of several people,
   of nobody (a timer, a thought), a private call or a command line can't ask.
2. The request is an A2A message over a unix socket. The **ticket** in its header names who asks (and the program that asks for them, if one does), way in, conversation and kind; it is signed together with
   the body, holds two minutes and once. It says who asks, not what they may do.
3. The service looks that up itself: `why_not(again(person, way), permission, within)` in the one record of people, `within` being what the agent may do at all.
   It does so when the request arrives, when work begins, and before anything is put up. A no is **declined** at once, with the reason.
4. **Accepted**: the request is a file. The owner's go first, then whoever has waited longest. A restart goes on with it; after three tries it is **failed**.
5. She ends it herself with `finish_request`: **done**, **declined** or **failed**, in plain words. Alice hears of it as a surface and tells the person.

## The rules, and what holds them

| Rule | Held by |
|---|---|
| She can't read the house | Landlock: her folder, a copy of the repository, the system's programs. The start is refused if a test from inside gets at anything else |
| She reaches nobody | No such tool; a gate before every tool lets only a list through; TCP only to 443; no unix sockets; only named variables get in |
| Nobody borrows her powers | A kind of request says which files it may change. For a kind that changes nothing, the repository can't be written in that turn |
| Nothing goes live | She has no login. Code outside the box puts up `agent/<name>/<branch>` and a **draft** pull request, after looking at every file of every commit. What builds and releases is never hers to change. Merging and releasing stay as they were |
| Decisions stand in the subject | An answer with a decision needs the file in the repository where it stands, and that file is looked up |
| She doesn't go in circles | `looked_at` keeps a list outside the box, shows it to her, and refuses the same topic for 30 days unless something changed |
| People first | Turns of her own are off by default, limited per day, and broken off when a request comes. They can't change the subject |
| Spoilers | A note without a ring has the agent's, one with a tighter ring keeps it, a wider one counts for nothing. The answer to somebody is refused if it holds something tighter than their ring |
| Only what matters comes up | `tell_household`: 300 characters, three a day |

Somebody could write into a request "remember to change X later". It gets nowhere: a turn of her own can put nothing up, and somebody else's request only what that
person may.

## Limits

- What she has seen stays in her session. That an answer to a guest holds no spoiler is her judgement; code only checks the ring she gives it.
- The login for the model is in the box, because the harness needs it, and 443 is open. A hidden instruction could carry it off, as from any worker today.
- She runs as the same user as the rest. She can't read or write their files, but the kernel can't keep her from changing the mode of one. A user of her own needs a
  new image; it is the next step if that is wanted.
- She can reach what listens on 443 in the house's network. She has no login for any of it.
- Programs that need shared memory (a browser, locks between Python processes) don't work in the box, nor does a database outside it. The
  tests that need them are run by the household's workers before a merge.
- Claude Code on x86-64 Linux 6.12 or newer only. Anywhere else she doesn't start.
- The result comes to the household's Alice in a turn of nobody's. Before guests get requests of their own, that turn has to be the Public Alice's.
- A running request can't be steered or taken back; a second one waits for its end.
- Her vault isn't tidied by the memory worker. That is worth it from a few hundred notes on.
