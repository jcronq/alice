# Two at once: a fork of her session

Alice has one session, and everything stands in one queue. While she reviewed a worker's result
for ten minutes, whoever wrote to her waited. With this on, the turn of a **finished job** or of a
**thought** of hers (a surface) runs in a fork: a copy of the session that works beside it.
Code: `src/alice_speaking/session_fork.py`.

    "speaking": { "session_fork": true }      in alice.config.json, off by default

It counts from the next event on, without a restart. The way back is `false`, in the same way; what
is running then ends normally. Works on Claude Code and on pi.

## What happens

1. The event would get a turn. If a session is there to copy, a fork gets it, one at a time.
   Messages from people, emergencies, calls and requests a restart cut off stay with the session.
2. The copy ends with the session's **last finished turn**. If she is in the middle of an answer to
   somebody, that request isn't in the copy, so it can't be done twice.
   Claude: `fork_session` with `--resume-session-at`; pi: `--fork` with the file cut there.
3. The fork runs the same turn with the same code as before. All that belongs to a turn (whom it
   answers, group gate, audience, what may be looked up) is its own: `beside()` makes a shallow
   copy of the daemon with these fields empty. A new such field must go into `idle_turn_state()`;
   a test says so.
4. Its last text is the **record**: what it did, decided, told whom, what is open. Code adds what it
   sent and which jobs it left running.

## The record

It goes into the session as one message, nothing else does. It joins a turn, also a running one on
Claude Code, if that turn is read by one person alone and the work was for that same person. Otherwise it gets a
silent turn of its own as soon as the session is free. So a record from a group never
turns up in somebody's chat, and the other way round.

## Two of her

- **Said twice** (`said.py`). Every message is noted before it goes out: `send_message`, and
  `status-chat` in a shell command. If the session has told that person something the fork
  doesn't know, the fork's message is held back once, with those words; it may send it again. The
  session answers people who are waiting, so it is held back only if it is about to say nearly
  the same. Each learns only what was said to the very person it is writing to.
- **Merge, push to master, deploy, reload, restart** (`one_at_a_time.py`): whoever begins has the
  lock until its turn is over; a background command takes it along. The other one is told who has
  it. This goes by the text of the command. Background workers don't pass here.
- **Steering**. The session is told once that a fork is at work, and reaches it with `steer_worker`.
  What came too late stands in the record.

## If it ends too soon

Each fork has a file in `session-forks/` in the state folder (mode 600) until its record is in the session.

- **It fails** (an error, the time limit): the session gets the work as an ordinary turn, with the
  fork's last steps and what it sent.
- **A restart**: it gets 20 seconds, then it is cut off and goes on afterwards in its own session,
  told to look what is done already. The second time the session takes over.

Events: `session_fork_start`, `_end`, `_record`, `_held_back`, `_lock_refused`, `_recovered`.

## Measured

Dec 29 2026, a small Claude model, a made-up session of 63,000 tokens, a result whose review runs a
script of 25 seconds. A message comes 5 seconds into it. Two runs each.

| | without | with |
|---|---|---|
| until its answer was complete | 32.0 s, 31.6 s | 6.0 s, 5.8 s |
| the fork's first request, from the cache / new | | 63,090 / 819 and 63,697 / 429 tokens |
| end of the fork until its record was in the idle session | | 2.3 s, 2.2 s |

The cache of the shared beginning is used, because tools, system prompt and history are the same to
the letter; a test holds that. A fork costs a few hundred tokens for its frame and its record, and one more
request in the session. What the job's tools said doesn't stay in the session.

## Limits

- If a long turn for somebody else is running, a record waits for its end, longer than a minute.
- A fork's transcript is a full copy of the session, tens of MB for a long one. The five newest finished ones
  since the start of the daemon are kept.
