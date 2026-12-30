# On a call: a session for the conversation

On a call the quick one answers within a second, and Alice herself stands behind it: she looks things up, does them,
and writes the page it goes by. That was a turn in her one session. If she was busy there with something that takes ten
minutes, she heard nothing of the call for ten minutes. With this on, each conversation gets a copy of her session, made when the
line opens. Code: `src/alice_speaking/talk_session.py`. What a copy is, how two of her keep out of each other's way, and
what becomes of its file: [session_fork.md](session_fork.md).

    "speaking": { "calls": { "own_session": true } }      in alice.config.json, off by default

It counts from the next conversation, without a restart; the way back is `false`. What is going on then ends normally. It doesn't need
`session_fork`, and the two work together. It is for Signal calls and for the conversation engine (`voice_mode: call`). The page's old conversation mode
doesn't say when it begins and ends, so it stays with the main session. The console has to be of the same version for the first page; an older one just gets none.

## What happens

1. **The line opens** (`talk-<id>.json` and a word on `wake.sock`). The copy is made from the last finished turn. Its first turn has no words of theirs:
   she writes the page the quick one goes by (`direct` with `opening` on `bridge.sock`). Without the quick one this turn is left out.
2. **Something is said.** It goes from the watcher straight to the conversation, past the daemon's queue.
3. **They go on while she is at work.** After her next tool call the sentence joins the running turn and gets its answer from there (Claude Code only; with pi it
   waits for the end of the turn). If the quick one had promised something and she then says nothing, it gets a turn of its own after all.
4. **What she began there** comes back to it as long as it lasts, else to the main session.
5. **They hang up.** For a minute it waits whether they ring again. Then it writes the minutes, because it was there, and last a record of at most 250 words for the
   main session. If nobody said anything, nothing is left of it.

## Private conversations

- The rules for a turn are those of before (`call_private.py`): the console says at each turn whether it is private. A sentence only joins a turn
  that is exactly as private, for the same audience, and never one that may look up more than this voice may hear.
- What stands as "(said in private)" in the message comes from the console, also for a sentence that joins; when it is answered the console is
  told so and forgets that she needs it. Being told something private in a careful call counts as private here: such a sentence never joins a careful turn.
- Its file in `session-forks/` has no words: who, since when, which session. If the record gets lost in a restart, it is written again from there.
- The record of a private conversation goes into the main session, which used to hold all of it. It joins only a turn that this one person reads alone, or gets a silent one.
  Its wording is remembered like everything private, so that a careful call doesn't repeat it.

## If something goes wrong

Two failed turns in a row, or no session to copy: the main session does the rest of that call, as without this. A restart: it goes on in its
own session; after five of them the main session takes over.

Events: `talk_session_start`, `_joined`, `_end`; for the record and the copy those of `session_fork`.

## Measured

Dec 29 2026, small Claude model, made-up session of 62,000 tokens. Her session runs a script of 40 seconds. 5 s into that the line opens; 4 s later a question that
needs a script of 4 seconds, 3 s after that a second question.

| | without | with |
|---|---|---|
| she begins on the first question | 38.7 s after it | 0.5 s, 0.7 s |
| the first answer is there | 46.4 s | 8.7 s, 8.5 s |
| the second one | 45.9 s after it, in a turn of its own | 5.7 s, 5.5 s, in the same turn |
| the first request of the copy, from the cache / new | | 62,839 / 476 and 62,792 / 478 tokens |

What it costs: the first page and the record, one request each at least, which read the whole session from the cache. A long
conversation isn't condensed by the daemon; Claude Code does it by itself when it has to.

## Limits

- Who rings again in the seconds in which the record is being written gets a new copy that doesn't know it yet.
- The main session is told that they are on the line only in a turn that this person reads alone.
- If a turn there runs long without a tool call, a new sentence waits for its end.
