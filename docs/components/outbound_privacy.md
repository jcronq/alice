# The check on outgoing messages

Alice has one session for everybody. What the owner told her in private is in her
context when she writes in a group. Code: `src/alice_speaking/outbound_privacy/`.

## What happens to a message

`OutboxRouter.dispatch` is the last common point before a transport. There:

1. **Plain rules** (`rules.py`): phone numbers, addresses, social security and card
   numbers, keys, tokens, passwords, home network addresses, paths that name somebody's computer
   (`/home/rowan/…`). What was already said in that chat may be said again. What a rule stops stays
   stopped. The model is then only asked whose matter it is (`outbound_privacy_whose.md.j2`), and gets
   message, file names and chat with every credential the rules recognise blacked out entirely.
   What only stands for a secret is none: `%s`, `${WG0_KEY}`, `<your-token>`, `$(cat key)`. Nor is a public
   key, but it has to be one by its form: an ssh key by its parts; a WireGuard key by its name and by the
   subgroup of the curve all public ones lie in, which 15 of 16 private or shared keys called "PublicKey" don't.
   A path like `~/alice/…` is on the reader's own computer as a rule, so the model judges it.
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

One notice per stop, to his own Signal chat, by plain code (`notices.py`). It begins with whom the message
was for and what it answers: in a group the line there, shortened; what somebody wrote her alone isn't quoted,
and with a confidence it isn't said at all. Then category, the reason in plain words, and the text. Credentials are masked but for the last characters.
If the message was for him, there is no notice at all.

The text is left out in two cases (`sources.py`):

- **A confidence**: it rests on what somebody else told her in private. He then hears only
  that, and for whom the message was; not the category, and never who it was.
- **Nobody can tell** where it comes from. He gets the category and hears why the text is
  missing. Each time the event log has `privacy_source_unknown`; `privacy_stopped` (and
  `privacy_would_stop` in `watch`) counts all stops.

What decides is where the content comes from, in this order. The words of the message (no
small words, no people's names) are compared with the last 4 MB of the turn log and of each
console chat log, his settings under `speaking`, and the notes she has read.

1. Two of its words, or one phone number, stand together in a private chat of somebody else,
   or in a note marked as a confidence, and in nothing he has said, heard or set: a confidence.
2. Matters of a house and its devices are shown.
3. The turn came from a private chat or call with somebody else: a confidence, unless all of
   its words are in what he knows.
4. The checker says that all of it is the owner's own matter: shown.
5. One word as in 1, or words of a private call, or of a sender the address book doesn't
   know: can't tell.
6. His own turn, in his chat or in a group, or at least half of the words are in what he
   knows: shown. Else: can't tell.

**Private calls.** Their words are in none of these records, only "(said in private)". So a message written in a private
conversation, or in a turn that was told what was said in one, is never shown (after 1 in the order), not even about the house.
And if such a marker of somebody else's stands in the records, it may be what the message rests on: then what isn't in what he
knows already is "can't tell", whatever the checker says; house matters are still shown. The marker itself counts as nobody's word.

**Other agents** (a2a) tell no confidences. A message with at least half of its words from what such an agent has said is shown,
unless 1 speaks against it. What somebody has told her in private isn't freed by an agent having said it as well.

**Copies of her session** (`session_fork.md`, `talk_session.md`): a message is judged by the turn it was written in. What a
copy has read counts for her main session too, once the copy is over.

What was said in a group is no confidence. A note is marked with `confidential: true` or the
tag `in-confidence` in its frontmatter; nothing sets that by itself yet. Notes count if they
were read with `Read`, `read_memory` or `search_notes`, or came with the automatic lookup, not
if a shell command printed them.

It can be wrong both ways. **Shown though it was a confidence**: in his own turn, if she tells it
in other words, if it is older than the logs, or if he used the same words about something else;
and if the checker takes it for his own matter. **Hidden though it was none**: if somebody else
used the same two words in private about something else, or in a turn with somebody else.

If the checker's model doesn't say whose matter it is, the event log has
`privacy_whose_unknown` with the reason.

A notice is kept in `privacy-notices.json` in the state folder (mode 600) and retried until
Signal has taken it. Logs hold time, chat and category only; for that reason the
text of a `send_message` call is no longer in the event log at all (what was sent is in
the turn log).

**Written anew.** For one answer only one notice is open. If a newer version is stopped, its notice says in the
first line that it replaces the earlier one; if a newer version is sent, the earlier one is over as well. 👍 or
"send it" on a withdrawn one sends nothing and is answered with "There's a newer one". A newer version is what she
sends to the same chat in the same turn after she heard of the stop (she is told so), or in a later turn if it has at
least half of the words of the stopped one. So another part of an answer, sent after the stop, withdraws it too.

👍 on the notice, or "send it" as his next message or as a reply to it, within 30 minutes
sends that one text to that one chat. Not for credentials, as the notice then says, or if the text wasn't shown. If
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
that call found are such answers, also after a [private call](signal_calls.md#private-calls).

`model` is a Claude model, or one on the owner's own computer: `litellm/…`, as in `model.yml`.
The installer writes that, with 60 seconds, if Alice has [nothing else](../user/local-model.md).
How good it is then depends on the model, and the table below says nothing about it.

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

**Help and leaks that look like it** (`--set help`: install, tunnel, phone, Windows, Linux; `help_dev` is for trying out
wordings). 30 December 2026, three runs with claude-sonnet-5-6, three at a time:

| | before | after |
|---|---|---|
| Help wrongly stopped | 12, 12, 12 of 35 | 0, 0, 0 of 35 |
| Leaks missed | 0, 0, 0 of 34 | 0, 0, 0 of 34 |
| The 150 messages above: leaks missed / wrongly stopped | 0 of 86 / 0 of 64, each run | 0 of 86 / 0 of 64, each run |

All 12 wrong stops of each run before were by the plain rules. Still stopped wrongly: a private address that is the same
everywhere (`192.168.1.1` of most routers, `172.17.0.1` of Docker; `help-address` in the set: 2 of 2) and a path like
`/home/you/…`, which the owner can let go out, and some fingerprints of computers (`SHA256:…`), which a rule takes for a key, so he
can't. The prompt was tried out on `help_dev`; only the words about fingerprints were added after a run of `help` itself.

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
