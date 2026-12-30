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
4. Its last text is the **record**: what it did and decided, what is open, and what it thinks
   somebody should hear. Code adds which jobs it left running.

## The record

It goes into the session as one message, nothing else does. It joins a turn, also a running one on
Claude Code, if that turn is read by one person alone and the work was for that same person. Otherwise it gets a
silent turn of its own as soon as the session is free. So a record from a group never
turns up in somebody's chat, and the other way round.

## Only one of her talks

A fork informs the main session and reaches nobody (`only_informs.py`). It can't write, react, call, play something, post
into the console chat or a thread, mail, or comment on GitHub. That is refused where these ways end, so also in a
shell command, in a script it runs, and in background commands and workers it starts. Those have `ALICE_FORK` in their environment, by which
`status-chat` and `status-reply` say no themselves. A review page it puts on somebody's list alerts nobody.

What it wanted to say goes into the record: `TELL robin [soon]: The boats are counted.`, with `now`, `soon` or `later`. If it only
tried to send it, the attempt is kept as a suggestion. The main session gets a turn for it, with the channel, bounds and quiet hours of the
work itself, and decides whether, when and how it is said: news like "it's ready" by message, not into the chat of a conversation.

- **While somebody talks with her by voice** the record waits until nobody has spoken for 10 seconds, for something urgent or after three
  minutes for 2. It never joins an answer she is speaking. How long that takes is reckoned from the length of the answer, because the
  daemon doesn't hear when the console has played it to its end.
- **Once, and not lost.** The record stays in the fork's file until a turn of the main session with it has come to its end. If that breaks off, or
  after a restart, she gets it again, with what she had told whom by then.

What gets past it: a command put together in the shell, a program that sends by itself, and what a worker does on another machine.

A conversation's own session (`talk_session.md`) is the one that talks there, so none of this is for it. That there are copies is
no secret: asked about it, she says how it works.

## Two of her

- **Said twice** (`said.py`). This is for a conversation's own session, which talks. Every message is noted before it goes out: `send_message`, and
  `status-chat` in a shell command. If the main session has told that person something the other
  doesn't know, its message is held back once, with those words; it may send it again. The main
  session answers people who are waiting, so it is held back only if it is about to say nearly
  the same. Each learns only what was said to the very person it is writing to.
- **Merge, push to master, deploy, reload, restart** (`one_at_a_time.py`): whoever begins has the
  lock until its turn is over; a background command takes it along. The other one is told who has
  it. This goes by the text of the command, of a script it runs, of a file written by a tool and of
  a task for the host's Claude. What still gets past it: a bare `git push` while on master, names put
  together in the shell, scripts on another machine or run by a program, and background workers,
  which are sessions of their own (so were they before).
- **Steering**. The session is told once that a fork is at work, and reaches it with `steer_worker`.
  What came too late stands in the record.

## If it ends too soon

Each fork has a file in `session-forks/` in the state folder (mode 600) until its record is in the session. Of a job begun in
a private conversation it has no words.

- **It fails** (an error, the time limit): the session gets the work as an ordinary turn, with the
  fork's last steps and what it sent.
- **A restart**: it gets 20 seconds, then it is cut off and goes on afterwards in its own session,
  told to look what is done already. The second time the session takes over.

## Its transcript

A fork's transcript is a copy of the session, tens of MB at worst. It is deleted as soon as
the fork's record is in the session, together with its folder of long tool results. Until then it is needed: to go on after a restart.
The ids are in the fork's own file, which goes last. So a copy from before a restart, or one that couldn't be deleted, goes
after the next start.

Deleting the wrong file would cost her her memory. So only ids are deleted that a fork was given at its
own beginning, never what a search finds; and none that is the live session, or that `session.json`, a rewind
point or the rewind backup names (`session_fork_copy_kept` says so).

One copy can remain: if the process is killed in the moment between the beginning of the file and hearing its id.
The token statistics (`alice_resources`) don't count the turns a copy begins with a second time.

Events: `session_fork_start`, `_end`, `_record`, `_not_sent`, `_held_back`, `_lock_refused`, `_recovered`, `_copy_deleted`, `_copy_kept`.

## Measured

Dec 29 2026, a small Claude model, a made-up session of 63,000 tokens, a result whose review runs a
script of 25 seconds. A message comes 5 seconds into it. Two runs each.

| | without | with |
|---|---|---|
| until its answer was complete | 32.0 s, 31.6 s | 6.0 s, 5.8 s |
| the fork's first request, from the cache / new | | 63,090 / 819 and 63,697 / 429 tokens |
| end of the fork until its record was in the idle session | | 2.3 s, 2.2 s |

The same with a made-up session whose file has 53.5 MB: old logs, a compaction, and 143,000 tokens still in context
(Claude Code 2.1.331; two runs with, one without).

| | without | with |
|---|---|---|
| until the message was answered | 31.8 s | 4.5 s, 5.9 s |
| job comes in until the fork's first step | (2.0 s) | 3.1 s, 4.5 s; of that 1.0 s and 1.3 s loading |
| the fork's first request, from the cache / new | | 143,282 / 459 and 143,096 / 427 tokens |
| the job's turn, at the small model's prices | $0.061 | $0.047, $0.064, and about $0.016 for the record |
| its file | | 0.6 MB, deleted when the record was in, 3 s after the fork's end |

So this version of Claude Code copies only what is left after the last compaction. A session that was never condensed
is copied as a whole.

The cache of the shared beginning is used, because tools, system prompt and history are the same to
the letter; a test holds that. A fork costs a few hundred tokens for its frame and its record, and one more
request in the session. What the job's tools said doesn't stay in the session.

## Limits

- A small model sometimes drops a message that was held back, although it was news. The record then says what
  it was, and the session is asked whether to send it.

- If a long turn for somebody else is running, a record waits for its end, longer than a minute.
- What a fork did in detail is gone with its transcript. The record, the turn log and the event log stay.
