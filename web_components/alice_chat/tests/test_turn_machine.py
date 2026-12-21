"""The open-mic turn-taking state machine (``src/turn-machine.js``), table
driven: each scenario is a list of events on an injected clock; we assert on
the effects it asks for and the state it ends in. Every behaviour Jason
reported live (2026-12-20) has a row here."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

# Each scenario: [events], where an event is {type, at, ...}. "fire" = the
# test harness fires window_elapsed at every armed deadline <= that time.
SCENARIOS: dict[str, list[dict]] = {
    # 1. never hold: unrecognized / too short / low confidence all go out, labelled
    "unrecognized_sends": [
        {"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 1500},
        {"type": "clip_transcribed", "at": 1700, "capture_start": 0, "text": "Turn off the lights.",
         "speaker": "unknown", "confidence": "none", "token": "t1"},
        {"type": "fire", "at": 3500},
    ],
    "short_sends": [
        {"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 400},
        {"type": "clip_transcribed", "at": 600, "capture_start": 0, "text": "Yes.",
         "speaker": "short", "confidence": "none", "token": "t1"},
        {"type": "fire", "at": 3000},
    ],
    "low_conf_sends": [
        {"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 1200},
        {"type": "clip_transcribed", "at": 1400, "capture_start": 0, "text": "What's on today?",
         "speaker": "jason", "confidence": "low", "token": "t1"},
        {"type": "fire", "at": 3000},
    ],
    # 2. inheritance
    "inherit": [
        {"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 3000},
        {"type": "clip_transcribed", "at": 3200, "capture_start": 0, "text": "Can you add milk to the list?",
         "speaker": "jason", "confidence": "high", "token": "t1", "clip": "c1"},
        {"type": "fire", "at": 4600},
        {"type": "reply_arrived", "at": 6000, "kind": "reply", "key": "r1"},
        {"type": "tts_started", "at": 6100}, {"type": "tts_ended", "at": 6500},
        {"type": "vad_start", "at": 7000}, {"type": "vad_end", "at": 7400},
        {"type": "clip_transcribed", "at": 7600, "capture_start": 7000, "text": "Thanks.",
         "speaker": "short", "confidence": "none", "token": "t2"},
        {"type": "fire", "at": 9500},
    ],
    "inherit_expired": [
        {"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 3000},
        {"type": "clip_transcribed", "at": 3200, "capture_start": 0, "text": "Add milk.",
         "speaker": "jason", "confidence": "high", "token": "t1"},
        {"type": "fire", "at": 4600},
        {"type": "reply_arrived", "at": 5000, "kind": "reply", "key": "r1"},
        {"type": "vad_start", "at": 9000}, {"type": "vad_end", "at": 9400},
        {"type": "clip_transcribed", "at": 9600, "capture_start": 9000, "text": "Thanks.",
         "speaker": "short", "confidence": "none", "token": "t2"},
        {"type": "fire", "at": 12000},
    ],
    "inherit_broken_by_other_voice": [
        {"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 2000},
        {"type": "clip_transcribed", "at": 2200, "capture_start": 0, "text": "Add milk.",
         "speaker": "jason", "confidence": "high", "token": "t1"},
        {"type": "fire", "at": 3600},
        {"type": "reply_arrived", "at": 3700, "kind": "reply", "key": "r1"},
        {"type": "vad_start", "at": 3800}, {"type": "vad_end", "at": 5000},
        {"type": "clip_transcribed", "at": 5200, "capture_start": 3800, "text": "And eggs please.",
         "speaker": "katie", "confidence": "high", "token": "t2"},
        {"type": "fire", "at": 6600},
        {"type": "reply_arrived", "at": 6700, "kind": "reply", "key": "r2"},
        {"type": "vad_start", "at": 6800}, {"type": "vad_end", "at": 7200},
        {"type": "clip_transcribed", "at": 7400, "capture_start": 6800, "text": "Thanks.",
         "speaker": "short", "confidence": "none", "token": "t3"},
        {"type": "fire", "at": 9000},
    ],
    # 3. capture order: the head's STT lands 1 s after its tail's
    "capture_order": [
        {"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 2500},
        {"type": "vad_start", "at": 3000}, {"type": "vad_end", "at": 4200},
        {"type": "clip_transcribed", "at": 4400, "capture_start": 3000, "text": "you realise it's late.",
         "speaker": "jason", "confidence": "high"},
        {"type": "clip_transcribed", "at": 5400, "capture_start": 0, "text": "Yes, it was. But when you get these um",
         "speaker": "jason", "confidence": "high"},
        {"type": "fire", "at": 8000},
    ],
    # 4. endpointing: "...my wife is kind of" / "Distant and cold." 2.6 s apart → one message
    "unfinished_waits": [
        {"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 2000},
        {"type": "clip_transcribed", "at": 2200, "capture_start": 0, "text": "I think my wife is kind of",
         "speaker": "jason", "confidence": "high", "unfinished": True},
        {"type": "fire", "at": 4500},
        {"type": "vad_start", "at": 4600}, {"type": "vad_end", "at": 5600},
        {"type": "clip_transcribed", "at": 5800, "capture_start": 4600, "text": "Distant and cold.",
         "speaker": "jason", "confidence": "high", "unfinished": False},
        {"type": "fire", "at": 9000},
    ],
    "finished_default_window": [
        {"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 1000},
        {"type": "clip_transcribed", "at": 1200, "capture_start": 0, "text": "Hi there.",
         "speaker": "jason", "confidence": "high", "unfinished": False},
        {"type": "fire", "at": 2400}, {"type": "fire", "at": 2600},
    ],
    # 19. STT still running when the window fires: wait for it, then send
    "pending_clip_at_window": [
        {"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 1000},
        {"type": "fire", "at": 3000},
        {"type": "clip_transcribed", "at": 3200, "capture_start": 0, "text": "Okay, go.",
         "speaker": "jason", "confidence": "high"},
    ],
    "noise_only_dropped": [
        {"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 500},
        {"type": "clip_transcribed", "at": 700, "capture_start": 0, "text": "", "noise": True},
        {"type": "fire", "at": 3000},
    ],
    # 5. soft send: the bubble stays "still listening" until the reply arrives
    "soft_then_commit": [
        {"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 1000},
        {"type": "clip_transcribed", "at": 1200, "capture_start": 0, "text": "What time is it?",
         "speaker": "jason", "confidence": "high"},
        {"type": "fire", "at": 2600},
        {"type": "snap", "at": 2700},
        {"type": "reply_arrived", "at": 4000, "kind": "reply", "key": "r1"},
    ],
    # 6. resume while Alice is thinking → supersede + continuation
    "supersede": [
        {"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 2000},
        {"type": "clip_transcribed", "at": 2200, "capture_start": 0, "text": "Tell me about the trip.",
         "speaker": "jason", "confidence": "high"},
        {"type": "fire", "at": 3600},
        {"type": "turn_ingested", "at": 3700, "turn": 1},
        {"type": "vad_start", "at": 4500}, {"type": "vad_end", "at": 6000},
        {"type": "snap", "at": 6010},               # tentative: turn 1 still in flight
        {"type": "clip_transcribed", "at": 6050, "capture_start": 4500, "text": "Especially the hotel.",
         "speaker": "jason", "confidence": "high"},
        {"type": "fire", "at": 9000},
        # replies to turn 1 arriving AFTER the continuation went out
        {"type": "reply_arrived", "at": 9050, "kind": "reply", "key": "stale"},
        {"type": "reply_arrived", "at": 9100, "kind": "reply", "key": "stale2"},
        {"type": "turn_ingested", "at": 9200, "turn": 2},
        {"type": "reply_arrived", "at": 9500, "kind": "reply", "key": "real"},
    ],
    # Live 2026-12-20 19:12:55–19:14:56 (status-site chat log): every reply
    # landed after Jason resumed but before his continuation went out, and
    # was hidden. T1 "All right, we're testing um the voice stuff now." soft
    # sent; he resumes at 19:13:03; his words confirm the resume; Alice's
    # reply to T1 (19:13:04, in_reply_to T1) lands; he finishes; the
    # continuation goes out 19:13:09. Then 19:13:54 he resumes over T2,
    # that continuation goes out 19:13:58, and the reply to T2 (19:14:45)
    # arrives after it; the reply to T3 (19:14:56) speaks.
    "live_hidden_replies": [
        {"type": "vad_start", "at": 1000}, {"type": "vad_end", "at": 3300},
        {"type": "clip_transcribed", "at": 3600, "capture_start": 1000,
         "text": "All right, we're testing um the voice stuff now.", "speaker": "jason", "confidence": "high"},
        {"type": "fire", "at": 5000},                               # T1 soft-sent (19:12:55)
        {"type": "turn_ingested", "at": 5200, "turn": 1},
        {"type": "vad_start", "at": 13000}, {"type": "vad_end", "at": 13900},
        {"type": "clip_transcribed", "at": 14100, "capture_start": 13000, "text": "So that took",
         "speaker": "jason", "confidence": "high"},                 # confirms: T1 superseded
        {"type": "snap", "at": 14150},
        {"type": "reply_arrived", "at": 14300, "kind": "reply", "turn": 1, "key": "A1"},   # 19:13:04
        {"type": "snap", "at": 14350},
        {"type": "vad_start", "at": 14500}, {"type": "vad_end", "at": 17200},
        {"type": "clip_transcribed", "at": 17500, "capture_start": 14500,
         "text": "a really long time to show up. Well", "speaker": "jason", "confidence": "high"},
        {"type": "fire", "at": 19000},                              # T2 sent (19:13:09)
        {"type": "snap", "at": 19010},
        {"type": "tts_started", "at": 19400}, {"type": "tts_ended", "at": 23000},
        {"type": "snap", "at": 23010},
        {"type": "turn_ingested", "at": 23100, "turn": 2},
        {"type": "vad_start", "at": 64000}, {"type": "vad_end", "at": 66000},
        {"type": "clip_transcribed", "at": 66300, "capture_start": 64000, "text": "Are you going to respond?",
         "speaker": "jason", "confidence": "high"},                 # supersedes T2
        {"type": "fire", "at": 68000},                              # T3 continuation sent (19:13:58)
        {"type": "turn_ingested", "at": 68200, "turn": 3},
        {"type": "reply_arrived", "at": 115000, "kind": "reply", "turn": 2, "key": "A2"},  # 19:14:45
        {"type": "reply_arrived", "at": 126000, "kind": "reply", "turn": 3, "key": "A3"},  # 19:14:56
    ],
    # A crying baby while Alice talks (live 2026-12-20 19:18): clips cut at
    # 1.5 s, each transcribed as nothing / "Uh uh". Never stops her; only the
    # first onset ducks; she finishes. Then real words still barge in.
    "baby_during_tts": [
        {"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 1500},
        {"type": "clip_transcribed", "at": 1700, "capture_start": 0, "text": "What's the weather?",
         "speaker": "jason", "confidence": "high"},
        {"type": "fire", "at": 3000},
        {"type": "reply_arrived", "at": 3500, "kind": "reply", "key": "r1"},
        {"type": "tts_started", "at": 3600},
        {"type": "vad_start", "at": 4000}, {"type": "vad_end", "at": 5500},
        {"type": "vad_start", "at": 5500},
        {"type": "clip_transcribed", "at": 5800, "capture_start": 4000, "text": "", "noise": True},
        {"type": "vad_end", "at": 7000}, {"type": "vad_start", "at": 7000},
        {"type": "clip_transcribed", "at": 7300, "capture_start": 5500, "text": "Uh uh",
         "speaker": "unknown", "confidence": "none"},
        {"type": "snap", "at": 7310},
        {"type": "vad_end", "at": 8500}, {"type": "vad_start", "at": 8500},
        {"type": "clip_transcribed", "at": 8800, "capture_start": 7000, "text": "Wah!",
         "speaker": "unknown", "confidence": "none"},
        {"type": "vad_end", "at": 10000},
        {"type": "clip_transcribed", "at": 10300, "capture_start": 8500, "text": "", "noise": True},
        {"type": "tts_ended", "at": 12000, "more": True}, {"type": "tts_started", "at": 12050},
        {"type": "snap", "at": 12060},
        # now Jason really interrupts
        {"type": "vad_start", "at": 16000}, {"type": "vad_end", "at": 17000},
        {"type": "clip_transcribed", "at": 17200, "capture_start": 16000, "text": "Okay, stop there.",
         "speaker": "jason", "confidence": "high"},
    ],
    # A crying baby while Alice thinks: never supersedes his turn; her reply
    # is shown AND spoken even though the crying goes on.
    "baby_while_thinking": [
        {"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 1500},
        {"type": "clip_transcribed", "at": 1700, "capture_start": 0, "text": "Tell me a story.",
         "speaker": "jason", "confidence": "high"},
        {"type": "fire", "at": 3000},
        {"type": "vad_start", "at": 4000}, {"type": "vad_end", "at": 5500},
        {"type": "vad_start", "at": 5500},
        {"type": "clip_transcribed", "at": 5800, "capture_start": 4000, "text": "", "noise": True},
        {"type": "vad_end", "at": 7000}, {"type": "vad_start", "at": 7000},
        {"type": "clip_transcribed", "at": 7100, "capture_start": 5500, "text": "", "noise": True},
        {"type": "reply_arrived", "at": 7200, "kind": "reply", "turn": 1, "key": "r1"},
        {"type": "snap", "at": 7210},
        {"type": "tts_started", "at": 7400},
        {"type": "vad_end", "at": 8500}, {"type": "vad_start", "at": 8500},
        {"type": "clip_transcribed", "at": 8700, "capture_start": 7000, "text": "Huh.",
         "speaker": "short", "confidence": "none"},
        {"type": "vad_end", "at": 10000},
        {"type": "clip_transcribed", "at": 10200, "capture_start": 8500, "text": "", "noise": True},
        {"type": "tts_ended", "at": 15000},
    ],
    # The revived reply (A1) plays while his next turn (T2) is in flight; he
    # talks over it: barge-in, and his new words go out as the next turn
    # (the old soft utterance's speaker must not stay "speaking" forever).
    "talk_over_revived_reply": [
        {"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 1500},
        {"type": "clip_transcribed", "at": 1700, "capture_start": 0, "text": "Tell me about the trip.",
         "speaker": "jason", "confidence": "high"},
        {"type": "fire", "at": 3000},
        {"type": "vad_start", "at": 5000}, {"type": "vad_end", "at": 6000},
        {"type": "clip_transcribed", "at": 6200, "capture_start": 5000, "text": "And the hotel",
         "speaker": "jason", "confidence": "high"},
        {"type": "reply_arrived", "at": 6300, "kind": "reply", "turn": 1, "key": "A1"},
        {"type": "fire", "at": 7500},
        {"type": "tts_started", "at": 7600},
        {"type": "vad_start", "at": 8000}, {"type": "vad_end", "at": 9000},
        {"type": "clip_transcribed", "at": 9200, "capture_start": 8000, "text": "Okay stop, what about food?",
         "speaker": "jason", "confidence": "high"},
        {"type": "fire", "at": 12000},
    ],
    "resume_after_reply_new_turn": [
        {"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 1000},
        {"type": "clip_transcribed", "at": 1200, "capture_start": 0, "text": "Hi.",
         "speaker": "jason", "confidence": "high"},
        {"type": "fire", "at": 2600},
        {"type": "reply_arrived", "at": 3000, "kind": "reply", "key": "r1"},
        {"type": "vad_start", "at": 3100},
    ],
    # 7. barge-in: speech over Alice stops her, and becomes the next utterance
    "barge_in": [
        {"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 1000},
        {"type": "clip_transcribed", "at": 1200, "capture_start": 0, "text": "Read me the news.",
         "speaker": "jason", "confidence": "high"},
        {"type": "fire", "at": 2600},
        {"type": "reply_arrived", "at": 3000, "kind": "reply", "key": "r1"},
        {"type": "tts_started", "at": 3300},
        {"type": "vad_start", "at": 5000},
        {"type": "snap", "at": 5010},
        {"type": "vad_end", "at": 6200},
        {"type": "clip_transcribed", "at": 6500, "capture_start": 5000, "text": "Hang on, skip that one.",
         "speaker": "jason", "confidence": "high"},
    ],
    # 7b. noise over Alice: duck, then restore — she keeps talking, nothing sent
    "barge_noise_restores": [
        *[{"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 1000},
          {"type": "clip_transcribed", "at": 1200, "capture_start": 0, "text": "Read me the news.",
           "speaker": "jason", "confidence": "high"},
          {"type": "fire", "at": 2600},
          {"type": "reply_arrived", "at": 3000, "kind": "reply", "key": "r1"},
          {"type": "tts_started", "at": 3300}],
        {"type": "vad_start", "at": 5000}, {"type": "vad_end", "at": 5600},
        {"type": "clip_transcribed", "at": 5900, "capture_start": 5000, "text": "", "noise": True},
        {"type": "fire", "at": 9000},
        {"type": "snap", "at": 9000},
    ],
    # a lone backchannel over her ("Yeah.") is not an interruption either
    "barge_backchannel_restores": [
        *[{"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 1000},
          {"type": "clip_transcribed", "at": 1200, "capture_start": 0, "text": "Read me the news.",
           "speaker": "jason", "confidence": "high"},
          {"type": "fire", "at": 2600},
          {"type": "reply_arrived", "at": 3000, "kind": "reply", "key": "r1"},
          {"type": "tts_started", "at": 3300}],
        {"type": "vad_start", "at": 5000}, {"type": "vad_end", "at": 5400},
        {"type": "clip_transcribed", "at": 5600, "capture_start": 5000, "text": "Yeah.",
         "speaker": "jason", "confidence": "high"},
        {"type": "fire", "at": 9000},
    ],
    # one stop-ish word is enough
    "barge_stop_word": [
        *[{"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 1000},
          {"type": "clip_transcribed", "at": 1200, "capture_start": 0, "text": "Read me the news.",
           "speaker": "jason", "confidence": "high"},
          {"type": "fire", "at": 2600},
          {"type": "reply_arrived", "at": 3000, "kind": "reply", "key": "r1"},
          {"type": "tts_started", "at": 3300}],
        {"type": "vad_start", "at": 5000}, {"type": "vad_end", "at": 5400},
        {"type": "clip_transcribed", "at": 5600, "capture_start": 5000, "text": "Wait!",
         "speaker": "jason", "confidence": "high"},
    ],
    # words arrive over two clips (a filler first): the second one confirms
    "barge_confirms_across_clips": [
        *[{"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 1000},
          {"type": "clip_transcribed", "at": 1200, "capture_start": 0, "text": "Read me the news.",
           "speaker": "jason", "confidence": "high"},
          {"type": "fire", "at": 2600},
          {"type": "reply_arrived", "at": 3000, "kind": "reply", "key": "r1"},
          {"type": "tts_started", "at": 3300}],
        {"type": "vad_start", "at": 5000}, {"type": "vad_end", "at": 5400},
        {"type": "vad_start", "at": 5500},
        {"type": "clip_transcribed", "at": 5600, "capture_start": 5000, "text": "Um,", "speaker": "jason",
         "confidence": "high"},
        {"type": "snap", "at": 5610},
        {"type": "vad_end", "at": 6500},
        {"type": "clip_transcribed", "at": 6700, "capture_start": 5500, "text": "actually skip it.",
         "speaker": "jason", "confidence": "high"},
        {"type": "fire", "at": 9000},
    ],
    # the stop tap still stops her at once, even while ducked
    "stop_tap_while_ducked": [
        *[{"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 1000},
          {"type": "clip_transcribed", "at": 1200, "capture_start": 0, "text": "Read me the news.",
           "speaker": "jason", "confidence": "high"},
          {"type": "fire", "at": 2600},
          {"type": "reply_arrived", "at": 3000, "kind": "reply", "key": "r1"},
          {"type": "tts_started", "at": 3300}],
        {"type": "vad_start", "at": 5000},
        {"type": "user_stop_tap", "at": 5100},
    ],
    # she finishes on her own before the transcript lands: his words are a normal utterance
    "barge_undecided_when_she_ends": [
        *[{"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 1000},
          {"type": "clip_transcribed", "at": 1200, "capture_start": 0, "text": "Read me the news.",
           "speaker": "jason", "confidence": "high"},
          {"type": "fire", "at": 2600},
          {"type": "reply_arrived", "at": 3000, "kind": "reply", "key": "r1"},
          {"type": "tts_started", "at": 3300}],
        {"type": "vad_start", "at": 5000}, {"type": "vad_end", "at": 5800},
        {"type": "tts_ended", "at": 5900},
        {"type": "clip_transcribed", "at": 6000, "capture_start": 5000, "text": "Thanks, that's great.",
         "speaker": "jason", "confidence": "high"},
        {"type": "fire", "at": 9000},
    ],
    # 6b. noise while Alice is thinking never drops her reply
    # live 2026-12-20 15:53: the stitched message went out again, unchanged.
    # A resume that repeats the sent words doesn't supersede…
    "resume_repeats_sent_words": [
        {"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 2000},
        {"type": "clip_transcribed", "at": 2200, "capture_start": 0, "text": "Tell me about the trip.",
         "speaker": "jason", "confidence": "high"},
        {"type": "fire", "at": 3600},
        {"type": "vad_start", "at": 4500}, {"type": "vad_end", "at": 5000},
        {"type": "clip_transcribed", "at": 5200, "capture_start": 4500, "text": "About the trip.",
         "speaker": "unknown", "confidence": "none"},
        {"type": "fire", "at": 9000},
        {"type": "reply_arrived", "at": 9100, "kind": "reply", "key": "real"},
    ],
    # …and a continuation left with no new words (its clip re-heard as noise)
    # is never sent: the supersede is undone and the earlier turn stands.
    "continuation_without_new_words": [
        {"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 2000},
        {"type": "clip_transcribed", "at": 2200, "capture_start": 0, "text": "Tell me about the trip.",
         "speaker": "jason", "confidence": "high"},
        {"type": "fire", "at": 3600},
        {"type": "vad_start", "at": 4500}, {"type": "vad_end", "at": 5000},
        {"type": "clip_transcribed", "at": 5200, "capture_start": 4500, "text": "Especially the hotel.",
         "speaker": "unknown", "confidence": "none"},
        {"type": "clip_transcribed", "at": 5300, "capture_start": 4500, "text": "", "noise": True},
        {"type": "fire", "at": 9000},
        {"type": "snap", "at": 9010},
        {"type": "reply_arrived", "at": 9100, "kind": "reply", "key": "real"},
    ],
    # a wordless sound in his pause (the baby) doesn't push the send out
    "noise_in_pause_does_not_hold_turn": [
        {"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 2000},
        {"type": "clip_transcribed", "at": 2200, "capture_start": 0, "text": "Tell me about the trip.",
         "speaker": "jason", "confidence": "high"},
        {"type": "vad_start", "at": 2600}, {"type": "vad_end", "at": 4800},
        {"type": "clip_transcribed", "at": 5000, "capture_start": 2600, "text": "", "noise": True},
        {"type": "fire", "at": 9000},
    ],
    "noise_while_thinking_keeps_turn": [
        {"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 2000},
        {"type": "clip_transcribed", "at": 2200, "capture_start": 0, "text": "Tell me about the trip.",
         "speaker": "jason", "confidence": "high"},
        {"type": "fire", "at": 3600},
        {"type": "vad_start", "at": 4500}, {"type": "vad_end", "at": 5000},
        {"type": "clip_transcribed", "at": 5200, "capture_start": 4500, "text": "", "noise": True},
        {"type": "snap", "at": 5300},
        {"type": "fire", "at": 9000},
        {"type": "reply_arrived", "at": 9100, "kind": "reply", "key": "real"},
    ],
    # her reply beats the transcript of an unconfirmed resume: the reply
    # stands; his words, once confirmed, are the next message (not a continuation)
    "reply_beats_tentative_resume": [
        {"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 2000},
        {"type": "clip_transcribed", "at": 2200, "capture_start": 0, "text": "Tell me about the trip.",
         "speaker": "jason", "confidence": "high"},
        {"type": "fire", "at": 3600},
        {"type": "vad_start", "at": 4500}, {"type": "vad_end", "at": 6000},
        {"type": "reply_arrived", "at": 6100, "kind": "reply", "key": "r1"},
        {"type": "snap", "at": 6110},
        {"type": "clip_transcribed", "at": 6200, "capture_start": 4500, "text": "Especially the hotel.",
         "speaker": "jason", "confidence": "high"},
        {"type": "fire", "at": 9000},
    ],
    "reply_beats_tentative_noise": [
        {"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 2000},
        {"type": "clip_transcribed", "at": 2200, "capture_start": 0, "text": "Tell me about the trip.",
         "speaker": "jason", "confidence": "high"},
        {"type": "fire", "at": 3600},
        {"type": "vad_start", "at": 4500}, {"type": "vad_end", "at": 5000},
        {"type": "reply_arrived", "at": 5100, "kind": "reply", "key": "r1"},
        {"type": "clip_transcribed", "at": 5300, "capture_start": 4500, "text": "", "noise": True},
        {"type": "fire", "at": 9000},
    ],
    # 8. never talk over him: a reply landing while he talks waits for the floor
    "reply_waits_for_floor": [
        {"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 1000},
        {"type": "clip_transcribed", "at": 1200, "capture_start": 0, "text": "Hi.",
         "speaker": "jason", "confidence": "high"},
        {"type": "fire", "at": 2600},
        {"type": "vad_start", "at": 2900},     # supersede... then a cough
        {"type": "reply_arrived", "at": 3000, "kind": "reply", "key": "r1"},
        {"type": "tts_started", "at": 3050},
        {"type": "snap", "at": 3060},
    ],
    "reply_queued_plays_after_noise": [
        {"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 1000},
        {"type": "clip_transcribed", "at": 1200, "capture_start": 0, "text": "Hi.",
         "speaker": "jason", "confidence": "high"},
        {"type": "fire", "at": 2600},
        {"type": "reply_arrived", "at": 3000, "kind": "reply", "key": "r1"},
        {"type": "vad_start", "at": 3010}, {"type": "vad_end", "at": 3300},
        {"type": "snap", "at": 3310},
        {"type": "clip_transcribed", "at": 3500, "capture_start": 3010, "text": "", "noise": True},
    ],
    # 9. only replies speak
    "status_never_speaks": [
        {"type": "reply_arrived", "at": 100, "kind": "status", "key": "s1"},
        {"type": "reply_arrived", "at": 200, "key": "untagged"},
        {"type": "vad_start", "at": 300}, {"type": "vad_end", "at": 1000},
        {"type": "clip_transcribed", "at": 1200, "capture_start": 300, "text": "Hi.",
         "speaker": "jason", "confidence": "high"},
        {"type": "fire", "at": 2600},
        {"type": "reply_arrived", "at": 2700, "kind": "status", "key": "s2"},
        {"type": "reply_arrived", "at": 2800, "key": "untagged_reply"},
    ],
    "stop_tap": [
        {"type": "vad_start", "at": 0}, {"type": "vad_end", "at": 1000},
        {"type": "clip_transcribed", "at": 1200, "capture_start": 0, "text": "Hi.",
         "speaker": "jason", "confidence": "high"},
        {"type": "fire", "at": 2600},
        {"type": "reply_arrived", "at": 3000, "kind": "reply", "key": "r1"},
        {"type": "tts_started", "at": 3100},
        {"type": "user_stop_tap", "at": 3500},
    ],
    "end_undo": [
        {"type": "end_tap", "at": 1000},
        {"type": "vad_start", "at": 1500},
        {"type": "undo", "at": 4000},
    ],
    "end_undo_late": [
        {"type": "end_tap", "at": 1000},
        {"type": "undo", "at": 6000},
    ],
}

SCRIPT = r"""
import * as tm from %(mod)s;
const scen = %(scen)s;
const out = {};
for (const [name, evs] of Object.entries(scen)) {
  let st = tm.tmInit({at: 0});
  const fx = [];
  const snaps = [];
  let armed = [];
  const run = (ev) => {
    const r = tm.tmStep(st, ev); st = r.st;
    for (const e of r.effects) {
      if (e.do === "arm") armed.push(e.at);
      fx.push({...e, _at: ev.at, _ev: ev.type});
    }
  };
  for (const ev of evs) {
    if (ev.type === "fire") {
      const due = armed.filter(a => a <= ev.at).sort((a, b) => a - b);
      armed = armed.filter(a => a > ev.at);
      for (const a of due) run({type: "window_elapsed", at: a});
      continue;
    }
    if (ev.type === "snap") { snaps.push({floor: tm.tmFloor(st), canSpeak: tm.tmCanSpeak(st), dbg: tm.tmDebug(st),
                                           alice: st.alice.state, utt: st.utt && st.utt.status}); continue; }
    run(ev);
  }
  out[name] = {fx, snaps, alice: st.alice.state, floor: tm.tmFloor(st), utt: st.utt && st.utt.status,
               turns: st.turns, ended: !!st.ended, dbg: tm.tmDebug(st)};
}
// window maths
const W = (pauses, unfinished = false) => {
  let st = tm.tmInit(); st.speakers.jason = {state: "silent", pauses};
  return tm.tmWindowMs(st, "jason", {unfinished});
};
out.windows = {
  fresh: W([]), few: W([2000, 2000]), slow: W(Array(20).fill(2200)), fast: W(Array(20).fill(300)),
  huge: W(Array(20).fill(5000)), unfinishedFresh: W([], true), unfinishedSlow: W(Array(20).fill(3300), true),
  p90: W([400, 500, 600, 700, 800, 900, 1000, 1100, 1200, 2400]),
};
out.labels = [tm.tmLabel("jason", "high"), tm.tmLabel("jason", "low"), tm.tmLabel("unknown", "none"),
              tm.tmLabel("short", "none"), tm.tmLabel("you", "none")];
out.newWords = [tm.tmNewWords("Tell me about the trip.", "Tell me about the trip."),
                tm.tmNewWords("Tell me about the trip.", "Um, the trip. The hotel."),
                tm.tmNewWords("Tell me about the trip.", "uh, um")];
out.cont = tm.parseContinuation(tm.continuationText("Tell me about the trip.", "Tell me about the trip. Especially the hotel."));
console.log(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def out() -> dict:
    mod = json.dumps((SRC / "turn-machine.js").as_uri())
    script = SCRIPT % {"mod": mod, "scen": json.dumps(SCENARIOS)}
    r = subprocess.run(["node", "--input-type=module", "-e", script],
                       capture_output=True, text=True, timeout=30, check=False)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def _fx(o, kind):
    return [e for e in o["fx"] if e["do"] == kind]


def test_unrecognized_is_sent_with_label(out):
    s = _fx(out["unrecognized_sends"], "send")
    assert len(s) == 1 and s[0]["label"] == "unrecognized" and s[0]["text"] == "Turn off the lights."
    assert s[0]["tokens"] == [{"token": "t1", "inherit": None}]


def test_short_clip_is_sent(out):
    s = _fx(out["short_sends"], "send")
    assert len(s) == 1 and s[0]["label"] == "unrecognized" and s[0]["text"] == "Yes."


def test_low_confidence_label(out):
    assert _fx(out["low_conf_sends"], "send")[0]["label"] == "low confidence: Jason"


def test_short_clip_inherits_recent_confident_speaker(out):
    sends = _fx(out["inherit"], "send")
    assert [s["label"] for s in sends] == ["Jason", "low confidence: Jason"]
    assert sends[1]["tokens"] == [{"token": "t2", "inherit": "c1"}]


def test_inheritance_expires(out):
    assert [s["label"] for s in _fx(out["inherit_expired"], "send")] == ["Jason", "unrecognized"]


def test_inheritance_broken_by_another_voice(out):
    labels = [s["label"] for s in _fx(out["inherit_broken_by_other_voice"], "send")]
    # Katie spoke last, confidently: the short "Thanks." inherits Katie, never Jason.
    assert labels == ["Jason", "Katie", "low confidence: Katie"]


def test_clips_ordered_by_capture_start_not_stt(out):
    s = _fx(out["capture_order"], "send")
    assert len(s) == 1
    assert s[0]["text"] == "Yes, it was. But when you get these um you realise it's late."


def test_unfinished_text_extends_window_and_merges(out):
    s = _fx(out["unfinished_waits"], "send")
    assert len(s) == 1, s
    assert s[0]["text"] == "I think my wife is kind of Distant and cold."
    arms = [e["at"] for e in _fx(out["unfinished_waits"], "arm")]
    assert 2000 + 3000 in arms                    # the 3 s unfinished window was armed


def test_finished_uses_default_window(out):
    s = _fx(out["finished_default_window"], "send")
    assert len(s) == 1 and s[0]["_at"] == 2500    # 1000 + 1500 default


def test_window_waits_for_pending_stt(out):
    s = _fx(out["pending_clip_at_window"], "send")
    assert len(s) == 1 and s[0]["_ev"] == "clip_transcribed"


def test_noise_only_is_dropped(out):
    o = out["noise_only_dropped"]
    assert not _fx(o, "send")
    assert _fx(o, "bubble")[-1]["status"] == "dropped"


def test_windows_adapt_and_clamp(out):
    w = out["windows"]
    assert w["fresh"] == 1500 and w["few"] == 1500          # too few samples → default
    assert w["slow"] == 2350                                # p90 2200 + 150
    assert w["fast"] == 1200 and w["huge"] == 3500          # clamped 1.2–3.5 s
    assert w["unfinishedFresh"] == 3000 and w["unfinishedSlow"] == 3450
    assert w["p90"] == 1350                                 # p90 of the list = 1200 (+150)


def test_soft_send_bubble_until_reply(out):
    o = out["soft_then_commit"]
    assert _fx(o, "bubble")[-1]["status"] == "soft"
    assert o["snaps"][0]["alice"] == "thinking"
    c = _fx(o, "commit")
    assert len(c) == 1 and c[0]["_ev"] == "reply_arrived"
    assert o["utt"] is None


def test_resume_while_thinking_supersedes_and_continues(out):
    o = out["supersede"]
    sup = _fx(o, "supersede")
    assert len(sup) == 1 and sup[0]["turn"] == 1
    assert sup[0]["_ev"] == "clip_transcribed"                 # on his words, not the onset
    assert o["snaps"][0]["alice"] == "thinking" and "tentative:supersede" in o["snaps"][0]["dbg"]
    sends = _fx(o, "send")
    assert len(sends) == 2
    assert sends[1]["continues"] == 1
    assert sends[1]["text"] == ('(continues your previous message: "Tell me about the trip.")\n'
                                "Tell me about the trip. Especially the hotel.")
    assert sends[1]["shown"] == "Tell me about the trip. Especially the hotel."
    v = {e["key"]: e["verdict"] for e in _fx(o, "reply")}
    assert v == {"stale": "superseded", "stale2": "superseded", "real": "speak"}
    # one bubble: the grown utterance kept its id through the supersede
    assert len({e["utt"] for e in _fx(o, "bubble")}) == 1
    assert o["turns"]["1"]["status"] == "superseded"


def test_resume_after_reply_is_a_new_turn(out):
    o = out["resume_after_reply_new_turn"]
    assert not _fx(o, "supersede")
    assert len({e["utt"] for e in _fx(o, "bubble")}) == 2


def test_barge_in_ducks_then_confirmed_words_stop_tts(out):
    o = out["barge_in"]
    duck = _fx(o, "duck")
    assert len(duck) == 1 and duck[0]["_at"] == 5000          # onset only ducks her
    assert o["snaps"][0]["alice"] == "speaking"
    st = _fx(o, "stop_tts")
    assert len(st) == 1 and st[0]["why"] == "barge-in" and st[0]["_at"] == 6500   # words confirmed it
    assert o["utt"] == "open" and o["alice"] == "idle"


def test_barge_noise_ducks_then_restores(out):
    o = out["barge_noise_restores"]
    assert [e["_at"] for e in _fx(o, "duck")] == [5000]
    assert [e["_at"] for e in _fx(o, "unduck")] == [5900]
    assert not _fx(o, "stop_tts") and len(_fx(o, "send")) == 1
    assert o["alice"] == "speaking" and o["utt"] is None
    assert o["snaps"][0]["canSpeak"] is True


def test_barge_backchannel_restores(out):
    o = out["barge_backchannel_restores"]
    assert _fx(o, "unduck") and not _fx(o, "stop_tts")
    assert len(_fx(o, "send")) == 1 and o["alice"] == "speaking"


def test_barge_single_stop_word_confirms(out):
    st = _fx(out["barge_stop_word"], "stop_tts")
    assert len(st) == 1 and st[0]["why"] == "barge-in" and st[0]["_at"] == 5600


def test_barge_confirms_across_clips(out):
    o = out["barge_confirms_across_clips"]
    assert o["snaps"][0]["alice"] == "speaking"                # "Um," alone decides nothing
    assert [e["_at"] for e in _fx(o, "stop_tts")] == [6700]
    sends = _fx(o, "send")
    assert sends[-1]["text"] == "Um, actually skip it."


def test_stop_tap_still_instant_while_ducked(out):
    o = out["stop_tap_while_ducked"]
    st = _fx(o, "stop_tts")
    assert len(st) == 1 and st[0]["why"] == "tap" and st[0]["_at"] == 5100
    assert o["alice"] == "idle"


def test_barge_undecided_when_she_ends(out):
    o = out["barge_undecided_when_she_ends"]
    assert [e["_at"] for e in _fx(o, "unduck")] == [5900] and not _fx(o, "stop_tts")
    assert _fx(o, "send")[-1]["text"] == "Thanks, that's great."


def test_noise_while_thinking_does_not_supersede(out):
    o = out["noise_while_thinking_keeps_turn"]
    assert not _fx(o, "supersede")
    assert len(_fx(o, "send")) == 1
    assert o["snaps"][0]["alice"] == "thinking"
    assert {e["key"]: e["verdict"] for e in _fx(o, "reply")} == {"real": "speak"}
    assert o["turns"]["1"]["status"] == "answered"


def test_resume_repeating_sent_words_keeps_turn(out):
    o = out["resume_repeats_sent_words"]
    assert not _fx(o, "supersede") and len(_fx(o, "send")) == 1
    assert {e["key"]: e["verdict"] for e in _fx(o, "reply")} == {"real": "speak"}


def test_continuation_without_new_words_is_not_sent(out):
    o = out["continuation_without_new_words"]
    assert len(_fx(o, "supersede")) == 1
    assert len(_fx(o, "send")) == 1                           # never re-sent
    un = _fx(o, "unsupersede")
    assert len(un) == 1 and un[0]["turn"] == 1
    assert o["snaps"][0]["alice"] == "thinking" and o["snaps"][0]["utt"] == "soft"
    assert {e["key"]: e["verdict"] for e in _fx(o, "reply")} == {"real": "speak"}
    assert o["turns"]["1"]["status"] == "answered"
    assert out["newWords"] == [[], ["hotel"], []]


def test_noise_in_pause_does_not_hold_turn(out):
    s = _fx(out["noise_in_pause_does_not_hold_turn"], "send")
    # sent as soon as the noise verdict lands (2000 + 1500 window already
    # passed), not 1.5 s after the noise ended
    assert len(s) == 1 and s[0]["text"] == "Tell me about the trip." and s[0]["_at"] == 5000


def test_reply_beats_tentative_resume(out):
    o = out["reply_beats_tentative_resume"]
    assert not _fx(o, "supersede")
    assert {e["key"]: e["verdict"] for e in _fx(o, "reply")} == {"r1": "speak"}
    assert o["snaps"][0]["canSpeak"] is False                  # waits: his clip is undecided
    sends = _fx(o, "send")
    assert [s["text"] for s in sends] == ["Tell me about the trip.", "Especially the hotel."]
    assert sends[1]["continues"] == 0
    # never dropped: the reply waits for the floor, then plays after his send
    assert _fx(o, "play")[-1]["_ev"] == "window_elapsed" and o["alice"] == "reply_queued"


def test_reply_beats_tentative_noise_then_plays(out):
    o = out["reply_beats_tentative_noise"]
    assert not _fx(o, "supersede") and len(_fx(o, "send")) == 1
    assert {e["key"]: e["verdict"] for e in _fx(o, "reply")} == {"r1": "speak"}
    assert _fx(o, "play")[0]["_ev"] == "clip_transcribed"      # floor freed by the noise verdict


def test_never_start_tts_while_he_talks(out):
    o = out["reply_waits_for_floor"]
    # an onset at 2.9 s is unconfirmed, so the reply at 3.0 s stands — but it
    # waits for the floor while his clip is undecided
    assert {e["key"]: e["verdict"] for e in _fx(o, "reply")} == {"r1": "speak"}
    assert not _fx(o, "play")
    assert _fx(o, "stop_tts")[0]["why"] == "floor"
    assert o["snaps"][0]["canSpeak"] is False


def test_queued_reply_plays_once_floor_free(out):
    o = out["reply_queued_plays_after_noise"]
    assert o["snaps"][0]["canSpeak"] is False                 # pausing inside his window
    plays = _fx(o, "play")
    assert plays[-1]["_ev"] == "clip_transcribed"


def test_only_replies_speak(out):
    v = {e["key"]: e["verdict"] for e in _fx(out["status_never_speaks"], "reply")}
    assert v == {"s1": "show", "untagged": "show", "s2": "show", "untagged_reply": "speak"}


def test_stop_tap(out):
    o = out["stop_tap"]
    assert _fx(o, "stop_tts")[0]["why"] == "tap" and o["alice"] == "idle"


def test_end_and_undo(out):
    o = out["end_undo"]
    assert _fx(o, "end")[0]["undoUntil"] == 5000
    assert _fx(o, "resume") and not o["ended"]
    assert not _fx(o, "bubble")                     # speech while ended is ignored
    late = out["end_undo_late"]
    assert not _fx(late, "resume") and late["ended"]


def test_labels_and_continuation_round_trip(out):
    assert out["labels"] == ["Jason", "low confidence: Jason", "unrecognized", "unrecognized", "unrecognized"]
    assert out["cont"] == {"prev": "Tell me about the trip.", "text": "Tell me about the trip. Especially the hotel."}


def test_live_hidden_replies_timeline(out):
    """The 2026-12-20 live test: replies landing after he resumed but before
    his continuation went out are shown AND spoken; only a reply that arrives
    after the continuation was sent is superseded (still shown, marked)."""
    o = out["live_hidden_replies"]
    v = {e["key"]: e["verdict"] for e in _fx(o, "reply")}
    assert v == {"A1": "speak", "A2": "superseded", "A3": "speak"}
    assert o["snaps"][0]["alice"] == "idle"                     # T1 superseded on his words
    un = _fx(o, "unsupersede")
    assert len(un) == 1 and un[0]["turn"] == 1                  # A1 revives T1: his bubble is back
    assert o["snaps"][1]["canSpeak"] is False                    # he is still talking: A1 waits
    sends = _fx(o, "send")
    # T2 is a fresh turn with only what he said after resuming (not a continuation of answered T1)
    assert sends[1]["continues"] == 0
    assert sends[1]["text"] == "So that took a really long time to show up. Well"
    # A1 plays as soon as he's done, then Alice is back to thinking about T2
    assert _fx(o, "play")[0]["_ev"] == "window_elapsed" and _fx(o, "play")[0]["_at"] == 18700
    assert o["snaps"][2]["alice"] == "reply_queued"
    assert o["snaps"][3]["alice"] == "thinking" and "#2" in o["snaps"][3]["dbg"]
    # T3 continues T2 (A2 arrived after it went out → superseded, A3 speaks)
    assert sends[2]["continues"] == 2
    assert [s["turn"] for s in _fx(o, "supersede")] == [1, 2]
    assert o["turns"]["1"]["status"] == "answered" and o["turns"]["2"]["status"] == "superseded"


def test_baby_crying_during_tts_never_stops_her(out):
    o = out["baby_during_tts"]
    stops = _fx(o, "stop_tts")
    # only Jason's real words at 16 s stop her; the crying never did
    assert [(e["why"], e["_at"]) for e in stops] == [("barge-in", 17200)]
    assert len([e for e in _fx(o, "duck") if e["_at"] < 16000]) == 1    # the first onset only
    assert o["snaps"][0]["alice"] == "speaking" and o["snaps"][1]["alice"] == "speaking"
    # the first wordless clip restores her at once (was: held until the crying stopped)
    assert _fx(o, "unduck")[0]["_at"] == 5800
    assert "tentative" not in o["snaps"][1]["dbg"]                      # nothing left undecided
    assert len(_fx(o, "send")) == 1


def test_baby_crying_while_thinking_keeps_turn_and_reply_speaks(out):
    o = out["baby_while_thinking"]
    assert not _fx(o, "supersede")
    assert len(_fx(o, "send")) == 1
    assert {e["key"]: e["verdict"] for e in _fx(o, "reply")} == {"r1": "speak"}
    assert o["snaps"][0]["canSpeak"] is True                            # crying holds no floor
    assert _fx(o, "play") and not _fx(o, "stop_tts")
    assert o["turns"]["1"]["status"] == "answered" and o["alice"] == "idle"


def test_talk_over_revived_reply_barges_and_sends(out):
    o = out["talk_over_revived_reply"]
    assert {e["key"]: e["verdict"] for e in _fx(o, "reply")} == {"A1": "speak"}
    assert [e["why"] for e in _fx(o, "stop_tts")] == ["barge-in"]
    sends = [s["text"] for s in _fx(o, "send")]
    assert sends == ["Tell me about the trip.", "And the hotel", "Okay stop, what about food?"]
