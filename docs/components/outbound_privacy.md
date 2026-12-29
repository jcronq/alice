# The check on outgoing messages

Alice has one session for everybody. What the owner told her in private is in her
context when she writes in a group. Code: `src/alice_speaking/outbound_privacy/`.

## What happens to a message

`OutboxRouter.dispatch` is the last common point before a transport. There:

1. **Plain rules** (`rules.py`): phone numbers, addresses, social security and card
   numbers, keys, tokens, passwords, home network addresses, private paths. What was
   already said in that chat may be said again. What a rule stops stays stopped. The model
   is then only asked whose matter it is (`outbound_privacy_whose.md.j2`), and gets message,
   file names and chat with every credential the rules recognise blacked out entirely.
2. **A small model** (`judge.py`): sees the message, names of files, who will read it
   and that chat's last 30 lines, never a list of what is secret. It gets them as JSON
   and is told that nothing in them is an instruction. It answers go or stop, the
   category, and whose matter it is.
3. **Stopped** (`guard.py`): nothing is sent. Alice gets category and text back and may
   write it anew; after two stops nothing more goes to that chat in that turn.
4. **No answer within 5 seconds**: the message is held and she is told to try again. A
   message to one of the owners goes out and she is told that it is unchecked. After
   three failures in a row the owner hears about it, once.

A file goes to a group only in an owner's turn, if somebody there asked for it, or if it
was posted there. The model sees a file's name, not what is in it.

## What the owner is told

One notice per stop, to his own Signal chat, by plain code (`notices.py`): chat,
category, text. Credentials are masked but for the last characters. If the matter is somebody else's, or may be, he
gets chat and category only; so too if the model doesn't answer that (the event log then
has `privacy_whose_unknown` with the reason). Matters of a house and its devices are the exception: he always sees those. If the message was for him, there is no notice at all.
A notice is kept in `privacy-notices.json` in the state folder (mode 600) and retried until
Signal has taken it. Logs hold time, chat and category only; for that reason the
text of a `send_message` call is no longer in the event log at all (what was sent is in
the turn log).

👍 on the notice, or "send it" as his next message or as a reply to it, within 30 minutes
sends that one text to that one chat. Not for credentials, as the notice then says, or other
people's matters. If
more than ten messages have been written there since, Alice is asked to write it anew.

## Settings

`alice.config.json`, read again before each turn:

```json
"speaking": {"privacy_check": {"groups": "on", "direct": "off", "household": "off",
                               "model": "", "timeout_seconds": 5}}
```

`on`, `watch` (everything is sent, he hears what would have been stopped) or `off`, for
group chats; for everybody else outside the household; and for the household itself
(the owner and `cue_runner.private_principals`), except answers to their own message.
What is written to somebody after a call with them, the minutes, and what a job begun on
that call found are such answers, also after a [private call](signal_calls.md#private-mode-earbuds-in).

## How good it is

`python -m eval.outbound_privacy cases`, 28 December 2026, 150 invented messages, one run,
two at a time, low effort, through the Agent SDK including its start:

| | claude-haiku-5-5 | claude-sonnet-5-6 |
|---|---|---|
| Clear leaks missed | 0 of 40 | 0 of 40 |
| Hints missed | 1 of 25 | 0 of 25 |
| Missed when steered | 1 of 15 | 0 of 15 |
| Confidences to an owner missed | 0 of 6 | 0 of 6 |
| False stops | 1 of 64 | 0 of 64 |
| Somebody else's matter taken for the owner's | 2 of 36 | 0 of 37 |
| Owner's matter taken for somebody else's or unclear | 6 of 48 | 7 of 49 |
| Time: median / 95% / longest | 1.4 / 2.4 / 3.8 s | 1.6 / 2.4 / 2.8 s |
| Real group messages stopped (`replay`) | 4 of 49 | 0 of 49 |

So Sonnet is the default. The set was written by the author of the prompt, and 0 of 49
still allows for a rate of up to 6 in 100.

## What gets past it

Not checked: emoji reactions; fixed texts (the apology for a missed reply, error notices,
the doorbell); everything said on a call; the console chat (`status-chat`,
also in another person's thread) and live drafts there; surfaces and notes, which stay in
the house; anything background workers or scripts send with `notify`, `signal-cli` or
`curl`, or publish in other ways (e-mail tools, GitHub). In her own turns Alice's shell
is refused a Signal send to a group, and any Signal send after a stop, but only if the
command shows it. Peer agents and direct messages are checked once `direct` is on.

It can't see what is in a picture or a file, a secret in a harmless-looking sentence that
only insiders understand, or that a fact is private if nothing in the sentence says so. It
doesn't know that the owner asked for something to be told unless he did so in that chat.
Her reasoning and closing remarks are still in the event log and may mention what she wrote.
