# The lock on files

A file goes over Signal to nobody but the owner without the owner's yes to exactly that file and that recipient. Alice can't decide otherwise,
by mistake or because somebody talked her into it: it isn't asked in her turn but in front of signal-cli, where everything passes that anybody sends.
Code: `src/alice_speaking/infra/file_lock.py`, in the proxy of the [Signal door](public_alice.md). Tests: `tests/test_file_lock.py`.

**Off by default.** In `alice.env`, counting from the next start of the container:

```
SIGNAL_OUTBOUND_PROXY=1
SIGNAL_DOOR=1
SIGNAL_FILE_LOCK=1
SIGNAL_FILE_LOCK_OWNER=+15550000001,aaaaaaaa-0000-4000-8000-000000000001
```

The owner is their number and their Signal account id (`getUserStatus` tells it). It doesn't matter what `speaking.public_alice` is on. Without the door
signal-cli isn't started, and with nobody named no file goes to anybody.

## What happens

1. A file for somebody else, or for a group, isn't sent. The lock keeps a copy in its memory.
2. If [approvals in the app](https://github.com/jcronq/alice/pull/1282) are there and on, the owner is asked there, with Approve and Decline. On Signal only if no phone had the
   notification after 90 seconds, at night counted from the morning, or if they are off.
3. On Signal the owner gets the file, alone, with one sentence: *May I send this to Fran (+15550000003)? 👍 on this message, or answer yes to it.* If there are words
   with it, they are in the sentence. Several files are several questions; the words go with the first.
4. Whoever wanted to send it gets an error that says it waits and goes out by itself. Sending again doesn't ask again.
5. After the yes the copy goes out. Whoever was asked on Signal reads *Sent to Fran.* there. Alice sees both in the outbound log.

## What counts as a yes

- A 👍 on that message, or a yes in answer to it (quoted), from the owner's account, in their own chat. A yes that isn't tied to the message
  doesn't count: it may be about something else.
- It is heard on signal-cli's own socket. The message log, a call to the port or anything Alice sends can't be a yes.
- Approve in the app (`core.approvals`), if title, sentence, words, file and recipient shown there are the ones the lock wrote. If the question is in both places, the first
  answer counts. A yes that only the daemon has heard doesn't.
- It is for those bytes and that recipient, once, for 24 hours. If somebody has joined the group since the question, it isn't sent.
- After a restart no question is open any more. In the app they are gone; a yes to an old one on Signal does nothing, and the *Sent to …* is missing.

## What is refused altogether

One recipient at a time. Not to others, with or without a yes: a picture for a link preview or a quote, a file in an edited message or a story, files over 100 MB.
Not at all: a new profile or group picture, uploading a sticker pack, linking a device, and calls to signal-cli that the lock doesn't know. For one of these,
switch the lock off for a moment.

## What it doesn't stop

It is about files on Signal. Words are not files, also if somebody writes a file out as text. E-mail, web pages, GitHub, the console and other
machines don't pass here. And it is no lock against whoever runs the machine: root, or whoever changes this code or signal-cli's folder, gets around it.
