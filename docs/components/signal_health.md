# Does Signal work, from end to end?

signal-cli can run, messages can arrive, and still nobody gets an answer, because every turn of the model fails.
So the status has three parts. The worst one gives the colour and the sentence.

| Part | Watched | Red when |
|---|---|---|
| Receiving | signal-cli answers `version`; the number is linked and not refused; its line to Signal; our reader of its log | it hasn't answered for 90 s, the line has been down for 5 min, the reader has stood still for 2 min |
| Sending | the answer to each real `send` (nothing is sent to find out); how many messages wait | two in a row fail, or Signal wants a captcha |
| Answering | how turns ended that a message on Signal began | two in a row fail |

Silence is never a fault, nor are messages held back by quiet hours. A problem with one recipient (a new safety number, not on
Signal) is yellow at most. If the file is older than 150 s, the daemon isn't running: red, or yellow for up to
7 minutes if it had said that it restarts.

* **Who does what.** `src/alice_speaking/signal_health.py` collects and writes `signal-health.json` in the state folder, at each
  change and every 30 s. `apps/alice-console/backend/signal_health.py` judges it. The file holds times, counts and
  fixed words; never a text, a name or a number.
* **Reasons.** `src/core/turn_failure.py` reads one of a few words from an error. A safety filter and a request the
  API can't take have the same error code (`invalid_request`), so the kernel looks at the stop reason and the harness's own error
  text, too. The log has it as `failure` in `signal_turn_end`.
* **What people read.** The sender gets the reason instead of an answer. The owner also gets a line in the app's chat (which the
  app sends on to his devices) after the second failure in a row, once until it works again, and then one more.
* **Not counted:** turns that a restart broke off, and those that had answered before they failed.

## What stands in front of a turn and may be the reason

Records of forks (`session_fork.py`) and the news of cut-off jobs (`internal/open_jobs.py`) come again after a failed turn. After two
failed turns with the same one it is set aside, so the next message goes without it: `session-forks/set-aside/` and `open-jobs/set-aside/`
in the state folder, for 14 days. Nothing is sent again or reworded, and she doesn't hear of it by herself; the card says how
many there are. A usage limit, an expired sign-in or an unreachable model don't count: then every turn fails, whatever
stands in it, and results of finished jobs would be lost. If the conversation itself is the reason, setting records aside doesn't help.

Events: `signal_answers_stopped`, `signal_answers_again`, `session_fork_set_aside`, `background_jobs_set_aside`.
