// <alice-chat> — shared chat UI for Alice web surfaces.
//
// Vanilla web component, Shadow DOM, zero framework deps. Imports pure
// helpers from ``chat-helpers.js`` and uses bundled ``marked.min.js``
// for mini-markdown rendering.
//
// Attributes (all optional, strings):
//   endpoint     POST URL for sending a message       default "/api/chat"
//   history      GET  URL for fetching history         default = endpoint
//   stream       EventSource URL (SSE)                 default "/api/chat/stream"
//   react-url    POST URL for emoji reactions          default "" (off)
//   instance-id  short label shown in the header       default ""
//   channel      channel / room name                   default "default"
//   max-files    override MAX_FILES                    default 5
//   poll-ms      fallback poll interval                default 5000
//   private-url  the words of private calls: POST <url>/delete {id}      default "" (off)
//   mutate-url   POST URL for rewind / edit / delete   default "" (off)
//   fit-viewport boolean: app-like page layout          default off
//   voice-url    voice API base (push-to-talk + hands-free conversation mode) default "" (off)
//   activity     boolean: keep a place for the "what Alice is doing" line
//                from the start (it shows anyway once the backend sends it)
//   pending-from-history boolean: keep the working bar up for the newest
//                unanswered question in the history   default off
//
// The element can be taken off the page and put back (CozyHem moves one
// element between tabs): stream, poll and timers stop while it's off and
// resume, caught up, when it returns.
//
// ``fit-viewport``: while the element is rendered (not display:none) the
// page itself stops scrolling — <html> gets class ``ac-fit-viewport`` and
// the custom properties ``--ac-vvh`` / ``--ac-vv-top`` (the *visual*
// viewport's height / offset in px, so on iOS they shrink to the space
// above the on-screen keyboard), plus ``ac-keyboard-open`` while a soft
// keyboard is up. The host's CSS uses those to size its header + chat
// column to the screen; only the message log scrolls. Removed again when
// the element is hidden (tab switch) or disconnected.
//
// Message actions (when ``mutate-url`` and/or ``voice-url`` is set):
// long-press a bubble on touch, right-click or hover-"⋯" on desktop →
// Copy (always; plus Copy code per code block) / Reply /
// Read aloud (voice-url; any message) / Rewind to here / Edit /
// Delete. The backend mutates the display log AND Alice's real model
// context (see web_components/alice_chat/history_ops.py), so every
// destructive action is confirmed with a server dry-run first.
//
// Methods:
//   refresh()  — re-fetch history and render
//   clear()    — hide messages older than now (local view only)
//   sendText(s)— programmatic send (same path as the composer)
//
// Events (CustomEvent, bubbles=true, composed=true):
//   alice-chat-send   detail: {text, files, replyTo}
//   alice-chat-reply  detail: {row}
//   alice-chat-error  detail: {phase, error}
//   alice-chat-voice  detail: {text}                 a transcript about to be sent
//   alice-chat-conversation detail: {on, reason?}    conversation mode toggled
//   alice-chat-speaking detail: {who: "she"|"they"|"nobody"}   her voice; in conversation mode his, too
//   alice-chat-voice-metrics detail: {total_ms, vad_ms, stt_ms, alice_ms, tts_ms, …}
//   alice-chat-listen       detail: {kind: "table"|"transcript"|"fireside", on, reason?, game?, label?, names?}
//   alice-chat-table-verdict detail: {verdict}         table mode's classifier answer
//   alice-chat-fireside-verdict detail: {verdict}       fireside mode's speak/hold decision
//   alice-chat-fireside-discarded detail: {}            a fireside talk was rewound away
//   alice-chat-transcript   detail: {id, final, ok}     a transcript cleanup pass finished
//
// Voice modes (the grid button next to the conversation toggle; voice-url):
//   Table — open mic at a game table; a diarized transcript of the table
//     stays in one collapsible "Table talk" block. Alice gets a turn only when
//     named ("Alice, …") or when `${voice-url}/table/classify` (word prefilter
//     → local model) says a rules question came up; the turn carries the
//     recent window + the game + a rules-expert framing (tableMessage). Text
//     only unless the bar's read-aloud toggle is on.
//   Fireside — open mic while people talk; silent by default. The
//     talk stays in this tab ("Your talk", never stored). Alice gets a
//     turn when named / Ask, or when `${voice-url}/fireside/decide` (rolling
//     window → prefilter → local model, growing cooldown) says reflect /
//     de-escalate / rebalance / check-in / close / safety. Read-aloud on by
//     default. Wrap up → closing pass → Save summary or Discard (rewinds the
//     session out of the chat + Alice's context via mutate-url).
//   Transcribe — a separate view: raw lines stream to
//     `${voice-url}/transcripts/<id>/lines` (append-only; unsaved ones kept in
//     localStorage), periodic `/cleanup` passes return clean prose, margin
//     notes and a rolling summary; Stop & save runs the final pass. Saved
//     sessions: reopen, resume, download markdown.
//
// Live replies (optional, backend-driven): SSE events
//   {type:"chat.draft", turn_id, reply_index, text}   whole reply text so far
//   {type:"chat.draft_cancel", turn_id, reply_index}
//   {type:"chat.looking", turn_id, on}                conversation mode: a tool has begun
//                       since her last words; "Still looking." if that takes long
//   {type:"chat.step", turn_id, tool, phase, detail?}  "working…" label
//                       (phase "progress": detail = tool status line)
//   {type:"chat.activity", turn_id, state}            "thinking…" / "writing…"
//   {type:"chat.turn", turn_id, phase:"start"|"end", since?, outcome?}
//   {type:"alice.activity", state:"working"|"idle"|"offline"|"unknown", text,
//                     now, since?, jobs?:[{text, since}]}   status line under the
//                       header. Re-sent at least every 10 s; when it stops coming
//                       the line says so instead of keeping the last text.
//   {type:"snapshot", drafts?:[chat.draft…], working?, since?, activity?, step?, detail?,
//                     traces?:[trace row…]}
//   {type:"chat.trace", turn_id, step, after_at?}    one thinking / tool-call step
//                       (after_at: the user message the turn answers — status-
//                       site rows have no turn_id; the block anchors below it)
//
// Thinking + tool-call block (optional, backend-driven — alice-console
// with ALICE_CONSOLE_CHAT_TRACE): ``chat.trace`` steps and stored rows
// with ``variant: "trace"`` ({turn_id, steps, duration_s?}) render as ONE
// collapsible block per turn, not a message bubble: muted monospace,
// "Thinking · 3 steps · 42s" summary, collapsed by default. Expanded it
// lists each step — thinking text, tool name + input + short result (all
// already redacted/truncated server-side; rendered as text, never HTML).
// Expansion is remembered per turn in localStorage.
//
// No turn timeout: the working bar (with elapsed time) stays up until the
// backend says the turn ended or Alice's reply lands. Streamed draft text
// is never dropped on an error or a reconnect — an unfinished draft stays
// on screen (marked interrupted) until a stored row supersedes it.
// render a streaming bubble that updates in place (one repaint per
// animation frame) and is replaced by the stored row carrying the same
// ``turn_id`` + ``reply_index``. Backends without them are unaffected.
//
// Send: a 2xx (incl. 202 Accepted) means the message landed; the reply
// arrives over SSE / the poll. On a network error the component checks
// server history for its ``client_id`` before declaring failure, and a
// failed bubble offers "Retry" with the same ``client_id`` (idempotent).
//
// Queued: a user row with ``queued: true`` (sent while Alice's turn is
// running, not yet read by her) renders dashed/muted with "⏳ Queued ·
// waiting for current step". The backend clears the flag on the same row
// once she ingests it (steered in at her next step, or the next turn
// starts) and the bubble switches to a normal one in place. With
// ``send-now-url`` set (default: ``cancel-url`` with ``/send-now``), a
// queued bubble shows a visible "⚡ Send now" button (plus "✎ Edit" when
// Edit can take it out of the queue): POST ``{target}`` → the backend
// injects it into Alice's running turn as a mid-turn correction.
//
// Typing on a touch device (box focused or not empty) collapses the
// composer to the text box + an inline Send: attach, the voice toolbar
// and its status line hide (CSS only — their state carries on) and come
// back on blur with an empty box. Not while a voice mode is running.
//
// No globals. Component is independent per instance.

import {
  isSilentText,
  ttsSource,
  orderMoves,
  parseIso,
  MAX_FILES,
  MAX_PER_FILE,
  ACCEPT,
  STICK_THRESHOLD_PX,
  LOAD_OLDER_THRESHOLD_PX,
  CHAT_PAGE_SIZE,
  isNearTop,
  isNearBottom,
  chatRowKey,
  newClientId,
  matchPendingEcho,
  earliestAt,
  shouldSubmitOnKey,
  imageFilesFromClipboard,
  attachmentName,
  validateAttachment,
  chatTextToHtml,
  stripLeadingQuoteBlock,
  LONG_PRESS_MS,
  longPressMoved,
  rowIsActionable,
  QUICK_REACTS,
  summarizeReactions,
  reactionsSignature,
  copyTextOf,
  keepSelection,
  copyToClipboard,
  replyPreview,
  describeMutation,
  isVideoAttachment,
  isAudioAttachment,
  attachmentDownloadHref,
  formatBytes,
  uploadProgressLabel,
  sendErrorMessage,
  authStateOf,
  mayBeAuthFailure,
  unsentKey,
  jumpButtonState,
  distanceFromBottom,
  workingLabel,
  activityLost,
  activityView,
  mergeTraceStep,
  traceSummary,
  traceStepMeta,
  loadOpenTraces,
  saveOpenTraces,
  PTT_MAX_MS,
  PTT_MIN_MS,
  SPEAK_PREF_KEY,
  pttReleaseAction,
  PTT_PREROLL_MS,
  MIC_WARM_MS,
  MIC_TAIL_MS,
  STT_UPLOAD_RATE,
  trimPreroll,
  concatF32,
  resampleTo,
  encodeWav16,
  hasSignal,
  micUnavailableReason,
  shouldSpeakRow,
  spokenKey,
  CONV_PREROLL_MS,
  CONV_TRAIL_KEEP_MS,
  CONV_REOPEN_GRACE_MS,
  CONV_CONTINUE_SILENCE_MS,
  CONV_MERGE_SILENCE_MS,
  CONV_MAX_MERGES,
  CONV_MIN_SPEECH_MS,
  CONV_IDLE_MS,
  convIdleMs,
  quietText,
  frameDb,
  frameFlatness,
  vadInit,
  vadStep,
  CONV_DUCK_VOLUME,
  CONV_TENTATIVE_CUT_MS,
  CONV_TENTATIVE_END_SILENCE_MS,
  transcriptVerdict,
  readAloudLabel,
  setAudioSession,
  speakerLabel,
  convNeedsTap,
  ASK_WHO_TEXT,
  ASK_WHO_WINDOW_MS,
  awaitsMore,
  speakableChunks,
  draftSpeech,
  commonPrefixLen,
  pausesMicForPlayback,
  convLabel,
  micSessionBind,
  micSessionActive,
  CONV_END_SILENCE_MS,
  LISTEN_MAX_UTTER_MS,
  TABLE_GAMES,
  TABLE_CLASSIFY_DEBOUNCE_MS,
  TABLE_COOLDOWN_MS,
  TABLE_NAME_WAIT_MS,
  clipLines,
  groupLines,
  addressesAlice,
  addressedOnly,
  tableMessage,
  parseTableMessage,
  tableWindow,
  txShouldCleanup,
  TX_NOTE_LABELS,
  TX_PENDING_KEY,
  cleanedUpto,
  fmtClock,
  FIRESIDE_MIN_NEW_LINES,
  FIRESIDE_DECIDE_DEBOUNCE_MS,
  FIRESIDE_QUIET_CHECK_MS,
  FIRESIDE_CLIENT_FLOOR_MS,
  FIRESIDE_DANGER_MS,
  FIRESIDE_SAFETY_CONTEXT,
  FIRESIDE_WINDOW_LINES,
  FIRESIDE_CLOSE_LINES,
  FIRESIDE_LOUD_DB,
  FIRESIDE_OPEN_KEY,
  openTalks,
  firesideDiscardImpact,
  firesideRecoverText,
  firesideAddressed,
  splitClipMs,
  bareUrlLinks,
  baseSpeaker,
  firesideTalk,
  firesideMessage,
  parseFiresideMessage,
  firesideDecideLines,
  firesideHistory,
  firesideDirective,
  firesideVoices,
  stripFiresideDirectives,
  median,
  canSendNow,
  sendNowOutcome,
  sendNowView,
  composerTyping,
  historyRefreshEvent,
  STILL_LINES,
  stillDue,
  pcm16,
} from "./chat-helpers.js";
import {
  tmInit,
  TM_UNDO_MS,
  TM_WINDOW_CONV_MS,
  tmStep,
  tmCanSpeak,
  tmNoisy,
  tmDebug,
  tmUttText,
  tmPausesOf,
  tmSpeakerOf,
  tmUttLiveText,
  tmPartialEvent,
  tmHearing,
  tmStreamOpen,
  parseContinuation,
} from "./turn-machine.js";
import { lineIsOn, talkOnLine } from "./conversation-line.js";
import { AsSaid, parseWords, visible } from "./as-said.js";
import { MediaViewer, guardAppNavigation, wireShareSave } from "./lightbox.js";

// /transcribe's JSON (or a stream's final pass, same shape) → the client's view.
function voiceResult(data) {
  return {text: String(data.text || "").trim(), ms: Number(data.ms) || null,
    speaker: data.speaker || null, voiceToken: data.voice_token || null,
    clipId: data.clip_id || null, noise: !!data.noise,
    speechS: data.speech_s == null ? null : Number(data.speech_s),
    ...(Array.isArray(data.affect) ? {affect: data.affect} : {})};
}

// Per-speaker pause history (adaptive end of turn) across sessions, and the
// debug strip toggle.
const TM_PAUSES_KEY = "alice-chat:turn-pauses";
// Word mode: no partial for this long on an open stream → the server is stuck.
const CONV_STREAM_STALL_MS = 3000;
const TM_DEBUG_KEY = "alice-chat:turn-debug";
// A message of hers with this id, as the conversation on the server names it (``_lineSays``).
const lineKey = (id) => `said:${id}`;

// Voice-mode icons (static markup; no emoji font needed).
const MIC_SVG = '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="2" width="6" height="12" rx="3"/><path d="M5 10v1a7 7 0 0 0 14 0v-1"/><path d="M12 18v4"/></svg>';
const MIC_OFF_SVG = '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="2" width="6" height="12" rx="3"/><path d="M5 10v1a7 7 0 0 0 14 0v-1"/><path d="M12 18v4"/><path class="slash" d="M3 3l18 18"/></svg>';
const SPEAKER_SVG = '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M11 5 6 9H2v6h4l5 4z"/><path class="wave" d="M15.5 8.5a5 5 0 0 1 0 7"/><path class="wave" d="M19 5a10 10 0 0 1 0 14"/><path class="mute" d="M22 9l-6 6M16 9l6 6"/></svg>';
const END_SVG = '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg>';
const CLIP_SVG = '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 11.5l-8.6 8.6a5 5 0 0 1-7.1-7.1l8.6-8.6a3.3 3.3 0 0 1 4.7 4.7l-8.6 8.6a1.7 1.7 0 0 1-2.4-2.4l7.9-7.9"/></svg>';
const CONV_SVG = '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M4 10v4M8 7v10M12 4v16M16 7v10M20 10v4"/></svg>';
const MODES_SVG = '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round" aria-hidden="true"><rect x="4" y="4" width="6.5" height="6.5" rx="1.5"/><rect x="13.5" y="4" width="6.5" height="6.5" rx="1.5"/><rect x="4" y="13.5" width="6.5" height="6.5" rx="1.5"/><rect x="13.5" y="13.5" width="6.5" height="6.5" rx="1.5"/></svg>';
const STOP_SVG = '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true"><rect x="6" y="6" width="12" height="12" rx="2" fill="currentColor"/></svg>';
// 10 ms of silence: played inside a user gesture so iOS lets the same
// <audio> element auto-play Alice's replies later.
const SILENT_WAV = "data:audio/wav;base64,UklGRsQAAABXQVZFZm10IBAAAAABAAEAQB8AAIA+AAACABAAZGF0YaAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA";

// Checklist glyph for the "About: <todo>" chips (static markup; no emoji font needed).
const REACT_SVG = '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" '
  + 'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20.5 10.5a9 9 0 1 1-7-7.4"/>'
  + '<path d="M8 14.5s1.4 2 4 2 4-2 4-2M9 9.5h.01M15 9.5h.01M19 2v6M16 5h6"/></svg>';
const TODO_ICON_SVG = '<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" '
  + 'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
  + '<path d="M2.5 4.5l1.5 1.5 2.5-2.5M2.5 11l1.5 1.5 2.5-2.5M9 5h4.5M9 11.5h4.5"/></svg>';

const HTML = `
<section class="chat-shell" part="shell">
  <header class="chat-header" part="header">
    <div class="meta">
      <h2 part="title"><slot name="title">Chat</slot></h2>
      <p class="muted">
        <span class="instance" part="instance"></span>
        <span class="sep" aria-hidden="true">·</span>
        <span class="backend" part="backend">connecting…</span>
      </p>
    </div>
    <div class="actions">
      <slot name="actions"></slot>
      <button type="button" class="btn-link" data-action="clear" part="btn-clear">Clear view</button>
    </div>
  </header>
  <div class="activity" part="activity" hidden>
    <button type="button" class="activity-line" aria-expanded="false">
      <span class="activity-dot" aria-hidden="true"></span>
      <span class="activity-text"></span>
      <span class="activity-time"></span>
      <span class="activity-more" hidden></span>
    </button>
    <ul class="activity-jobs" aria-label="Background jobs" hidden></ul>
  </div>
  <div class="log-wrap">
    <div class="chat-log" part="log" role="log" aria-live="polite" aria-relevant="additions"></div>
    <button type="button" class="jump-latest" part="jump-latest" hidden
            aria-label="Jump to latest messages">
      <span class="jump-arrow" aria-hidden="true">↓</span>
      <span class="jump-label"></span>
    </button>
  </div>
  <section class="tx-view" part="transcript" hidden>
    <div class="tx-bar" part="transcript-bar" data-state="">
      <span class="tb-dot" aria-hidden="true"></span>
      <span class="tx-state" part="transcript-state" aria-live="polite"></span>
      <span class="tx-acts">
        <button type="button" class="tx-btn tx-rec">Pause</button>
        <button type="button" class="tx-btn tx-stop">Stop &amp; save</button>
        <button type="button" class="tx-btn tx-list-btn">Sessions</button>
        <button type="button" class="tx-btn tx-close">Chat</button>
      </span>
    </div>
    <div class="tx-scroll">
      <article class="tx-doc">
        <h3 class="tx-title"></h3>
        <section class="tx-summary" part="transcript-summary">
          <h4>Summary</h4>
          <div class="tx-summary-body"></div>
        </section>
        <div class="tx-seg">
          <button type="button" data-v="clean" aria-pressed="true">Clean</button>
          <button type="button" data-v="raw" aria-pressed="false">Raw</button>
          <a class="tx-btn tx-dl" hidden>Download .md</a>
        </div>
        <div class="tx-body" part="transcript-body"></div>
      </article>
      <section class="tx-sessions" hidden>
        <div class="tx-sessions-head"><h3>Transcripts</h3>
          <button type="button" class="tx-btn tx-new">New transcript</button></div>
        <ul class="tx-list"></ul>
      </section>
    </div>
  </section>
  <div class="chat-working" part="working" hidden>
    <span class="working-dot" aria-hidden="true"></span>
    <span class="working-label">Alice is working…</span>
  </div>
  <form class="chat-composer" part="composer" autocomplete="off">
    <div class="edit-strip" part="edit-strip" hidden>
      <span class="edit-strip-body">
        <span class="edit-strip-head"><b>✎ Editing</b> <span class="edit-strip-quote"></span></span>
        <span class="edit-strip-note" aria-live="polite"></span>
      </span>
      <button type="button" class="edit-strip-x" aria-label="Cancel edit" title="Cancel edit">✕</button>
    </div>
    <div class="reply-strip" part="reply-strip" hidden>
      <span class="reply-strip-body"></span>
      <button type="button" class="reply-strip-x" aria-label="Cancel reply" title="Cancel reply">✕</button>
    </div>
    <div class="about-strip" part="about-strip" hidden>
      <span class="about-chip" part="about-chip"><span class="about-chip-icon" aria-hidden="true">${TODO_ICON_SVG}</span><span class="about-chip-label">About:</span> <span class="about-chip-title"></span></span>
      <button type="button" class="about-strip-x" aria-label="Remove the todo reference" title="Remove">✕</button>
    </div>
    <div class="attachments" part="attachments" hidden></div>
    <button type="button" class="signin-banner" part="signin-banner" role="alert" hidden>Signed out — tap to sign in</button>
    <button type="button" class="conn-banner" part="conn-banner" role="alert" hidden></button>
    <div class="unsent-clip" part="unsent-clip" hidden>
      <span class="unsent-clip-label">Unsent voice clip</span>
      <button type="button" class="unsent-clip-send">Send it</button>
      <button type="button" class="unsent-clip-x">Discard</button>
    </div>
    <p class="composer-error" part="composer-error" role="alert" hidden></p>
    <div class="conv-bar" part="conv-bar" data-state="" hidden>
      <button type="button" class="conv-main" part="conv-main" disabled>
        <span class="conv-dot" aria-hidden="true"></span>
        <span class="conv-label" part="conv-label" aria-live="polite"></span>
      </button>
      <button type="button" class="conv-mute" part="btn-conv-mute" aria-pressed="false"
              aria-label="Mute microphone" title="Mute microphone (headset mute button too, where the browser supports it)">${MIC_OFF_SVG}<span>Mute</span></button>
      <button type="button" class="conv-end" part="btn-conv-end" aria-label="End conversation"
              title="End conversation">${END_SVG}<span>End</span></button>
    </div>
    <div class="turn-debug" part="turn-debug" hidden></div>
    <div class="conv-toast" part="conv-toast" role="status" hidden>
      <span class="conv-toast-text">Conversation ended</span>
      <button type="button" class="conv-undo" part="btn-conv-undo">Undo</button>
    </div>
    <div class="table-bar" part="table-bar" data-state="" hidden>
      <span class="tb-dot" aria-hidden="true"></span>
      <span class="tb-pill" part="fireside-pill" hidden>● Mic on · private</span>
      <span class="table-label" part="table-label" aria-live="polite"></span>
      <button type="button" class="tb-btn table-resume" hidden>Resume</button>
      <button type="button" class="tb-btn table-ask" title="Send the recent table talk to Alice now">Ask</button>
      <button type="button" class="tb-btn table-tts" aria-pressed="false" aria-label="Read Alice's answers aloud"
              title="Read Alice's answers aloud (off: text only)">${SPEAKER_SVG}</button>
      <button type="button" class="tb-btn table-end">End</button>
    </div>
    <textarea
      part="textarea"
      placeholder="Ask Alice…"
      rows="2"
      aria-label="Message Alice"
      autocorrect="on"
      autocapitalize="sentences"
      spellcheck="false"></textarea>
    <div class="composer-row">
      <label class="btn-link btn-attach" part="btn-attach" title="Attach files" aria-label="Attach files">
        <input type="file" multiple hidden accept="${ACCEPT}">
        ${CLIP_SVG}<span class="attach-text">Attach</span>
      </label>
      <span class="voice-ctl" part="voice" hidden>
        <button type="button" class="voice-btn mic" part="btn-mic"
                aria-label="Talk to Alice (hold, or tap to start and tap to send)"
                title="Hold to talk · tap to start, tap again to send">${MIC_SVG}</button>
        <button type="button" class="voice-btn conv" part="btn-conversation"
                aria-pressed="false" aria-label="Conversation mode (hands-free)"
                title="Conversation mode: just talk, Alice answers out loud">${CONV_SVG}</button>
        <button type="button" class="voice-btn modes" part="btn-modes" aria-haspopup="dialog"
                aria-label="Voice modes" title="Voice modes: conversation, table (rules expert), transcribe">${MODES_SVG}</button>
        <button type="button" class="voice-btn speaker" part="btn-speaker"
                aria-pressed="false" aria-label="Read Alice's replies aloud"
                title="Read Alice's replies aloud (off: text only)">${SPEAKER_SVG}</button>
        <button type="button" class="voice-btn stop" part="btn-stop-audio"
                aria-label="Stop speaking" title="Stop speaking" hidden>${STOP_SVG}</button>
        <span class="voice-status" part="voice-status" aria-live="polite"></span>
      </span>
      <span class="send-wrap">
        <button type="submit" class="btn-primary" part="btn-send">Send</button>
        <span class="send-hint" part="send-hint" id="ac-send-hint" role="tooltip">Enter to send · Shift+Enter for newline</span>
      </span>
    </div>
  </form>
</section>
<p class="offscreen" aria-live="polite" data-role="status"></p>
<div class="offscreen said-lines" aria-live="polite"></div>
<div class="copy-toast" part="copy-toast" role="status" aria-live="polite" hidden>Copied</div>
<div class="msg-sheet-backdrop" part="sheet-backdrop" hidden>
  <div class="msg-sheet" part="sheet" role="dialog" aria-modal="true" aria-label="Message actions">
    <div class="sheet-excerpt"></div>
    <div class="sheet-body"></div>
  </div>
</div>
`;

// Component-authored stylesheet (adoptedStyleSheets when supported, else
// <style> inline). Design-token compatible: uses CSS custom properties so
// hosts can override via :host.
const STYLE = `
:host {
  display: block;
  --ac-bg: var(--surface, #0f1116);
  --ac-fg: var(--text, #e8e8ea);
  --ac-muted: var(--muted, #8a8a95);
  --ac-border: var(--border, rgba(255,255,255,0.08));
  --ac-bubble-alice: var(--bubble-alice, #1b1d25);
  --ac-bubble-jason: var(--bubble-jason, #2a3a66);
  --ac-primary: var(--primary, #3a5f8f);
  --ac-primary-fg: var(--primary-fg, #fff);
  --ac-radius: 10px;
  --ac-pad: 12px;
  --ac-mono: ui-monospace, Menlo, Consolas, monospace;
  --ac-sans: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
  color: var(--ac-fg);
  font-family: var(--ac-sans);
  box-sizing: border-box;
}
*, *::before, *::after { box-sizing: inherit; }
.chat-shell {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 300px;
  background: var(--ac-bg);
  border: 1px solid var(--ac-border);
  border-radius: var(--ac-radius);
  overflow: hidden;
}
/* Sized by the host to the screen: never force a taller shell than the
   space left above the keyboard (that would push the composer off). */
:host([fit-viewport]) .chat-shell { min-height: 0; }
/* Soft keyboard up (set by the fit-viewport manager): a phone has ~350px
   left, so drop the chat's own title row (the page header stays) and
   tighten the composer — the thread keeps a usable slice. */
:host([keyboard-open]) .chat-header { display: none; }
:host([keyboard-open]) .chat-composer { padding: 8px var(--ac-pad); }
:host([keyboard-open]) .chat-composer textarea { min-height: 0; }
.chat-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 10px var(--ac-pad);
  border-bottom: 1px solid var(--ac-border);
}
.chat-header h2 { margin: 0; font-size: 1rem; }
.chat-header .meta { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.chat-header .muted { color: var(--ac-muted); font-size: 0.8rem; margin: 0; }
.chat-header .sep { margin: 0 6px; opacity: 0.6; }
.chat-header .backend.err { color: #e06060; }
.chat-header .actions { display: flex; gap: 8px; align-items: center; }
/* What Alice is doing right now: one line, tap for the rest. */
.activity { flex: none; border-bottom: 1px solid var(--ac-border); font-size: 0.85rem; }
.activity[hidden] { display: none; }
.activity-line {
  display: flex; align-items: center; gap: 8px; width: 100%; min-height: 36px;
  padding: 6px var(--ac-pad); border: 0; background: transparent;
  color: var(--ac-fg); font: inherit; text-align: left; cursor: pointer;
}
.activity-line:focus-visible { outline: 2px solid var(--ac-primary); outline-offset: -2px; }
.activity-text { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.activity.open .activity-text { white-space: normal; overflow-wrap: anywhere; }
.activity-time, .activity-more { flex: none; color: var(--ac-muted); font-variant-numeric: tabular-nums; }
.activity-more { margin-left: auto; }
.activity-more[hidden] { display: none; }
.activity-dot { flex: none; width: 8px; height: 8px; border-radius: 50%; background: var(--ac-muted); }
.activity[data-state="working"] .activity-dot {
  background: #3fae7a; animation: ac-activity 1.8s ease-in-out infinite;
}
@keyframes ac-activity { 50% { opacity: 0.55; } }
.activity[data-state="offline"] .activity-dot { background: #d9534f; }
.activity[data-state="unknown"] .activity-dot { background: transparent; border: 1.5px solid var(--ac-muted); }
.activity:not([data-state="working"]) .activity-text { color: var(--ac-muted); }
.activity-jobs {
  list-style: none; margin: 0; padding: 0 var(--ac-pad) 8px calc(var(--ac-pad) + 16px);
  max-height: 30vh; overflow-y: auto;
}
.activity-jobs[hidden] { display: none; }
.activity-jobs li { display: flex; gap: 8px; justify-content: space-between; padding: 3px 0; }
.activity-jobs li > :first-child { min-width: 0; overflow-wrap: anywhere; }
@media (pointer: coarse) { .activity-line { min-height: 44px; } }
:host([keyboard-open]) .activity-line { min-height: 32px; padding-top: 2px; padding-bottom: 2px; }
@media (prefers-reduced-motion: reduce) { .activity .activity-dot { animation: none !important; } }
.btn-link {
  background: transparent;
  border: 0;
  color: var(--ac-muted);
  cursor: pointer;
  text-decoration: underline;
  padding: 4px 8px;
  font: inherit;
}
.btn-link:hover { color: var(--ac-fg); }
.btn-primary {
  background: var(--ac-primary);
  color: var(--ac-primary-fg);
  border: 0;
  border-radius: 6px;
  padding: 6px 14px;
  cursor: pointer;
  font: inherit;
}
.btn-primary:disabled { opacity: 0.5; cursor: wait; }
.log-wrap {
  position: relative;
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
}
.chat-log {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
  padding: var(--ac-pad);
  display: flex;
  flex-direction: column;
  gap: 8px;
  scrollbar-gutter: stable;
}
/* Floating "jump to latest" chip: bottom-centre of the thread, so it
   sits just above the working bar / composer (and therefore above the
   iOS keyboard, which pushes the composer up) and clear of the side
   safe areas in landscape. 44px tall = Apple's minimum touch target. */
.jump-latest {
  position: absolute;
  left: 50%;
  bottom: 12px;
  transform: translateX(-50%);
  z-index: 5;
  min-width: 44px;
  min-height: 44px;
  padding: 0 14px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  border-radius: 22px;
  border: 1px solid var(--ac-border);
  background: var(--ac-jump-bg, var(--ac-bubble-alice));
  color: var(--ac-fg);
  font: inherit;
  font-size: 0.85rem;
  cursor: pointer;
  box-shadow: 0 2px 10px rgba(0,0,0,0.28);
  -webkit-tap-highlight-color: transparent;
  touch-action: manipulation;
}
.jump-latest[hidden] { display: none; }
.jump-latest:hover { filter: brightness(1.12); }
.jump-latest:focus-visible { outline: 2px solid var(--ac-primary); outline-offset: 2px; }
.jump-latest .jump-arrow { font-size: 1.05rem; line-height: 1; }
.jump-latest .jump-label:empty { display: none; }
.jump-latest.has-new .jump-label {
  background: var(--ac-primary);
  color: var(--ac-primary-fg);
  border-radius: 999px;
  padding: 1px 8px;
  font-weight: 600;
}
.load-older {
  text-align: center;
  color: var(--ac-muted);
  font-size: 0.8rem;
  padding: 4px 0;
}
.chat-bubble {
  max-width: min(680px, 85%);
  padding: 8px 12px;
  border-radius: var(--ac-radius);
  background: var(--ac-bubble-alice);
  word-wrap: break-word;
  overflow-wrap: anywhere;
}
/* She heard it and chose to say nothing ("…"): there to see, but quiet, and never "new". */
.chat-bubble.silent { opacity: .55; }
.chat-bubble.jason {
  align-self: flex-end;
  background: var(--ac-bubble-jason);
}
.chat-bubble .ts {
  display: block;
  color: var(--ac-muted);
  font-size: 0.7rem;
  margin-top: 4px;
}
.chat-bubble .body { white-space: pre-wrap; }
.chat-bubble .body p { margin: 0 0 6px 0; }
.chat-bubble .body p:last-child { margin-bottom: 0; }
.chat-bubble .body pre {
  background: rgba(0,0,0,0.3);
  padding: 8px;
  border-radius: 6px;
  overflow-x: auto;
  font-family: var(--ac-mono);
  font-size: 0.85rem;
}
.chat-bubble .body code {
  font-family: var(--ac-mono);
  background: rgba(0,0,0,0.25);
  padding: 1px 4px;
  border-radius: 3px;
}
.chat-bubble .body pre code { background: transparent; padding: 0; }
.chat-bubble .body a { color: #7aa5d6; }
.chat-bubble img.attachment {
  max-width: 100%;
  border-radius: 6px;
  display: block;
  margin-top: 6px;
}
.chat-bubble .bubble-attachments {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 6px;
}
.chat-bubble .attachment-link {
  display: block;
  line-height: 0;
}
.chat-bubble .attachment-link img.attachment {
  max-width: min(280px, 100%);
  max-height: 220px;
  object-fit: cover;
  margin-top: 0;
}
.chat-bubble .attachment-video {
  display: flex;
  flex-direction: column;
  gap: 4px;
  max-width: min(320px, 100%);
}
.chat-bubble .attachment-video video {
  display: block;
  width: 100%;
  max-height: 260px;
  border-radius: 6px;
  background: #000;
}
.chat-bubble .attachment-video .video-caption {
  font-size: 0.72rem;
  color: var(--ac-muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.chat-bubble .attachment-audio {
  display: flex;
  flex-direction: column;
  gap: 4px;
  width: min(320px, 100%);
}
.chat-bubble .attachment-audio audio {
  display: block;
  width: 100%;
  min-height: 40px;
}
.chat-bubble .attachment-audio .audio-caption {
  font-size: 0.72rem;
  color: var(--ac-muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.chat-bubble .attachment-audio .audio-unplayable {
  font-size: 0.72rem;
  color: #e0a060;
}
.chat-bubble .att-item.att-audio { flex-direction: column; width: min(320px, 100%); }
.chat-bubble .att-item.att-audio .att-row {
  display: flex; align-items: center; gap: 6px; min-width: 0;
}
.chat-bubble .att-item.att-audio .audio-caption { flex: 1 1 auto; min-width: 0; }
.chat-bubble .upload-progress {
  display: flex;
  flex-direction: column;
  gap: 3px;
  margin-top: 6px;
  font-size: 0.72rem;
  color: var(--ac-muted);
}
.chat-bubble .upload-progress .bar {
  height: 4px;
  border-radius: 2px;
  background: rgba(127,127,127,0.3);
  overflow: hidden;
}
.chat-bubble .upload-progress .bar > span {
  display: block;
  height: 100%;
  width: 0;
  background: currentColor;
  opacity: 0.7;
  transition: width 0.2s linear;
}
.chat-bubble .upload-progress.processing .bar > span {
  width: 100%;
  animation: ac-pulse 1.2s ease-in-out infinite;
}
.composer-error {
  margin: 0;
  font-size: 0.8rem;
  color: #e06060;
}
.composer-error[hidden] { display: none; }
/* Signed out (Cloudflare Access / console session lapsed): sends can't reach
   the server, so say so instead of failing quietly. */
.signin-banner, .conn-banner {
  margin: 0;
  min-height: 44px;
  padding: 10px 12px;
  border: 1px solid #e0a040;
  border-radius: 10px;
  background: rgba(224,160,64,0.14);
  color: inherit;
  font: inherit;
  font-weight: 600;
  text-align: left;
  cursor: pointer;
}
.signin-banner[hidden], .conn-banner[hidden] { display: none; }
.unsent-clip {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 0.85rem;
}
.unsent-clip[hidden] { display: none; }
.unsent-clip-label { flex: 1; color: var(--ac-muted); }
.unsent-clip button {
  font: inherit;
  padding: 4px 10px;
  border-radius: 999px;
  border: 1px solid var(--ac-border);
  background: transparent;
  color: inherit;
  cursor: pointer;
}
.chat-bubble .bubble-attachment-chip {
  background: rgba(255,255,255,0.08);
  border: 1px solid var(--ac-border);
  border-radius: 999px;
  padding: 2px 10px;
  font-size: 0.75rem;
  color: var(--ac-fg);
  text-decoration: none;
  display: inline-flex;
  align-items: center;
  gap: 4px;
}
.chat-bubble a.bubble-attachment-chip:hover {
  background: rgba(255,255,255,0.14);
}
/* Every attachment carries an explicit, always-visible download button
   (≥44px touch target — never hover-only). */
.chat-bubble .att-item { position: relative; display: flex; max-width: 100%; }
/* Block (not flex) + its own cap: a flex item would size to the photo's
   natural width and push the corner button off the thumbnail. */
.chat-bubble .att-item.att-image {
  display: block;
  align-self: flex-start;  /* never stretch to a taller neighbour (video) */
  line-height: 0;
  max-width: min(280px, 100%);
}
.chat-bubble .att-item.att-image .attachment-link img.attachment { max-width: 100%; }
.chat-bubble .att-item.att-file { align-items: center; gap: 6px; }
.chat-bubble .att-item.att-video { flex-direction: column; }
.chat-bubble .att-item.att-video .att-row {
  display: flex; align-items: center; gap: 6px; min-width: 0;
}
.chat-bubble .att-item.att-video .video-caption { flex: 1 1 auto; min-width: 0; }
.chat-bubble .att-item.att-video .video-caption { cursor: zoom-in; }
.chat-bubble .att-full {
  box-sizing: border-box;
  flex: 0 0 auto;
  min-width: 44px; min-height: 44px;
  border-radius: 22px;
  border: 1px solid var(--ac-border);
  background: rgba(127,127,127,0.18);
  color: var(--ac-fg);
  font: inherit; font-size: 1.1rem; line-height: 1;
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
}
.chat-bubble .att-full:focus-visible { outline: 2px solid #7aa5d6; outline-offset: 2px; }
.att-dl {
  box-sizing: border-box;
  min-width: 44px;
  min-height: 44px;
  padding: 0 12px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  flex: 0 0 auto;
  border-radius: 22px;
  border: 1px solid var(--ac-border);
  background: rgba(127,127,127,0.18);
  color: var(--ac-fg);
  font: inherit;
  font-size: 0.8rem;
  line-height: 1;
  text-decoration: none;
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
}
.att-dl:hover { background: rgba(127,127,127,0.3); }
.att-dl:focus-visible { outline: 2px solid #7aa5d6; outline-offset: 2px; }
.att-dl .dl-icon {
  width: 18px; height: 18px; flex: 0 0 18px;
  background: currentColor;
  -webkit-mask: var(--ac-dl-icon) center / contain no-repeat;
  mask: var(--ac-dl-icon) center / contain no-repeat;
}
:host {
  --ac-dl-icon: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2.4' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M12 3v12M6.5 10.5 12 16l5.5-5.5M4 20h16'/%3E%3C/svg%3E");
}
.chat-bubble .attachment-link { cursor: zoom-in; }
/* Long-press an inline image → iOS Save to Photos (the bubble sets none). */
.chat-bubble .att-image img.attachment { -webkit-touch-callout: default; -webkit-user-select: auto; user-select: auto; }
.working-group {
  align-self: center;
  color: var(--ac-muted);
  font-size: 0.85rem;
  border: 1px solid var(--ac-border);
  border-radius: 6px;
  padding: 4px 10px;
  background: rgba(255,255,255,0.03);
}
/* Voice modes (conversation / table / fireside): no thinking or tool-step
   blocks in the thread; the bar says "Thinking…". Back when the mode ends. */
.voice-quiet .trace, .voice-quiet .working-group { display: none; }
.working-group .steps { display: flex; flex-direction: column; gap: 2px; padding: 6px 0 0 8px; }
.working-group .step { font-family: var(--ac-mono); font-size: 0.75rem; }
.trace {
  align-self: flex-start;
  box-sizing: border-box;
  max-width: min(92%, 760px);
  min-width: 0;
  font-family: var(--ac-mono);
  font-size: 0.78rem;
  line-height: 1.4;
  color: var(--ac-muted);
  border: 1px dashed var(--ac-border);
  border-left: 3px solid color-mix(in srgb, var(--ac-muted) 55%, transparent);
  border-radius: 8px;
  background: color-mix(in srgb, var(--ac-fg) 4%, transparent);
}
.trace details { min-width: 0; }
.trace summary {
  list-style: none;
  cursor: pointer;
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: 32px;
  padding: 4px 10px;
  user-select: none;
  -webkit-user-select: none;
  -webkit-tap-highlight-color: transparent;
}
.trace summary::-webkit-details-marker { display: none; }
.trace summary:focus-visible { outline: 2px solid var(--ac-primary); outline-offset: 1px; border-radius: 6px; }
.trace-icon { flex: none; display: inline-flex; align-items: center; justify-content: center; width: 13px; height: 13px; }
.trace-icon svg { width: 13px; height: 13px; display: block; opacity: 0.85; }
.trace.live .trace-icon svg { display: none; }
.trace.live .trace-icon {
  width: 9px; height: 9px; margin: 0 2px;
  border: 2px solid currentColor; border-right-color: transparent; border-radius: 50%;
  animation: ac-trace-spin 0.9s linear infinite;
}
@keyframes ac-trace-spin { to { transform: rotate(360deg); } }
@media (prefers-reduced-motion: reduce) { .trace.live .trace-icon { animation: none; } }
.trace-chev { margin-left: auto; padding-left: 6px; transition: transform 0.15s; }
.trace details[open] .trace-chev { transform: rotate(90deg); }
.trace-steps {
  border-top: 1px dashed var(--ac-border);
  padding: 6px 10px 8px;
  display: flex;
  flex-direction: column;
  gap: 8px;
  max-height: 60vh;
  overflow: auto;
  overscroll-behavior: contain;
}
.trace-step-head { display: flex; flex-wrap: wrap; gap: 6px; align-items: baseline; }
.trace-step-name { color: var(--ac-fg); opacity: 0.85; font-weight: 600; overflow-wrap: anywhere; }
.trace-step-meta { color: var(--ac-muted); }
.trace-step.st-error .trace-step-meta { color: #e5737c; }
.trace-k { font-size: 0.66rem; text-transform: uppercase; letter-spacing: 0.05em; margin-top: 4px; }
.trace pre {
  margin: 3px 0 0;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  max-height: 240px;
  overflow: auto;
  padding: 6px 8px;
  border-radius: 6px;
  font: inherit;
  color: var(--ac-fg);
  opacity: 0.8;
  background: color-mix(in srgb, var(--ac-fg) 6%, transparent);
}
.trace-empty { font-style: italic; }
.chat-working {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px var(--ac-pad);
  color: var(--ac-muted);
  font-size: 0.85rem;
  border-top: 1px solid var(--ac-border);
}
.chat-working[hidden] { display: none; }
.working-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--ac-primary);
  animation: ac-pulse 1.2s ease-in-out infinite;
}
@keyframes ac-pulse {
  0%, 100% { opacity: 0.3; transform: scale(0.85); }
  50% { opacity: 1; transform: scale(1.1); }
}
.chat-composer {
  border-top: 1px solid var(--ac-border);
  padding: var(--ac-pad);
  display: flex;
  flex-direction: column;
  gap: 6px;
  background: var(--ac-bg);
}
.chat-composer textarea {
  width: 100%;
  resize: vertical;
  min-height: 60px;
  padding: 8px 10px;
  border-radius: 6px;
  border: 1px solid var(--ac-border);
  background: rgba(255,255,255,0.03);
  color: var(--ac-fg);
  font: inherit;
  font-family: var(--ac-sans);
}
/* A plain ring of our own. The browser's default ("auto") is drawn by the
   system, and was seen blinking on an iPhone while a swipe keyboard typed. */
.chat-composer textarea:focus {
  outline: 2px solid color-mix(in srgb, var(--ac-primary) 75%, var(--ac-fg));
}
.chat-composer .composer-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;          /* never overlap: wrap at 320 px instead */
  gap: 8px;
  min-width: 0;
}
.btn-attach { display: inline-flex; align-items: center; justify-content: center; min-width: 44px; min-height: 44px; text-decoration: none; padding: 0 4px; }
.btn-attach .attach-text { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; }
.chat-composer.empty.voice-on .send-wrap { display: none; }
/* Typing on a phone (.typing, set in _paintComposerTools): only the text
   box and an inline Send — attach, the voice toolbar and "Alice is
   speaking…" hide until the box is blurred empty (state is kept). */
.chat-composer.typing {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  column-gap: 8px;
  row-gap: 6px;
  align-items: end;
}
.chat-composer.typing > * { grid-column: 1 / -1; }
.chat-composer.typing > textarea { grid-column: 1; min-height: 44px; }
.chat-composer.typing > .composer-row { grid-column: 2; flex-wrap: nowrap; }
.chat-composer.typing .btn-attach,
.chat-composer.typing .voice-ctl { display: none; }
.chat-composer.typing .send-wrap { margin-left: 0; }
.chat-composer.typing .send-wrap .btn-primary { min-height: 44px; }
.chat-composer.conv-on .voice-btn.stop { display: none; }
@media (max-width: 360px) { .conv-end span, .conv-mute span { display: none; } .conv-end, .conv-mute { padding: 0 9px; } }
/* Voice mode: mic (push-to-talk), speaker toggle, stop. ≥44px targets. */
.voice-ctl { display: inline-flex; align-items: center; flex-wrap: wrap; gap: 6px; min-width: 0; flex: 0 1 auto; }
.voice-ctl[hidden] { display: none; }
.voice-btn {
  display: inline-flex; align-items: center; justify-content: center;
  min-width: 44px; min-height: 44px; padding: 0;
  border-radius: 999px; border: 1px solid var(--ac-border, rgba(127,127,127,0.35));
  background: transparent; color: var(--ac-muted); cursor: pointer;
  touch-action: none; user-select: none; -webkit-user-select: none;
  -webkit-touch-callout: none; -webkit-tap-highlight-color: transparent;
}
.voice-btn:hover { color: var(--ac-fg); }
.voice-btn[hidden] { display: none; }
.voice-btn.mic.recording {
  background: #d93a3a; border-color: #d93a3a; color: #fff;
  animation: ac-rec-pulse 1.2s ease-in-out infinite;
}
.voice-btn.mic.busy { opacity: 0.6; cursor: progress; }
.voice-btn.speaker .mute { display: none; }
.voice-btn.speaker[aria-pressed="false"] .wave { display: none; }
.voice-btn.speaker[aria-pressed="false"] .mute { display: inline; }
.voice-btn.speaker[aria-pressed="true"] { color: var(--ac-primary); border-color: var(--ac-primary); }
.voice-btn.stop { color: #d93a3a; border-color: #d93a3a; }
.voice-status { color: var(--ac-muted); font-size: 0.8rem; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
@keyframes ac-rec-pulse { 0%,100% { box-shadow: 0 0 0 0 rgba(217,58,58,0.55); } 50% { box-shadow: 0 0 0 8px rgba(217,58,58,0); } }
@media (prefers-reduced-motion: reduce) { .voice-btn.mic.recording { animation: none; } }
/* Conversation mode: toggle + a state bar above the textarea. */
.voice-btn.conv[aria-pressed="true"] { background: var(--ac-primary); border-color: var(--ac-primary); color: #fff; }
.conv-bar, .table-bar {
  display: flex; align-items: center; gap: 8px; margin-bottom: 6px;
  padding: 6px 10px; border-radius: 10px; font-size: 0.85rem;
  border: 1px solid var(--ac-border, rgba(127,127,127,0.35));
}
.conv-bar[hidden], .table-bar[hidden] { display: none; }
.conv-label, .table-label { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
/* The label area is the stop target while Alice speaks (big, on the left);
   End is small, far right, ≥16px away, its own icon and colour. */
.conv-bar { gap: 16px; }
.conv-main {
  flex: 1 1 auto; min-width: 0; min-height: 44px; display: flex; align-items: center; gap: 8px;
  padding: 0 6px; margin: -4px 0 -4px -6px; border: 0; border-radius: 8px;
  background: transparent; color: inherit; font: inherit; text-align: left; cursor: default;
}
.conv-main:disabled { opacity: 1; }
.conv-bar[data-state="speaking"] .conv-main {
  cursor: pointer; background: rgba(217,58,58,0.12); color: #d93a3a; font-weight: 600;
}
.conv-bar[data-state="speaking"] .conv-main::before {
  content: ""; width: 12px; height: 12px; border-radius: 2px; background: #d93a3a; flex: none;
}
.conv-bar[data-state="speaking"] .conv-dot { display: none; }
.conv-bar[data-state="paused"] .conv-main { cursor: pointer; }
.conv-end {
  flex: none; display: inline-flex; align-items: center; gap: 4px; min-height: 36px; padding: 0 10px;
  border-radius: 8px; border: 1px solid var(--ac-border, rgba(127,127,127,0.35)); background: transparent;
  color: var(--ac-muted); font: inherit; font-size: 0.8rem; cursor: pointer;
}
.conv-bar[data-state="pausing"] .conv-dot { background: #2e9d57; }
/* Mute: no audio reaches VAD / STT. Off = outlined, slash hidden; on = solid red. */
.conv-mute {
  flex: none; display: inline-flex; align-items: center; gap: 4px; min-height: 36px; padding: 0 10px;
  border-radius: 8px; border: 1px solid var(--ac-border, rgba(127,127,127,0.35)); background: transparent;
  color: inherit; font: inherit; font-size: 0.8rem; cursor: pointer;
}
.conv-mute .slash { display: none; }
.conv-mute[aria-pressed="true"] { background: #d93a3a; border-color: #d93a3a; color: #fff; font-weight: 600; }
.conv-mute[aria-pressed="true"] .slash { display: inline; }
.conv-bar[data-state="muted"] { border-color: #d93a3a; }
.conv-bar[data-state="muted"] .conv-dot { background: #d93a3a; }
.turn-debug { font: 0.72rem/1.3 ui-monospace, Menlo, monospace; color: var(--ac-muted); margin: -2px 0 4px; overflow-wrap: anywhere; }
.turn-debug[hidden], .conv-toast[hidden] { display: none; }
.conv-toast {
  display: flex; align-items: center; gap: 12px; margin-bottom: 6px; padding: 6px 10px;
  border-radius: 10px; background: var(--ac-fg); color: var(--ac-bg); font-size: 0.85rem;
}
.conv-toast-text { flex: 1; }
.conv-undo { min-height: 36px; padding: 0 12px; border: 0; border-radius: 8px; background: transparent;
  color: inherit; font: inherit; font-weight: 700; text-decoration: underline; cursor: pointer; }
.chat-bubble.voice-live[data-state="listening"] { opacity: 0.85; }
.chat-bubble.jason.superseded { display: none; }
/* The answer to a turn he carried on from (it arrived after his continuation
   went out): shown in full, never hidden, just not read aloud. */
.chat-bubble.as-said.nothing-yet,
.chat-bubble.as-said .ts, .chat-bubble.as-said .bubble-attachments, .chat-bubble.as-said .msg-actions-btn { display: none; }
.chat-bubble.alice.reply-superseded { border-left: 3px solid var(--ac-muted); }
.chat-bubble.alice.reply-superseded::before {
  content: "Not read aloud · you kept talking"; display: block; font-size: 0.72rem; color: var(--ac-muted);
  font-style: italic; margin-bottom: 2px;
}
.tb-btn { min-height: 36px; padding: 0 12px; border-radius: 999px; border: 1px solid currentColor; background: transparent; color: inherit; cursor: pointer; }
.conv-dot, .tb-dot { width: 12px; height: 12px; border-radius: 50%; background: var(--ac-muted); flex: none; }
.conv-bar[data-state="listening"] .conv-dot { background: #2e9d57; animation: ac-conv-breathe 2.4s ease-in-out infinite; }
.conv-bar[data-state="hearing"] { border-color: #d93a3a; }
.conv-bar[data-state="hearing"] .conv-dot { background: #d93a3a; animation: ac-rec-pulse 0.9s ease-in-out infinite; }
.conv-bar[data-state="thinking"] .conv-dot { background: #d9a03a; animation: ac-conv-breathe 1s ease-in-out infinite; }
.conv-bar[data-state="speaking"] { border-color: var(--ac-primary); }
.conv-bar[data-state="speaking"] .conv-dot { background: var(--ac-primary); animation: ac-conv-breathe 0.7s ease-in-out infinite; }
@keyframes ac-conv-breathe { 0%,100% { opacity: 1; transform: scale(1); } 50% { opacity: 0.45; transform: scale(0.8); } }
@media (prefers-reduced-motion: reduce) { .conv-dot, .tb-dot { animation: none !important; } }
/* Table mode: a bar like conversation mode's + one live block of table talk. */
.table-bar .tb-btn { padding: 0 10px; }
.table-bar .table-label { white-space: normal; line-height: 1.25; }
.table-bar .tb-btn:disabled { opacity: 0.45; cursor: default; }
.table-bar .table-tts { display: inline-flex; align-items: center; }
.table-bar .table-tts svg { width: 18px; height: 18px; }
.table-bar .table-tts .mute { display: none; }
.table-bar .table-tts[aria-pressed="false"] .wave { display: none; }
.table-bar .table-tts[aria-pressed="false"] .mute { display: inline; }
.table-bar .table-tts[aria-pressed="true"] { background: var(--ac-primary); border-color: var(--ac-primary); color: #fff; }
.table-bar[data-state="listening"] .tb-dot { background: #2e9d57; animation: ac-conv-breathe 2.4s ease-in-out infinite; }
.table-bar[data-state="hearing"] .tb-dot { background: #d9a03a; }
.table-bar[data-state="thinking"] .tb-dot { background: #d9a03a; animation: ac-conv-breathe 1s ease-in-out infinite; }
.table-bar[data-state="speaking"] .tb-dot { background: var(--ac-primary); }
.table-bar[data-state="hearing"] { border-color: var(--ac-border, rgba(127,127,127,0.35)); }
.chat-bubble.jason.table { background: rgba(127,127,127,0.08); border: 1px dashed var(--ac-border, rgba(127,127,127,0.35)); }
.table-live, .chat-bubble .table-msg {
  font-size: 0.85rem; color: var(--ac-muted);
}
.table-live {
  margin: 6px var(--ac-pad); padding: 6px 10px; border: 1px dashed var(--ac-border, rgba(127,127,127,0.35));
  border-radius: 8px; max-width: 85%;
}
.table-live[hidden] { display: none; }
.table-live.ended { opacity: 0.6; }
.table-live summary, .table-msg summary { cursor: pointer; min-height: 32px; display: flex; align-items: center; gap: 6px; }
.table-live summary::-webkit-details-marker, .table-msg summary::-webkit-details-marker { display: none; }
.table-live summary::before, .table-msg summary::before { content: "▸"; font-size: 0.75rem; }
.table-live details[open] summary::before, .table-msg details[open] summary::before { content: "▾"; }
.tl-line { margin: 2px 0; line-height: 1.35; overflow-wrap: anywhere; }
.tl-line b { color: var(--ac-fg); font-weight: 600; }
.tl-last[hidden] { display: none; }
.chat-bubble .table-msg .tl-lines { max-height: 40vh; overflow-y: auto; }
/* Fireside mode: the table bar + an always-visible "mic on" pill. */
.tb-pill[hidden] { display: none; }
.tb-pill {
  flex: none; padding: 2px 8px; border-radius: 999px; font-size: 0.75rem; font-weight: 600;
  background: rgba(46,157,87,0.15); color: #2e9d57; border: 1px solid rgba(46,157,87,0.45);
}
.table-bar[data-state="paused"] .tb-pill { background: rgba(127,127,127,0.12); color: var(--ac-muted); border-color: var(--ac-border); }
/* On a phone the label takes its own line: who is here and that she is listening
   must stay readable next to the pill and three buttons. */
.table-bar[data-kind="fireside"] { border-color: rgba(46,157,87,0.45); flex-wrap: wrap; justify-content: flex-end; }
.table-bar[data-kind="fireside"] .table-label { flex-basis: 12rem; }
.chat-bubble.jason.fireside { background: rgba(46,157,87,0.06); border: 1px dashed rgba(46,157,87,0.4); }
.voice-btn.modes[aria-expanded="true"] { color: var(--ac-primary); border-color: var(--ac-primary); }
.sheet-btn.mode-item { display: flex; flex-direction: column; gap: 2px; }
.sheet-btn.mode-item b { font-weight: 600; }
.sheet-btn.mode-item span { color: var(--ac-muted); font-size: 0.85rem; }
/* Transcript mode: a separate view (a running document), not the chat. */
.chat-shell.tx-mode .log-wrap, .chat-shell.tx-mode .chat-working,
.chat-shell.tx-mode .chat-composer { display: none !important; }
.tx-view { flex: 1; min-height: 0; display: flex; flex-direction: column; }
.tx-view[hidden] { display: none; }
.tx-bar {
  display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
  padding: 8px var(--ac-pad); border-bottom: 1px solid var(--ac-border); font-size: 0.85rem;
}
.tx-bar[data-state="listening"] .tb-dot, .tx-bar[data-state="speaking"] .tb-dot { background: #d93a3a; animation: ac-conv-breathe 2.4s ease-in-out infinite; }
.tx-bar[data-state="hearing"] .tb-dot { background: #d93a3a; animation: ac-rec-pulse 0.9s ease-in-out infinite; }
.tx-bar[data-state="finishing"] .tb-dot { background: #d9a03a; animation: ac-conv-breathe 1s ease-in-out infinite; }
.tx-state { flex: 1 1 180px; min-width: 0; color: var(--ac-muted); }
.tx-acts { display: flex; gap: 6px; flex-wrap: wrap; }
.tx-btn {
  min-height: 36px; padding: 0 12px; border-radius: 999px; border: 1px solid var(--ac-border, rgba(127,127,127,0.35));
  background: transparent; color: var(--ac-fg); cursor: pointer; font: inherit; font-size: 0.85rem;
  display: inline-flex; align-items: center; text-decoration: none;
}
.tx-btn[hidden] { display: none; }
.tx-btn:disabled { opacity: 0.45; cursor: default; }
.tx-btn.tx-stop { border-color: #d93a3a; color: #ff8a8a; }
.tx-scroll { flex: 1; min-height: 0; overflow-y: auto; padding: 12px var(--ac-pad) 24px; }
.tx-doc[hidden], .tx-sessions[hidden] { display: none; }
.tx-title { margin: 0 0 10px; font-size: 1.05rem; }
.tx-summary {
  border: 1px solid var(--ac-border); border-radius: 8px; padding: 8px 12px; margin-bottom: 12px;
  background: rgba(255,255,255,0.03);
}
.tx-summary h4 { margin: 0 0 4px; font-size: 0.75rem; text-transform: uppercase; letter-spacing: 0.05em; color: var(--ac-muted); }
.tx-summary-body { font-size: 0.92rem; line-height: 1.45; }
.tx-summary-body p { margin: 0.3em 0; }
.tx-seg { display: flex; gap: 6px; align-items: center; margin-bottom: 10px; }
.tx-seg button {
  min-height: 36px; padding: 0 14px; border-radius: 999px; border: 1px solid var(--ac-border, rgba(127,127,127,0.35));
  background: transparent; color: var(--ac-muted); cursor: pointer; font: inherit; font-size: 0.85rem;
}
.tx-seg button[aria-pressed="true"] { background: var(--ac-primary); border-color: var(--ac-primary); color: #fff; }
.tx-seg .tx-dl { margin-left: auto; }
.tx-chunk {
  display: grid; grid-template-columns: minmax(0, 1fr) minmax(160px, 30%); gap: 16px;
  padding: 8px 0; border-bottom: 1px solid var(--ac-border);
}
.tx-text { line-height: 1.5; overflow-wrap: anywhere; }
.tx-text p { margin: 0.35em 0; }
.tx-chunk.fallback .tx-text { color: var(--ac-muted); }
.tx-fallback-tag { font-size: 0.72rem; color: #d9a03a; text-transform: uppercase; letter-spacing: 0.04em; }
.tx-margin { display: flex; flex-direction: column; gap: 6px; font-size: 0.8rem; border-left: 2px solid var(--ac-border); padding-left: 10px; }
.tx-margin:empty { border-left-color: transparent; }
.tx-note b { font-weight: 600; }
.tx-note[data-kind="action"] b { color: #6ccf8e; }
.tx-note[data-kind="decision"] b { color: #9ec7e8; }
.tx-note[data-kind="question"] b { color: #e0a060; }
.tx-note[data-kind="term"] b { color: #c9a0e0; }
.tx-tail { margin-top: 10px; }
.tx-tail-head { font-size: 0.72rem; text-transform: uppercase; letter-spacing: 0.05em; color: var(--ac-muted); margin-bottom: 4px; }
.tx-line { font-size: 0.88rem; line-height: 1.4; margin: 3px 0; color: var(--ac-fg); overflow-wrap: anywhere; }
.tx-line time { color: var(--ac-muted); font-size: 0.75rem; margin-right: 8px; font-variant-numeric: tabular-nums; }
.tx-line.unsaved { opacity: 0.7; }
.tx-line.tx-hearing { color: var(--ac-muted); font-style: italic; }
.tx-sessions-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.tx-sessions-head h3 { margin: 0; font-size: 1.05rem; }
.tx-list { list-style: none; margin: 10px 0 0; padding: 0; display: flex; flex-direction: column; gap: 8px; }
.tx-item { border: 1px solid var(--ac-border); border-radius: 8px; padding: 8px 12px; }
.tx-item-title { font-weight: 600; }
.tx-item-meta { color: var(--ac-muted); font-size: 0.8rem; }
.tx-item-summary { font-size: 0.85rem; margin: 4px 0; color: var(--ac-muted); }
.tx-item-summary:empty { display: none; }
.tx-item-acts { display: flex; gap: 6px; margin-top: 6px; }
@media (max-width: 640px) {
  .tx-chunk { grid-template-columns: minmax(0, 1fr); gap: 6px; }
  .tx-margin { border-left: 0; padding-left: 0; }
  .tx-margin:not(:empty) { border-top: 1px dashed var(--ac-border); padding-top: 6px; }
}
.chat-bubble .ts .voice-tag { margin-left: 6px; font-style: italic; }
.chat-bubble .ts .voice-tag[data-speaker="known"] { font-style: normal; font-weight: 600; }
.chat-bubble .ts .voice-tag[data-speaker="unknown"] { color: #e0a060; }
.chat-bubble .ts .voice-tag[data-speaker="unconfirmed"] { color: #c9a0e0; }
.chat-bubble .ts .voice-tag[data-speaker="multiple"] { color: #9ec7e8; }
.chat-bubble .ts .voice-tag[data-speaker="probable"] { color: #d8c46a; }
.chat-bubble .ts .voice-tag.who-btn {
  cursor: pointer; text-decoration: underline dotted; text-underline-offset: 3px;
  padding: 10px 4px; margin: -10px -4px -10px 2px;   /* ≥44px touch target */
}
.chat-bubble.voice-held { opacity: 0.55; border-style: dashed; }
.chat-bubble.voice-held .held-bar {
  display: flex; align-items: center; gap: 8px; margin-top: 6px; font-size: 0.78rem;
}
.chat-bubble.voice-held .held-why { flex: 1 1 auto; color: var(--ac-muted); }
.chat-bubble.voice-held button {
  min-height: 44px; min-width: 44px; border-radius: 999px; cursor: pointer;
  border: 1px solid var(--ac-border); background: rgba(255,255,255,0.08); color: var(--ac-fg);
  padding: 0 14px; font: inherit;
}
.chat-bubble.voice-held .held-send { font-weight: 600; }
.chat-bubble.voice-live { opacity: 0.75; font-style: italic; }
/* Attach left, Send right. The keyboard hint is a tooltip on the Send
   button — desktop only (fine pointer + hover). Touch devices never see
   it: no hover there, and Enter's meaning is moot on a soft keyboard. */
.chat-composer .send-wrap {
  position: relative;
  margin-left: auto;
  display: inline-flex;
}
.send-hint { display: none; }
@media (hover: hover) and (pointer: fine) {
  .send-hint {
    display: block;
    position: absolute;
    right: 0;
    bottom: calc(100% + 8px);
    z-index: 5;
    white-space: nowrap;
    pointer-events: none;
    padding: 5px 9px;
    border-radius: 6px;
    background: var(--ac-fg);
    color: var(--ac-bg);
    font-size: 0.75rem;
    line-height: 1.3;
    box-shadow: 0 4px 14px rgba(0,0,0,0.28);
    opacity: 0;
    visibility: hidden;
    transform: translateY(3px);
    transition: opacity 0.12s, transform 0.12s, visibility 0s linear 0.12s;
  }
  .send-hint::after {
    content: "";
    position: absolute;
    top: 100%;
    right: 28px;
    border: 5px solid transparent;
    border-top-color: var(--ac-fg);
  }
  .btn-primary:hover + .send-hint,
  .btn-primary:focus-visible + .send-hint {
    opacity: 1;
    visibility: visible;
    transform: none;
    transition-delay: 0.25s, 0.25s, 0s;
  }
  .btn-primary:focus-visible + .send-hint { transition-delay: 0s; }
  .send-wrap.hint-dismissed .send-hint { opacity: 0; visibility: hidden; }
}
@media (prefers-reduced-motion: reduce) {
  .send-hint { transition: none !important; transform: none !important; }
}
.attachments {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.attachments[hidden] { display: none; }
.attachment-chip {
  background: rgba(255,255,255,0.05);
  border: 1px solid var(--ac-border);
  border-radius: 999px;
  padding: 2px 10px;
  font-size: 0.75rem;
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.attachment-chip button {
  background: transparent;
  border: 0;
  color: var(--ac-muted);
  cursor: pointer;
  font: inherit;
  padding: 0 2px;
}
.chat-bubble { position: relative; }
.chat-bubble .msg-actions-btn {
  position: absolute;
  top: 4px;
  right: -30px;
  background: rgba(0,0,0,0.35);
  color: var(--ac-fg);
  border: 0;
  border-radius: 4px;
  padding: 0 6px;
  line-height: 1.4;
  font: inherit;
  cursor: pointer;
  opacity: 0;
  transition: opacity 0.1s;
}
.chat-bubble.jason .msg-actions-btn { right: auto; left: -30px; }
.chat-bubble:hover .msg-actions-btn,
.chat-bubble .msg-actions-btn:focus-visible { opacity: 1; }
@media (hover: none) {
  .chat-bubble .msg-actions-btn { display: none; }
}
/* Long-press must open OUR menu, not iOS's selection loupe / callout. */
.chat-log.actions-on .chat-bubble {
  -webkit-touch-callout: none;
}
@media (hover: none), (pointer: coarse) {
  .chat-log.actions-on .chat-bubble {
    -webkit-user-select: none;
    user-select: none;
  }
}
/* Reactions: a small button on the time line, the chips under the message. */
.chat-bubble .react-add {
  display: none; align-items: center; justify-content: center; vertical-align: middle;
  min-width: 44px; height: 36px; margin: -10px 0 -10px 2px; padding: 0;
  border: 0; background: transparent; color: var(--ac-muted); cursor: pointer;
  -webkit-tap-highlight-color: transparent;
}
.chat-log.react-on .chat-bubble .react-add { display: inline-flex; }
.chat-bubble .react-add:hover { color: var(--ac-fg); }
.chat-bubble .reactions { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
.reaction {
  display: inline-flex; align-items: center; justify-content: center; gap: 4px;
  box-sizing: border-box; min-width: 40px; height: 32px; padding: 0 9px;
  border: 1px solid var(--ac-border); border-radius: 999px; background: rgba(127,127,127,0.14);
  color: var(--ac-fg); font: inherit; font-size: 1rem; line-height: 1;
}
button.reaction { cursor: pointer; -webkit-tap-highlight-color: transparent; }
button.reaction[aria-pressed="true"] { border-color: var(--ac-primary); }
.reaction-n { font-size: 0.75rem; }
.react-row { display: grid; grid-template-columns: repeat(5, 1fr); gap: 6px; }
.react-btn {
  min-height: 48px; padding: 0; border: 1px solid transparent; border-radius: 10px;
  background: rgba(127,127,127,0.12); color: var(--ac-fg); font: inherit; font-size: 1.5rem; line-height: 1; cursor: pointer;
}
.react-btn:hover { background: rgba(127,127,127,0.28); }
.react-btn[aria-pressed="true"] { border-color: var(--ac-primary); background: rgba(127,127,127,0.28); }
.chat-bubble.pressing { filter: brightness(1.25); transition: filter 0.2s; }
.chat-bubble.selected { outline: 2px solid var(--ac-primary); }
.chat-bubble.draft .ts::after {
  content: "typing…"; font-style: italic;
}
.chat-bubble.draft .body > :last-child::after,
.chat-bubble.draft .body:empty::after {
  content: "▍"; margin-left: 1px; opacity: 0.7;
  animation: ac-caret 1s steps(2, start) infinite;
}
@keyframes ac-caret { to { visibility: hidden; } }
@media (prefers-reduced-motion: reduce) {
  .chat-bubble.draft .body > :last-child::after { animation: none; }
  .chat-bubble .upload-progress .bar > span { transition: none; }
}
.chat-bubble.failed { opacity: 0.75; border-style: dashed; }
.chat-bubble.draft.interrupted .ts::after { content: "interrupted"; }
.chat-bubble.draft.interrupted .body > :last-child::after,
.chat-bubble.draft.interrupted .body:empty::after { content: none; }
.chat-bubble.partial .ts::after { content: "partial"; font-style: italic; margin-left: 6px; }
/* Sent while Alice's turn is running: waits until she reads it, then the
   same bubble turns normal in place (row.queued cleared by the backend). */
.chat-bubble.jason.queued {
  background: transparent;
  border: 1px dashed var(--ac-muted);
  opacity: 0.72;
}
.chat-bubble .private-tag { margin-left: 6px; white-space: nowrap; }
.chat-bubble .queued-tag {
  display: inline-flex; align-items: center; gap: 4px;
  margin-left: 6px; font-size: 0.7rem; color: var(--ac-muted); font-style: italic;
}
.chat-bubble .queued-tag .queued-icon { font-style: normal; }
@media (prefers-reduced-motion: no-preference) {
  .chat-bubble .queued-tag .queued-icon { animation: ac-queued-pulse 1.6s ease-in-out infinite; }
}
@keyframes ac-queued-pulse { 50% { opacity: 0.35; } }
/* Queued bubble actions: always visible (no hover on a phone), ≥40px. */
.chat-bubble .queued-actions {
  display: flex; flex-wrap: wrap; justify-content: flex-end; align-items: center;
  gap: 6px; margin-top: 6px;
}
.chat-bubble .queued-actions button {
  display: inline-flex; align-items: center; justify-content: center; gap: 4px;
  min-height: 40px; padding: 0 12px; border-radius: 999px;
  font: inherit; font-size: 0.8rem; font-weight: 600; font-style: normal;
  cursor: pointer; -webkit-tap-highlight-color: transparent;
  border: 1px solid var(--ac-border); background: var(--ac-bg); color: var(--ac-fg);
}
.chat-bubble .queued-actions .send-now-btn {
  background: var(--ac-primary); border-color: var(--ac-primary); color: var(--ac-primary-fg, #fff);
}
.chat-bubble .queued-actions button:disabled { opacity: 0.6; cursor: default; }
.chat-bubble .queued-actions .send-now-note { flex-basis: 100%; text-align: right; font-size: 0.75rem; color: #e57373; }
.chat-bubble.jason.queued.sending-now { border-style: solid; border-color: var(--ac-primary); opacity: 0.9; }
.chat-bubble.error { border-color: rgba(220, 80, 80, 0.6); }
.chat-working.lost .working-dot { background: #d9534f; animation: none; }
.chat-bubble .send-failed {
  display: flex; gap: 8px; align-items: center; justify-content: flex-end; flex-wrap: wrap;
  margin-top: 4px; font-size: 0.75rem; color: #e57373;
}
.chat-bubble .send-failed button {
  font: inherit; color: inherit; background: none; cursor: pointer;
  border: 1px solid currentColor; border-radius: 4px; padding: 1px 8px;
}
.chat-bubble .edited { color: var(--ac-muted); font-size: 0.7rem; margin-left: 6px; }
.msg-sheet-backdrop {
  position: fixed;
  inset: 0;
  background: rgba(0,0,0,0.5);
  display: flex;
  align-items: flex-end;
  justify-content: center;
  z-index: 1000;
}
.msg-sheet-backdrop[hidden] { display: none; }
.copy-toast {
  position: fixed; left: 50%; bottom: 35%;
  transform: translateX(-50%); z-index: 1001; pointer-events: none;
  padding: 8px 16px; border-radius: 999px; background: var(--ac-fg); color: var(--ac-bg);
  font-size: 0.9rem; font-weight: 600; box-shadow: 0 4px 16px rgba(0,0,0,0.3);
}
.copy-toast[hidden] { display: none; }
.msg-sheet {
  width: 100%;
  max-width: 480px;
  max-height: 85vh;
  overflow-y: auto;
  background: var(--ac-bubble-alice);
  color: var(--ac-fg);
  border: 1px solid var(--ac-border);
  border-radius: 14px 14px 0 0;
  padding: 14px 14px calc(14px + env(safe-area-inset-bottom, 0px));
  display: flex;
  flex-direction: column;
  gap: 10px;
  box-shadow: 0 -8px 30px rgba(0,0,0,0.4);
}
@media (min-width: 640px) {
  .msg-sheet-backdrop { align-items: center; }
  .msg-sheet { border-radius: 12px; }
}
.sheet-excerpt {
  font-size: 0.85rem;
  color: var(--ac-muted);
  border-left: 3px solid var(--ac-border);
  padding: 2px 8px;
  display: -webkit-box;
  -webkit-line-clamp: 3;
  -webkit-box-orient: vertical;
  overflow: hidden;
  white-space: pre-wrap;
}
.sheet-body { display: flex; flex-direction: column; gap: 8px; }
.sheet-body .sheet-note { font-size: 0.9rem; margin: 0; }
.sheet-body .sheet-err { color: #e06060; font-size: 0.85rem; margin: 0; }
.sheet-btn {
  width: 100%;
  min-height: 46px;          /* same height for every item, even if a label is late */
  line-height: 1.3;
  text-align: left;
  background: rgba(255,255,255,0.05);
  color: var(--ac-fg);
  border: 1px solid var(--ac-border);
  border-radius: 8px;
  padding: 12px 14px;
  font: inherit;
  cursor: pointer;
}
.sheet-btn:hover { background: rgba(255,255,255,0.1); }
.reply-strip {
  display: flex; align-items: center; gap: 8px; margin: 0 0 6px;
  padding: 6px 6px 6px 10px; border-left: 3px solid var(--ac-primary);
  background: rgba(255,255,255,0.05); border-radius: 6px; font-size: 0.82rem;
}
.reply-strip[hidden] { display: none; }
/* Editing one of the messages in the normal composer (Signal / iMessage
   style): who + snippet of the original, a status note, ✕ cancels. */
.edit-strip {
  display: flex; align-items: center; gap: 8px; margin: 0 0 6px;
  padding: 6px 6px 6px 10px; border-left: 3px solid #e0a040;
  background: rgba(224,160,64,0.10); border-radius: 6px; font-size: 0.82rem;
}
.edit-strip[hidden] { display: none; }
.edit-strip-body { flex: 1 1 auto; min-width: 0; display: flex; flex-direction: column; gap: 2px; }
.edit-strip-head { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--ac-muted); }
.edit-strip-head b { color: var(--ac-fg); font-weight: 600; }
.edit-strip-note { color: var(--ac-muted); font-size: 0.78rem; line-height: 1.3; }
.edit-strip-note:empty { display: none; }
.edit-strip-note.err { color: #e06060; }
.edit-strip-x { min-width: 44px; min-height: 44px; border: 0; background: transparent;
  color: var(--ac-fg); font-size: 1rem; cursor: pointer; border-radius: 6px; flex: 0 0 auto; }
.chat-bubble.editing { opacity: 0.55; outline: 2px dashed #e0a040; outline-offset: 2px; }
.reply-strip-body { flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis;
  white-space: nowrap; color: var(--ac-muted); }
.reply-strip-body b { color: var(--ac-fg); font-weight: 600; }
.reply-strip-x { min-width: 44px; min-height: 44px; border: 0; background: transparent;
  color: var(--ac-fg); font-size: 1rem; cursor: pointer; border-radius: 6px; }
/* "Ask Alice about this todo": a compact chip above the input; ✕ removes it. */
.about-strip { display: flex; align-items: center; gap: 4px; margin: 0 0 6px; min-width: 0; }
.about-strip[hidden] { display: none; }
.about-chip, .chat-bubble .about-ref {
  display: inline-flex; align-items: center; gap: 4px; min-width: 0; max-width: 100%;
  padding: 3px 10px; border-radius: 999px; font-size: 0.8rem; line-height: 1.3;
  border: 1px solid var(--ac-primary); background: rgba(255,255,255,0.06); color: var(--ac-fg);
}
.about-chip { flex: 0 1 auto; }
.about-chip-label { color: var(--ac-muted); flex: none; }
.about-chip-title, .about-ref-title { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; min-width: 0; }
.about-chip-icon, .about-ref-icon { flex: none; display: inline-flex; color: var(--ac-primary); }
.about-strip-x { min-width: 44px; min-height: 44px; border: 0; background: transparent;
  color: var(--ac-fg); font-size: 1rem; cursor: pointer; border-radius: 6px; flex: none; }
.chat-bubble .about-ref { margin: 0 0 6px; cursor: pointer; font: inherit; font-size: 0.78rem; text-align: left; }
.chat-bubble .about-ref:hover { background: rgba(255,255,255,0.12); }
.chat-bubble .reply-quote {
  display: block; margin: 0 0 6px; padding: 4px 8px; border-left: 3px solid var(--ac-primary);
  background: rgba(255,255,255,0.06); border-radius: 4px; font-size: 0.8rem; color: var(--ac-muted);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap; cursor: pointer; max-width: 100%;
}
.chat-bubble .reply-quote b { color: var(--ac-fg); font-weight: 600; }
.chat-bubble.swiping { transition: none; }
.chat-bubble.flash { outline: 2px solid var(--ac-primary); outline-offset: 2px; }
.chat-bubble.swipe-snap { transition: transform 0.15s ease-out; }
.sheet-input {
  width: 100%; box-sizing: border-box; min-height: 46px; padding: 10px 12px; font: inherit;
  color: var(--ac-fg); background: rgba(255,255,255,0.06); border: 1px solid var(--ac-border); border-radius: 8px;
}
.sheet-btn:disabled { opacity: 0.5; cursor: not-allowed; }
.sheet-btn.danger { color: #ff8a8a; }
.sheet-btn.primary { background: var(--ac-primary); color: var(--ac-primary-fg); text-align: center; }
.sheet-btn.primary.danger { background: #a33a3a; color: #fff; }
.sheet-head { margin: 0 0 4px; font-weight: 600; font-size: 1.05rem; color: var(--ac-fg, inherit); }
.sheet-warn { margin: 0; padding: 8px 10px; border-radius: 8px; border: 1px solid rgba(255,138,138,0.45);
  background: rgba(163,58,58,0.14); line-height: 1.4; }
.sheet-row { display: flex; gap: 8px; }
.sheet-row .sheet-btn { text-align: center; }
.sheet-body textarea {
  width: 100%;
  min-height: 120px;
  padding: 8px 10px;
  border-radius: 6px;
  border: 1px solid var(--ac-border);
  background: rgba(0,0,0,0.25);
  color: var(--ac-fg);
  font: inherit;
  resize: vertical;
}
/* iOS Safari zooms the page when a focused field's font-size is < 16px.
   Touch devices only, so the desktop look is unchanged. Pinch zoom stays on. */
@media (pointer: coarse) {
  textarea, input:not([type=checkbox]):not([type=radio]):not([type=range]):not([type=file]), select {
    font-size: max(16px, 1em) !important;
  }
}
.offscreen {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip: rect(0 0 0 0);
}
`;

const CSS_SHEET = (() => {
  try {
    const s = new CSSStyleSheet();
    s.replaceSync(STYLE);
    return s;
  } catch {
    return null;
  }
})();

// ``marked`` is bundled next to this file and loaded on first paint; keep
// the shared chat zero-deps at the ESM level and let the component pull
// marked in lazily (so hosts that don't need markdown pay nothing).
let markedPromise = null;
async function _loadMarked(baseUrl) {
  if (markedPromise) return markedPromise;
  markedPromise = (async () => {
    try {
      const src = new URL("./marked.min.js", baseUrl).href;
      await import(/* @vite-ignore */ src);
      // marked exposes a global; tolerate either shape.
      const m = globalThis.marked || null;
      // Raw HTML in a message renders as text, never as markup: Alice's
      // replies can carry prompt-injected HTML, and a console that drives
      // Alice must not run it. (The host CSP is the second layer.)
      if (m && typeof m.use === "function") {
        const esc = (s) => String(s).replace(/[&<>"']/g, (c) => (
          {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
        m.use({renderer: {html: (html) => esc(typeof html === "string" ? html : (html && html.text) || "")}});
      }
      return m;
    } catch {
      return null;
    }
  })();
  return markedPromise;
}

// Render a single message body: markdown via marked when loaded, else
// plain-text escaping via ``chatTextToHtml``.
function renderBody(text, markedRef) {
  const raw = stripFiresideDirectives(text);
  // Strip leading `> `-quote block; the shared component shows the
  // quoted preview separately on reply-headers. For Phase 1 we just
  // keep the stripped body and skip the quoted block.
  const {rest} = stripLeadingQuoteBlock(raw);
  if (markedRef && typeof markedRef.parse === "function") {
    try {
      return markedRef.parse(rest, {breaks: true, gfm: true});
    } catch {}
  }
  return chatTextToHtml(rest);
}

// Every link in a rendered message opens in a new tab (the console runs in a
// wrapper where long-press is taken, so "open in new tab" isn't available),
// and a bare scheme-less address ("console.cloud.google.com/apis") becomes
// an https link. Runs on the rendered DOM: raw-HTML escaping is untouched,
// and only text nodes outside links / code are linkified. ``linkFixer`` (a
// property the host may set on the element) gets every link last: the console
// points links to the home-only status site at its own pages.
function fixLinks(root, linkFixer) {
  if (!root || !root.querySelectorAll) return;
  const doc = root.ownerDocument || document;
  const walker = doc.createTreeWalker(root, 4 /* NodeFilter.SHOW_TEXT */);
  const hits = [];
  for (let n = walker.nextNode(); n; n = walker.nextNode()) {
    if (n.parentElement && n.parentElement.closest("a, code, pre")) continue;
    const links = bareUrlLinks(n.nodeValue);
    if (links.length) hits.push([n, links]);
  }
  for (const [n, links] of hits) {
    const frag = doc.createDocumentFragment();
    let pos = 0;
    for (const l of links) {
      if (l.start > pos) frag.append(n.nodeValue.slice(pos, l.start));
      const a = doc.createElement("a");
      a.href = l.href;
      a.textContent = l.text;
      frag.append(a);
      pos = l.end;
    }
    if (pos < n.nodeValue.length) frag.append(n.nodeValue.slice(pos));
    n.replaceWith(frag);
  }
  for (const a of root.querySelectorAll("a[href]")) {
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    if (linkFixer) linkFixer(a);
  }
}

// Normalize a message row to the component's internal shape.
//   {from: "jason"|"alice", at, text, id, attachments, variant, steps, turn_id}
// Connection upkeep. A history request older than this is given up on: a
// socket killed while the phone was suspended may never settle, and history
// loading is single-flight, so one hung request would stop every later poll.
const HISTORY_TIMEOUT_MS = 15000;
const CONN_LOST_MS = 5000;           // history failing this long: say so + Retry
const STREAM_RETRY_MS = 10000;       // reopen a stream the browser gave up on
const POLL_GAP_MS = 10000;           // poll timer this late: we were suspended
const PENDING_MAX_S = 3600;          // pending-from-history: older questions don't spin

function normalizeRow(row) {
  const out = {...row};
  const from = String(out.from || out.role || "").toLowerCase();
  out.from = (from === "jason" || from === "user") ? "jason" : "alice";
  out.text = out.text || out.body || "";
  out.at = out.at || "";
  return out;
}

function parseAt(at) {
  if (typeof at === "number") return at;
  if (typeof at === "string") {
    const n = parseIso(at);
    if (!isNaN(n)) return n / 1000;
  }
  return 0;
}

function fmtWhen(at) {
  const t = parseAt(at);
  if (!t) return "";
  const d = new Date(t * 1000);
  const now = Date.now();
  const diff = Math.abs(now - d.getTime());
  if (diff < 24 * 3600 * 1000) {
    return d.toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"});
  }
  return d.toLocaleString([], {
    month: "short", day: "numeric",
    hour: "2-digit", minute: "2-digit",
  });
}

// ─── the element ─────────────────────────────────────────────────────

export class AliceChatElement extends HTMLElement {
  static get observedAttributes() {
    return [
      "endpoint", "history", "stream", "react-url",
      "instance-id", "channel", "max-files", "poll-ms", "mutate-url",
      "fit-viewport", "voice-url", "send-now-url",
    ];
  }

  constructor() {
    super();
    this._shadow = this.attachShadow({mode: "open"});
    this._shadow.innerHTML = `<style>${STYLE}</style>${HTML}`;
    if (CSS_SHEET) {
      // adopted sheets dedupe cross-instance; prefer when available.
      try {
        this._shadow.adoptedStyleSheets = [CSS_SHEET];
        this._shadow.querySelector("style")?.remove();
      } catch {}
    }
    // Full-screen gallery for image / video attachments (the only place their
    // Download / Share live), and — in the installed home-screen app — no
    // link in the chat may replace the app window (lightbox.js).
    this._viewer = new MediaViewer(this._shadow);
    guardAppNavigation(this._shadow);
    this._rendered = new Map(); // key -> element
    this._pending = [];         // optimistic echoes awaiting their server row
    this._sentHere = new Set(); // client ids of what this page has sent
    this._elsewhereAt = 0;      // when he last spoke to her somewhere else (shouldSpeakRow)
    this._cutoff = 0;           // epoch-seconds for "clear view"
    this._es = null;
    this._pollTimer = null;
    this._stickToBottom = true;
    this._loadingOlder = false;
    this._attachments = [];
    this._working = false;
    this._workingSince = 0;        // epoch ms the running turn started
    this._activity = "";           // "thinking" | "writing" | ""
    this._step = "";               // running tool name
    this._detail = "";             // running tool's progress line (metadata)
    this._lost = false;            // live stream dropped while working
    this._connFailAt = 0;          // epoch ms history first failed (0 = fine)
    this._connLost = false;        // failing long enough to announce
    this._streamAt = 0;            // epoch ms the current stream was opened
    this._logTop = 0;              // last scroll position (lost on detach)
    this._workTimer = null;
    this._turnLive = false;        // backend reported a running turn
    this._sending = 0;             // POSTs in flight
    this._drafts = new Map();      // "turn:idx" -> {el, body, text, dirty}
    this._doneDrafts = new Set();  // draft keys whose final row rendered
    this._draftRaf = 0;
    this._traces = new Map();      // turn_id -> {el, det, row, live}
    this._traceDirty = new Set();  // turn ids awaiting a repaint
    this._traceRaf = 0;
    this._traceTick = 0;           // 1 s summary timer while a trace is live
    this._openTraces = loadOpenTraces(globalThis.localStorage);
    this._act = null;              // last alice.activity event
    this._actAt = 0;               // epoch ms it arrived
    this._actErrAt = 0;            // epoch ms the stream dropped (0 = up)
    this._actLostAt = 0;           // epoch ms the line stopped being current
    this._actTimer = null;
    this._ready = false;
    this._marked = null;
    this._drawnRaw = [];  // redraws waiting for marked; null once it's settled
    this._press = null;         // in-flight long-press {timer, x, y, el}
    this._suppressClickUntil = 0;
    this._lpFired = false;
    this._lpOpenedAt = 0;
    this._sheetRow = null;      // row the action sheet targets
    this._sheetEl = null;
    this._unread = 0;           // rows that arrived while scrolled up
    this._jumping = false;      // jump-to-latest smooth scroll in flight
    this._jumpTimer = 0;
    this._errTimer = 0;
  }

  // ── public API ──
  async refresh() { return this._loadHistory(); }
  clear() {
    this._cutoff = Math.floor(Date.now() / 1000);
    const log = this._log;
    if (log) log.innerHTML = "";
    this._rendered.clear(); this._historyText = null;
    this._pending = [];
    this._drafts.clear();
    this._traces.clear();
    this._unread = 0;
    this._updateJump();
  }
  async sendText(text, opts = {}) { return this._doSend(text, opts); }
  // Smooth-scroll to the newest message and resume stick-to-bottom.
  jumpToLatest({smooth = true} = {}) {
    const log = this._log;
    if (!log) return;
    this._unread = 0;
    this._stickToBottom = true;
    const reduce = globalThis.matchMedia
      && globalThis.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (smooth && !reduce && typeof log.scrollTo === "function") {
      this._jumping = true;
      clearTimeout(this._jumpTimer);
      // Safety net: never leave the guard on if the scroll stalls.
      this._jumpTimer = setTimeout(() => this._endJump(), 1500);
      log.scrollTo({top: log.scrollHeight, behavior: "smooth"});
    } else {
      log.scrollTop = log.scrollHeight;
    }
    this._updateJump();
  }

  // ── lifecycle ──
  connectedCallback() {
    _fitRegister(this);
    if (this._ready) { this._reattached(); return; }
    this._ready = true;
    const r = this._shadow;
    this._log = r.querySelector(".chat-log");
    if (globalThis.consoleApp?.said) this.saying(globalThis.consoleApp.said);     // opened in the app while she speaks
    this._backend = r.querySelector(".backend");
    this._instance = r.querySelector(".instance");
    this._working_el = r.querySelector(".chat-working");
    this._working_label = r.querySelector(".working-label");
    this._actEl = r.querySelector(".activity");
    this._actEl.querySelector(".activity-line").addEventListener("click", () => {
      this._actEl.classList.toggle("open");
      this._paintActivity();
      this._repin();
    });
    this._startActivity();
    this._form = r.querySelector(".chat-composer");
    this._textarea = r.querySelector("textarea");
    this._attBox = r.querySelector(".attachments");
    this._status = r.querySelector('[data-role="status"]');
    this._clearBtn = r.querySelector('[data-action="clear"]');
    this._fileInput = r.querySelector('input[type="file"]');
    this._jumpBtn = r.querySelector(".jump-latest");
    this._jumpLabel = r.querySelector(".jump-label");
    this._composerErr = r.querySelector(".composer-error");
    this._signinEl = r.querySelector(".signin-banner");
    this._signinEl.addEventListener("click", () => this._goSignIn());
    this._connEl = r.querySelector(".conn-banner");
    this._connEl.addEventListener("click", () => this._retryNow());
    this._unsentClipEl = r.querySelector(".unsent-clip");
    this._unsentClipEl.querySelector(".unsent-clip-send").addEventListener("click", () => this._sendStashedClip());
    this._unsentClipEl.querySelector(".unsent-clip-x").addEventListener("click", () => this._dropStashedClip());
    this._wireSendHint(r);

    // Instance label
    const inst = this.getAttribute("instance-id") || "";
    this._instance.textContent = inst || "";

    // Event wiring
    this._form.addEventListener("submit", this._onSubmit.bind(this));
    this._textarea.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && this._edit) {
        e.preventDefault();
        this._cancelEdit();
        return;
      }
      if (shouldSubmitOnKey(e)) {
        e.preventDefault();
        this._form.requestSubmit();
      }
    });
    this._textarea.addEventListener("paste", this._onPaste.bind(this));
    this._textarea.addEventListener("input", () => this._paintComposerTools());
    // Typing collapse (touch): focus in/out repaints the composer. Leaving
    // is deferred so the layout doesn't jump under the tap that blurred the
    // box (the tap must land where the finger is: ✕, a bubble button, …).
    this._form.addEventListener("focusin", () => {
      clearTimeout(this._typingBlurT);
      this._paintComposerTools();
    });
    this._form.addEventListener("focusout", () => {
      clearTimeout(this._typingBlurT);
      this._typingBlurT = setTimeout(() => this._paintComposerTools(), 350);
    });
    this._fileInput.addEventListener("change", this._onFiles.bind(this));
    this._clearBtn.addEventListener("click", () => this.clear());
    this._log.addEventListener("scroll", () => {
      if (!this.isConnected) return;
      this._logTop = this._log.scrollTop;
      // The log's box just changed size: the browser moved the scroll
      // position, not the user. The observer below re-pins right after.
      if (this._stickToBottom && this._logRO && this._log.clientHeight !== this._logH) return;
      const near = isNearBottom(this._log, STICK_THRESHOLD_PX);
      // While a jump's smooth scroll is travelling, intermediate scroll
      // events are not the user scrolling up — keep sticking.
      if (this._jumping && !near) return;
      if (near) this._endJump();
      this._stickToBottom = near;
      if (near) this._unread = 0;
      this._updateJump();
      if (isNearTop(this._log, LOAD_OLDER_THRESHOLD_PX)) {
        this._loadOlder().catch(() => {});
      }
    });
    // The user grabbing the scroll mid-jump cancels the jump.
    for (const ev of ["wheel", "touchstart"]) {
      this._log.addEventListener(ev, () => { if (this._jumping) this._endJump(); },
        {passive: true});
    }
    this._jumpBtn.addEventListener("click", () => this.jumpToLatest());
    // Images / video posters finishing loading grow the log after the
    // row was appended; keep a stuck view pinned to the bottom.
    this._log.addEventListener("load", () => this._repin(), true);
    this._log.addEventListener("loadedmetadata", () => this._repin(), true);
    // The log's own box shrinking (keyboard opening, rotation, composer
    // growing) keeps scrollTop, which would hide the newest message —
    // re-pin when the user was at the bottom.
    if (typeof ResizeObserver === "function") {
      this._logRO = new ResizeObserver(() => {
        this._logH = this._log.clientHeight;
        if (this._stickToBottom) this._log.scrollTop = this._log.scrollHeight;
      });
      this._logRO.observe(this._log);
    }
    // Focusing the input must not leave the page scrolled (iOS scrolls
    // the document to reveal a focused field) — fit-viewport only.
    this._textarea.addEventListener("focus", () => {
      if (this.hasAttribute("fit-viewport")) _fitSchedule();
    });

    this._wireMessageActions();
    this._wireVoice(r);

    _loadMarked(import.meta.url).then((m) => {
      this._marked = m;
      // Messages drawn before it arrived are raw text until now.
      const stick = this._stickToBottom;
      for (const draw of this._drawnRaw) draw();
      this._drawnRaw = null;
      if (stick) this._log.scrollTop = this._log.scrollHeight;
    });

    // Host page (alice-console presence) saw the sign-in lapse first.
    this._onAuthLapsed = () => { this._authCheck({force: true}); };
    // Back from the background / sleep / a network change.
    this._onWake = (ev) => {
      if (ev.type === "visibilitychange" && document.hidden) return;
      if (ev.type === "pageshow" && !ev.persisted) return;
      this._wake();
    };
    this._onOffline = () => this._connFailed();
    this._listenPage(true);

    // Boot
    this._loadHistory().then(() => { this._startStream(); this._restoreUnsent(); });
  }

  // Listeners outside the element: on while it's on the page, off otherwise.
  _listenPage(on) {
    const f = on ? "addEventListener" : "removeEventListener";
    window[f]("alice-auth-lapsed", this._onAuthLapsed);
    window[f]("pageshow", this._onWake);
    window[f]("online", this._onWake);
    window[f]("offline", this._onOffline);
    document[f]("visibilitychange", this._onWake);
    if (this._onVis) document[f]("visibilitychange", this._onVis);
  }

  // Put back on the page. CozyHem keeps one element and moves it in and out
  // per tab; everything disconnectedCallback stopped starts again here.
  _reattached() {
    this._listenPage(true);
    // Detaching zeroes the log's scroll position.
    const stick = this._stickToBottom, top = this._logTop;
    const place = () => {
      if (!this.isConnected) return;
      this._log.scrollTop = stick ? this._log.scrollHeight : top;
      this._stickToBottom = stick;
    };
    place();
    requestAnimationFrame(place);
    this._startActivity();
    if (this._working) this.setWorking(true);  // timer: still from _workingSince
    this._scheduleDraftPaint();
    for (const tid of Array.from(this._traceDirty)) this._markTrace(tid);
    this._syncTraceTick();
    this._startStream();
    this._wake();
  }

  // Send-button tooltip: only described (aria-describedby) where it can
  // actually show — fine pointer + hover. Escape dismisses it (WCAG 1.4.13)
  // until the pointer / focus leaves the button.
  _wireSendHint(r) {
    const btn = r.querySelector(".send-wrap .btn-primary");
    const wrap = r.querySelector(".send-wrap");
    if (!btn || !wrap) return;
    const mq = typeof matchMedia === "function"
      ? matchMedia("(hover: hover) and (pointer: fine)") : null;
    const sync = () => {
      if (mq && mq.matches) btn.setAttribute("aria-describedby", "ac-send-hint");
      else btn.removeAttribute("aria-describedby");
    };
    sync();
    if (mq && mq.addEventListener) mq.addEventListener("change", sync);
    btn.addEventListener("keydown", (e) => {
      if (e.key === "Escape") wrap.classList.add("hint-dismissed");
    });
    const reset = () => wrap.classList.remove("hint-dismissed");
    btn.addEventListener("blur", reset);
    btn.addEventListener("mouseleave", reset);
  }

  disconnectedCallback() {
    _fitUnregister(this);
    if (this._viewer) this._viewer.close();
    if (this._conv) this._convStop("");
    if (this._listen) this._lsnStop("");
    clearInterval(this._txTimer);
    this._micAbort();
    this._stopSpeaking();
    this._listenPage(false);
    if (this._es) { try { this._es.close(); } catch {} this._es = null; }
    if (this._pollTimer) { clearInterval(this._pollTimer); this._pollTimer = null; }
    if (this._draftRaf) { cancelAnimationFrame(this._draftRaf); this._draftRaf = 0; }
    if (this._workTimer) { clearInterval(this._workTimer); this._workTimer = null; }
    if (this._actTimer) { clearInterval(this._actTimer); this._actTimer = null; }
    if (this._traceRaf) { cancelAnimationFrame(this._traceRaf); this._traceRaf = 0; }
    if (this._traceTick) { clearInterval(this._traceTick); this._traceTick = 0; }
    clearTimeout(this._connTimer);
    this._connFailAt = 0;  // time off the page isn't an outage
  }

  attributeChangedCallback(name) {
    if (name === "fit-viewport") { _fitSchedule(); return; }
    // Backend URLs changed mid-life: tear down + boot again.
    if (!this._ready) return;
    if (["endpoint", "history", "stream"].includes(name)) {
      if (this._es) { try { this._es.close(); } catch {} this._es = null; }
      this._rendered.clear(); this._historyText = null;
      this._pending = [];
      this._drafts.clear();
      this._traces.clear();
      if (this._log) this._log.innerHTML = "";
      this._loadHistory().then(() => this._startStream());
    }
    if (name === "voice-url" && this._voiceCtl) {
      this._voiceCtl.hidden = !this._voiceUrl;
    }
    if ((name === "mutate-url" || name === "voice-url") && this._log) {
      this._log.classList.toggle("actions-on", this._menuOn);
    }
    if (name === "react-url" && this._log) {
      this._log.classList.toggle("react-on", !!this._reactUrl);
    }
    if (name === "instance-id" && this._instance) {
      this._instance.textContent = this.getAttribute("instance-id") || "";
    }
  }

  // ── URL + option helpers ──
  get _endpoint() { return this.getAttribute("endpoint") || "/api/chat"; }
  get _historyUrl() { return this.getAttribute("history") || this._endpoint; }
  get _streamUrl() { return this.getAttribute("stream") || "/api/chat/stream"; }
  get _reactUrl() { return this.getAttribute("react-url") || ""; }
  get _mutateUrl() { return this.getAttribute("mutate-url") || ""; }
  get _privateUrl() { return this.getAttribute("private-url") || ""; }
  get _sendNowUrl() {
    const a = this.getAttribute("send-now-url");
    if (a) return a;
    const c = this.getAttribute("cancel-url") || "";
    return /\/cancel-queued$/.test(c) ? c.replace(/\/cancel-queued$/, "/send-now") : "";
  }
  get _voiceUrl() { return (this.getAttribute("voice-url") || "").replace(/\/+$/, ""); }
  get _channel() { return this.getAttribute("channel") || "default"; }
  get _maxFiles() {
    const n = parseInt(this.getAttribute("max-files") || "", 10);
    return Number.isFinite(n) && n > 0 ? n : MAX_FILES;
  }
  get _pollMs() {
    const n = parseInt(this.getAttribute("poll-ms") || "", 10);
    return Number.isFinite(n) && n > 0 ? n : 5000;
  }

  // ── history ──
  // Single-flight: callers that arrive while a fetch is running share it
  // and get one trailing re-fetch (bursts of stream events used to fan
  // out into a full-history GET each).
  _loadHistory() {
    if (this._historyInFlight) {
      this._historyAgain = true;
      return this._historyInFlight;
    }
    this._historyInFlight = this._fetchHistory().finally(() => {
      this._historyInFlight = null;
      if (this._historyAgain) {
        this._historyAgain = false;
        this._loadHistory();
      }
    });
    return this._historyInFlight;
  }

  async _fetchHistory() {
    const ctl = this._historyCtl = new AbortController();
    this._historyAt = Date.now();
    const timer = setTimeout(() => ctl.abort(), HISTORY_TIMEOUT_MS);
    try {
      // Conditional GET by hand: backends ETag the history, and nearly
      // every poll is "unchanged" → a bodiless 304. (Done explicitly
      // because browsers won't revalidate status-site's HTTP/1.0
      // responses from their own cache.) ``_historyText`` is nulled
      // whenever the rendered rows are cleared, forcing a full body.
      const url = this._historyUrl;
      const cond = this._historyText != null && this._historyEtag
        && this._historyUrlSeen === url;
      const r = await fetch(url, {
        credentials: "same-origin",
        cache: "no-store",
        headers: cond ? {"If-None-Match": this._historyEtag} : {},
        signal: ctl.signal,
      });
      if (r.status !== 304) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        const text = await r.text();
        this._historyEtag = r.headers.get("ETag") || null;
        // Same body as last time (a backend without ETags): skip work.
        if (text !== this._historyText || this._historyUrlSeen !== url) {
          const data = JSON.parse(text);
          // A relay (CozyHem) answers 200 + ``error`` when it can't reach Alice.
          if (data.error && !(data.messages || data.rows || []).length) throw new Error(data.error);
          this._historyText = text;
          this._historyUrlSeen = url;
          const rows = data.messages || data.rows || [];
          rows.forEach(m => this._renderRow(m, {history: true}));
          this._keepOrder(rows);
          this._placeLiveTraces();
        }
      }
      this._backend.textContent = "live";
      this._backend.classList.remove("err");
      if (this._authLost) this._setSignedOut(false);
      this._connOk();
      this._syncPending();
    } catch (e) {
      if (ctl.woken) return;  // dropped by _wake(); a new request follows
      this._connFailed();
      this._backend.textContent = "offline (" + (e.message || e) + ")";
      this._backend.classList.add("err");
      this._emit("alice-chat-error", {phase: "history", error: String(e)});
      this._authCheck();
    } finally {
      clearTimeout(timer);
    }
  }

  // ── connection upkeep ──
  // Catch up now: refetch history (dropping a request that may have died
  // with the phone's sockets) and replace the stream.
  _wake() {
    if (this._conv && this._conv.line) this._conv.line.wake();
    else this._askForLine();
    if (!this._ready || !this.isConnected) return undefined;
    this._pollAt = Date.now();
    if (this._historyInFlight && this._historyCtl && Date.now() - this._historyAt > 1000) {
      this._historyCtl.woken = true;
      this._historyCtl.abort();
    }
    this.reconnectStream();
    return this._loadHistory();
  }

  _retryNow() {
    this._connEl.textContent = "Reconnecting to Alice…";
    Promise.resolve(this._wake()).finally(() => this._paintConn());
  }

  _connFailed() {
    if (!this.isConnected) return;
    if (!this._connFailAt) this._connFailAt = Date.now();
    clearTimeout(this._connTimer);
    const left = CONN_LOST_MS - (Date.now() - this._connFailAt);
    if (left > 0) {
      this._connTimer = setTimeout(() => { if (this._connFailAt) this._connFailed(); }, left);
      return;
    }
    if (this._connLost) return;
    this._connLost = true;
    this._paintConn();
  }

  _connOk() {
    clearTimeout(this._connTimer);
    this._connFailAt = 0;
    if (!this._connLost) return;
    this._connLost = false;
    this._paintConn();
    this.reconnectStream();  // whatever killed the requests killed it too
  }

  _paintConn() {
    // Signed out has its own banner (and its own way back).
    const on = this._connLost && !this._authLost;
    this._connEl.textContent = on ? "Connection to Alice lost. Still trying. Tap to retry now." : "";
    this._connEl.hidden = !on;
    this._paintWorking();
  }

  // ``pending-from-history``: hosts whose backend doesn't report running
  // turns (CozyHem). The newest question without an answer keeps the working
  // bar up, timed from when it was sent, also after a page reload.
  _syncPending() {
    if (!this.hasAttribute("pending-from-history") || this._turnLive) return;
    let ask = null;
    const answers = [];
    for (const el of this._rendered.values()) {
      const row = el._row;
      if (!row || row._local) continue;
      if (row.from === "alice") {
        // A reply names its question; without that, anything later counts.
        answers.push(parseAt(row.in_reply_to || row.at));
      } else if (!el.classList.contains("failed")) {
        if (row._pending) return;  // just sent, not stored yet: _doSend's bar stands
        if (!ask || parseAt(row.at) >= parseAt(ask.at)) ask = row;
      }
    }
    const at = ask ? parseAt(ask.at) : 0;
    const open = at && Date.now() / 1000 - at < PENDING_MAX_S && !answers.some((t) => t >= at);
    if (open) {
      if (!this._working) this.setWorking(true, {since: at});
    } else if (this._working && !this._sending) {
      this.setWorking(false);
    }
  }

  // ── signed-out detection ──
  // Is a failure a lapsed sign-in (Cloudflare Access or the console's own
  // session)? See authStateOf. Throttled to one probe per 10 s unless
  // ``force`` (a send / clip just failed); concurrent callers share it.
  _authCheck({force = false} = {}) {
    if (this._authProbe) return this._authProbe;
    if (!force && this._authProbeAt && Date.now() - this._authProbeAt < 10000) {
      return Promise.resolve(this._authLost ? "signed-out" : "unknown");
    }
    this._authProbeAt = Date.now();
    this._authProbe = (async () => {
      let state;
      try {
        const ctl = new AbortController();
        const timer = setTimeout(() => ctl.abort(), HISTORY_TIMEOUT_MS);
        const r = await fetch(this._historyUrl, {
          credentials: "same-origin", redirect: "manual", cache: "no-store", signal: ctl.signal,
        }).finally(() => clearTimeout(timer));
        state = authStateOf(r);
      } catch { state = "offline"; }
      if (state === "signed-out") this._setSignedOut(true);
      else if (state === "ok" && this._authLost) this._setSignedOut(false);
      return state;
    })().finally(() => { this._authProbe = null; });
    return this._authProbe;
  }

  _setSignedOut(on) {
    on = !!on;
    if (this._signinEl) this._signinEl.hidden = !on;
    if (on === !!this._authLost) return;
    this._authLost = on;
    if (on) {
      this._backend.textContent = "signed out";
      this._backend.classList.add("err");
      this._status.textContent = "Signed out. Tap to sign in.";
    }
    this._paintConn();
    this._emit("alice-chat-auth", {signedIn: !on});
  }

  // Sign in again: a full navigation (Cloudflare Access only answers those),
  // so park whatever is in the composer first; _restoreUnsent puts it back.
  _goSignIn() {
    this._stashUnsent(this._textarea.value);
    try { location.assign(this.getAttribute("signin-url") || "/"); } catch {}
  }

  _stashUnsent(text) {
    const t = String(text || "");
    if (!t.trim()) return;
    try { globalThis.localStorage?.setItem(unsentKey(this._channel), JSON.stringify({text: t, at: Date.now()})); } catch {}
  }

  _putBackText(text) {
    const t = String(text || "");
    if (!t.trim() || this._textarea.value.trim()) return false;
    this._textarea.value = t;
    this._textarea.dispatchEvent(new Event("input", {bubbles: true}));
    return true;
  }

  // After the sign-in round trip: unsent text back into the composer (he
  // taps Send — never auto-sent), and an unsent voice clip offered.
  async _restoreUnsent() {
    const key = unsentKey(this._channel);
    let saved = null;
    try { saved = JSON.parse(globalThis.localStorage?.getItem(key) || "null"); } catch {}
    if (saved && saved.text) {
      if (this._putBackText(saved.text) || this._textarea.value === saved.text) {
        try { globalThis.localStorage?.removeItem(key); } catch {}
        this._showComposerError("Your unsent message is back in the box. Tap Send.");
      }
    }
    const clip = await _unsentClipGet(key).catch(() => null);
    if (clip && clip.pcm && clip.pcm.length && clip.rate) {
      this._stashedClip = clip;
      const secs = Math.max(1, Math.round(clip.pcm.length / clip.rate));
      this._unsentClipEl.querySelector(".unsent-clip-label").textContent = `Unsent voice clip (${secs}s)`;
      this._unsentClipEl.hidden = false;
    }
  }

  async _stashClip(pcm, rate) {
    this._stashedClip = {pcm, rate, at: Date.now()};
    await _unsentClipPut(unsentKey(this._channel), this._stashedClip).catch(() => {});
  }

  _dropStashedClip() {
    this._stashedClip = null;
    if (this._unsentClipEl) this._unsentClipEl.hidden = true;
    _unsentClipDel(unsentKey(this._channel)).catch(() => {});
  }

  _sendStashedClip() {
    const clip = this._stashedClip;
    this._dropStashedClip();
    if (clip) this._sendClip(clip.pcm, clip.rate);
  }

  async _loadOlder() {
    if (this._loadingOlder) return;
    this._loadingOlder = true;
    try {
      // Only status-site honors ?before=; others simply ignore the param.
      const rows = Array.from(this._rendered.values()).map(el => el._row).filter(Boolean);
      const cursor = earliestAt(rows);
      if (!cursor) return;
      const url = this._historyUrl + (this._historyUrl.includes("?") ? "&" : "?")
        + "before=" + encodeURIComponent(cursor) + "&limit=" + CHAT_PAGE_SIZE;
      const r = await fetch(url, {credentials: "same-origin"});
      if (!r.ok) return;
      const data = await r.json();
      const prev = this._log.scrollHeight;
      (data.messages || data.rows || []).forEach(m => this._renderRow(m, {prepend: true}));
      // Preserve scroll position as new rows prepend. When no new rows
      // landed (empty page, or all dedupe to already-rendered) scrollHeight
      // is unchanged, so touching scrollTop would snap the viewport back
      // to 0 and swallow wheel input at the top of the thread.
      if (this._log.scrollHeight !== prev) {
        this._log.scrollTop = this._log.scrollHeight - prev;
      }
    } catch {}
    finally { this._loadingOlder = false; }
  }

  // ── streaming + fallback poll ──
  _startStream() {
    if (this._es || !this.isConnected) return;
    this._streamAt = Date.now();
    try {
      const es = new EventSource(this._streamUrl, {withCredentials: true});
      this._es = es;
      es.addEventListener("message", (ev) => {
        let p = null;
        try { p = JSON.parse(ev.data); } catch {}
        const link = p && p.type === "console.link" ? p : null;
        this._emit("alice-chat-link", {phase: "frame", link});
        if (link) return;
        try { this._applyEvent(p); } catch {}
      });
      es.addEventListener("error", () => {
        // closed: an HTTP error — EventSource won't retry that by itself.
        this._emit("alice-chat-link", {phase: "error", closed: es.readyState === 2});
        if (!this._actErrAt) this._actErrAt = Date.now();
        this._backend.textContent = "reconnecting…";
        this._authCheck();
        // Keep everything on screen; the reconnect snapshot + history
        // fetch reconcile whatever happened meanwhile.
        if (this._working) { this._lost = true; this._paintWorking(); }
      });
      es.addEventListener("open", () => {
        this._backend.textContent = "live";
        this._backend.classList.remove("err");
        if (this._lost) { this._lost = false; this._paintWorking(); }
      });
    } catch {
      this._backend.textContent = "no-SSE (polling)";
    }
    // Belt-and-braces poll — status-site's SSE page:chat only fires on
    // deep-dict change, so an identical-looking row between SSE drops
    // could otherwise go un-rendered.
    if (!this._pollTimer) {
      this._pollAt = Date.now();
      this._pollTimer = setInterval(() => {
        if (document.hidden) return;
        // Timers that stood still mean we were suspended, sometimes without
        // any page event.
        const late = Date.now() - this._pollAt > this._pollMs + POLL_GAP_MS;
        this._pollAt = Date.now();
        if (late) { this._wake(); return; }
        // EventSource never retries after an HTTP error.
        if (this._es && this._es.readyState === 2 && Date.now() - this._streamAt > STREAM_RETRY_MS) {
          this.reconnectStream();
        }
        this._loadHistory().catch(() => {});
      }, this._pollMs);
    }
  }

  // Drop the stream and open a new one now (host page: back from the
  // background, network change, stream given up by the browser). The new
  // stream's snapshot reconciles drafts and history.
  reconnectStream() {
    if (!this._ready || !this._es) return;
    // The host page and _wake() both react to the same return: one new stream.
    if (this._es.readyState === 0 && Date.now() - this._streamAt < 1000) return;
    try { this._es.close(); } catch {}
    this._es = null;
    this._startStream();
  }

  _applyEvent(payload) {
    if (!payload) return;
    if (payload.type === "alice.activity") { this._onActivity(payload); return; }
    if (payload.type === "chat.draft") { this._onDraft(payload); return; }
    if (payload.type === "chat.looking") {
      if (payload.on) this._convLooking(String(payload.turn_id)); else this._convLooked(String(payload.turn_id));
      return;
    }
    if (payload.type === "chat.trace") { this._onTraceStep(payload); return; }
    if (payload.type === "chat.draft_cancel") {
      this._dropDraft(draftKey(payload));
      return;
    }
    if (payload.type === "chat.step") {
      const live = (payload.phase === "start" || payload.phase === "progress") && payload.tool;
      this._step = live ? String(payload.tool) : "";
      // "progress": the running tool's short status ("waiting on ComfyUI · position 7").
      this._detail = live && payload.phase === "progress" ? String(payload.detail || "") : "";
      this._activity = "";
      this.setWorking(true);
      return;
    }
    if (payload.type === "chat.activity") {
      this._activity = String(payload.state || "");
      this._step = "";
      this._detail = "";
      this.setWorking(true);
      return;
    }
    if (payload.type === "chat.turn") {
      if (payload.phase === "start") {
        this._turnLive = true;
        this.setWorking(true, {since: payload.since});
      } else {
        this._turnLive = false;
        // Never wipe: a draft still open here had no stored row (the
        // backend stores partials before "end"); keep it, marked.
        for (const [k, d] of this._drafts) {
          if (d.turnId === String(payload.turn_id)) this._interruptDraft(k);
        }
        this._endTrace(String(payload.turn_id));
        this.setWorking(false);
      }
      return;
    }
    if (payload.type === "snapshot" && Array.isArray(payload.drafts)) {
      // Reconnected: the server's open drafts update ours. A draft the
      // server no longer has is kept (marked interrupted) — the history
      // fetch below replaces it in place if its stored row exists.
      const live = new Set(payload.drafts.map(draftKey));
      for (const k of Array.from(this._drafts.keys())) {
        if (!live.has(k) && !this._drafts.get(k).line) this._interruptDraft(k);
      }
      payload.drafts.forEach(d => this._onDraft(d));
      // Live trace blocks of the running turn (reload mid-turn); a block
      // the server no longer reports live just stops ticking.
      const liveTraces = Array.isArray(payload.traces) ? payload.traces : [];
      const liveIds = new Set(liveTraces.map(t => String(t.turn_id)));
      for (const [tid, t] of this._traces) if (t.live && !liveIds.has(tid)) this._endTrace(tid);
      liveTraces.forEach(t => this._placeLiveTrace(this._upsertTrace(t, {live: true}), String(t.turn_id)));
      this._turnLive = !!payload.working;
      if (payload.working) {
        this._activity = String(payload.activity || "");
        this._step = String(payload.step || "");
        this._detail = String(payload.detail || "");
        this.setWorking(true, {since: payload.since});
      } else if (!this._sending) {
        this.setWorking(false);
      }
    }
    if (payload.type === "chat.message" && payload.row) {
      this._renderRow(payload.row);
      return;
    }
    if (payload.type === "chat.removed") {
      // A queued message taken back for editing (maybe in another tab).
      this._dropRendered(r => (payload.id && r.id === payload.id)
        || (payload.client_id && r.client_id === payload.client_id));
      return;
    }
    if (payload.type === "chat.reset") {
      // The display log was rewritten (rewind / edit / delete, maybe from
      // another tab): drop everything and re-fetch.
      this._reloadAll();
      return;
    }
    // Only chat-relevant stream events refetch history. The console
    // relays status-site's whole /api/events stream, so any other
    // dashboard section's update used to trigger a full-history GET too.
    if (historyRefreshEvent(payload)) this._loadHistory();
  }

  // The server's list is the order. What arrives here in another one (his message, sent from the
  // phone app, after the first words of an answer) is put where it belongs.
  _keepOrder(rows) {
    const elOf = (raw) => {
      const row = normalizeRow(raw);
      if (row.variant !== "trace") return this._rendered.get(chatRowKey(row));
      const t = this._traces.get(String(row.turn_id || ""));
      return t && !t.live ? t.el : undefined;
    };
    const order = rows.map(elOf).filter(el => el && el.parentNode === this._log);
    const moves = orderMoves(Array.from(this._log.children), order);
    if (moves.length) keepSelection(this._shadow, () => { for (const [el, next] of moves) this._log.insertBefore(el, next); });
    if (moves.length) this._repin();
  }

  // ── rendering ──
  // One bubble in the place of another; text he has selected in it stays selected.
  _swap(old, el) { keepSelection(this._shadow, () => old.replaceWith(el), old, el); }

  _renderRow(raw, {prepend = false, history = false} = {}) {
    if (raw && raw.from === "jason") {
      // A continuation of a message he carried on from (conversation mode):
      // one bubble with the whole stitched text; the earlier one is hidden.
      const cont = parseContinuation(raw.text);
      if (cont) raw = {...raw, text: cont.text, continues_text: cont.prev, _rawText: raw.text};
    }
    const row = normalizeRow(raw);
    // Taken back for editing (queued): a history poll that raced the
    // cancel must not bring it back.
    if (this._removedKeys && this._removedKeys.has(chatRowKey(row))) return;
    if (row.variant === "trace") {
      const at = parseAt(row.at);
      if (at && this._cutoff && at < this._cutoff) return;
      this._upsertTrace(row, {prepend, live: false});
      return;
    }
    const key = chatRowKey(row);
    if (row.from === "jason" && row.client_id && !this._rendered.has(key)) {      // each once, not at every look
      if (row._pending) { this._sentHere.add(row.client_id); this._elsewhereAt = 0; }
      else if (row.input === "voice" && raw.voice_mode !== "call" && !prepend && !this._sentHere.has(row.client_id)) {
        this._elsewhereAt = Math.max(this._elsewhereAt, parseAt(row.at) || 0);
      }
    }
    // The server row confirming one of our optimistic echoes replaces the
    // echo in place (server ``at`` / attachment URLs win) instead of
    // rendering a second bubble — echo and row are stamped by different
    // clocks, so ``from|at|text`` alone can't fold them (queued sends).
    const pi = matchPendingEcho(this._pending, row,
      {isRendered: k => this._rendered.has(k)});
    if (pi !== -1) {
      const echo = this._pending.splice(pi, 1)[0];
      const old = this._rendered.get(echo._key);
      this._rendered.delete(echo._key);
      if (this._rendered.has(key)) { old?.remove(); return; }
      const el = this._makeRowElement(row);
      el._row = row;
      this._convDecorateRow(el, row);
      this._rendered.set(key, el);
      if (old && old.parentNode) this._swap(old, el);
      else this._log.appendChild(el);
      this._repin();
      return;
    }
    const lk = lineKey(row.id), dk = this._drafts.has(lk) ? lk : draftKeyOf(row);
    if (dk) this._doneDrafts.add(dk);
    const draft = dk ? this._drafts.get(dk) : null;
    if (draft) {
      // Final text supersedes the streaming bubble, in place.
      this._drafts.delete(dk);
      if (this._rendered.has(key)) { draft.el.remove(); return; }
      const el = this._makeRowElement(row);
      el._row = row;
      this._convDecorateRow(el, row);
      this._rendered.set(key, el);
      this._swap(draft.el, el);
      this._repin();  // already counted when the draft bubble appeared
      // A reply mid-turn (Alice can send several) doesn't end the turn.
      if (!this._turnLive) this.setWorking(false);
      this._emit("alice-chat-reply", {row});
      return;
    }
    if (this._rendered.has(key)) {
      // Queued → read: the backend clears ``queued`` on the same row once
      // Alice ingests it; swap that bubble in place (never a second one).
      const old = this._rendered.get(key);
      // The same with the words of a private call: they may come a moment after the marker, or be deleted.
      if (old && old._row && !row._pending
          && (row.from === "jason" && !!old._row.queued !== !!row.queued
              || row.private && old._row.text !== row.text)) {
        const el = this._makeRowElement(row);
        el._row = row;
      this._convDecorateRow(el, row);
        this._rendered.set(key, el);
        this._swap(old, el);
      } else if (old && old._row && history) {
        this._syncReactions(old, row.reactions);
      }
      return;
    }
    const at = parseAt(row.at);
    if (at && this._cutoff && at < this._cutoff) return;

    const el = this._makeRowElement(row);
    el._row = row;
      this._convDecorateRow(el, row);
    this._rendered.set(key, el);
    if (row._pending) this._pending.push({...row, _key: key});
    if (prepend) {
      this._log.insertBefore(el, this._log.firstChild);
      this._updateJump();
    } else {
      // Said before she began the answer that is being written now, and only here after its first words.
      const late = at && !row._pending && [...this._drafts.values()].find(d => at * 1000 < d.since && d.el.parentNode === this._log);
      this._log.insertBefore(el, late ? late.el : null);
      // Our own sends never count as "new" (and _doSend jumps first).
      this._afterAppend({count: !row._pending && !row._local && !el.classList.contains("silent")});
    }
    if (row.from === "alice") {
      if (!this._turnLive) this.setWorking(false);
      this._emit("alice-chat-reply", {row});
    }
  }

  // ── live drafts ──
  _onDraft(p) {
    const k = draftKey(p);
    if (!k || this._doneDrafts.has(k)) return;
    const text = String(p.text || "");
    const d = this._drafts.get(k) || this._newDraft(k, String(p.turn_id));
    if (d.interrupted) {
      d.interrupted = false;
      d.el.classList.remove("interrupted");
      d.el.setAttribute("aria-busy", "true");
    }
    if (d.text === text) return;
    d.text = text;
    d.el.classList.toggle("silent", isSilentText(text));
    d.dirty = true;
    this._scheduleDraftPaint();
    if (!isSilentText(text)) this._convLooked(d.turnId);
    if (this._conv) this._convOnDraft(k, text);
  }

  // ``line``: not her daemon's, but what the server says in a conversation (``_lineSays``).
  _newDraft(k, turnId, line = false) {
    const el = document.createElement("div");
    el.className = "chat-bubble alice draft";
    el.setAttribute("part", "draft");
    el.setAttribute("aria-busy", "true");
    const body = document.createElement("div");
    body.className = "body";
    const ts = document.createElement("span");
    ts.className = "ts";
    el.appendChild(body);
    el.appendChild(ts);
    this._log.appendChild(el);
    el._draftTurn = turnId;
    const d = {el, body, key: k, text: "", dirty: false, turnId, since: Date.now(), line};
    this._drafts.set(k, d);
    this._afterAppend();
    return d;
  }

  // Turn ended / stream reconciled without a stored row for this draft:
  // keep the streamed text, drop the "typing" affordance.
  _interruptDraft(k) {
    const d = this._drafts.get(k);
    if (!d || d.interrupted) return;
    if (!d.text) { this._dropDraft(k); return; }  // nothing to keep
    d.interrupted = true;
    const t = this._told && this._told.get(k);
    if (t) this._told.write(t, d.text, true);
    d.el.classList.add("interrupted");
    d.el.removeAttribute("aria-busy");
  }

  _scheduleDraftPaint() {
    if (this._draftRaf) return;
    this._draftRaf = requestAnimationFrame(() => {
      this._draftRaf = 0;
      // Decide stickiness before the repaint grows the log.
      const stick = this._stickToBottom || isNearBottom(this._log, STICK_THRESHOLD_PX);
      for (const d of this._drafts.values()) {
        if (!d.dirty || d.line) continue;
        d.dirty = false;
        const t = this._told && this._told.get(d.key);
        if (t) { this._told.write(t, d.text); this._drawSaid(t); continue; }
        if (this._holdBack(d.el, d.text, true)) continue;
        keepSelection(this._shadow, () => {
          d.body.innerHTML = renderBody(d.text, this._marked);
          fixLinks(d.body, this.linkFixer);
        }, d.body);
      }
      if (stick) this._log.scrollTop = this._log.scrollHeight;
      this._updateJump();
    });
  }

  _dropDraft(k) {
    const d = this._drafts.get(k);
    if (!d) return;
    this._drafts.delete(k);
    d.el.remove();
  }

  // ── thinking + tool-call block ──
  _onTraceStep(p) {
    const tid = String(p.turn_id || "");
    if (!tid || !p.step) return;
    let t = this._traces.get(tid);
    if (!t) {
      t = this._upsertTrace({id: "trace:" + tid, variant: "trace", turn_id: tid, steps: [],
        ...(p.after_at ? {after_at: String(p.after_at)} : {})}, {live: true});
      if (!t) return;
    }
    t.row.steps = mergeTraceStep(t.row.steps, p.step);
    t.live = true;
    this._placeLiveTrace(t, tid);
    this._markTrace(tid);
  }

  // A live block follows the turn's newest activity: right above its open
  // draft, else at the bottom of the log. Anchoring it above the turn's
  // FIRST reply buried it on long multi-reply turns (Alice replies, Jason
  // steers, she keeps working — the block sat screens above).
  _placeLiveTrace(t, tid) {
    if (!t || !t.el || !this._log) return;
    const put = (next) => keepSelection(this._shadow, () => this._log.insertBefore(t.el, next));
    const draft = Array.from(this._log.children).find(c => c !== t.el && c._draftTurn === tid);
    if (draft) {
      if (t.el.nextSibling !== draft) put(draft);
    } else if (this._log.lastChild !== t.el) {
      put(null);
    }
  }

  _placeLiveTraces() {
    for (const [tid, t] of this._traces) if (t.live) this._placeLiveTrace(t, tid);
  }

  _upsertTrace(row, {prepend = false, live = null} = {}) {
    const tid = String(row.turn_id || "");
    if (!tid || !this._log) return null;
    let t = this._traces.get(tid);
    const steps = Array.isArray(row.steps) ? row.steps.slice() : null;
    if (!t) {
      t = {row: {...row, steps: steps || []}, live: !!live, ...this._makeTraceElement(tid)};
      this._traces.set(tid, t);
      if (prepend) {
        this._log.insertBefore(t.el, this._log.firstChild);
      } else {
        // Sits above the turn's reply (or its streaming draft). Status-site
        // rows carry no turn_id: there the block goes right below the
        // message the turn answered (``after_at``).
        const kids = Array.from(this._log.children);
        const anchor = kids.find(
          c => c !== t.el && ((c._row && String(c._row.turn_id || "") === tid) || c._draftTurn === tid));
        const after = !anchor && row.after_at ? kids.find(
          c => c._row && c._row.from === "jason" && c._row.at === row.after_at) : null;
        if (anchor) this._log.insertBefore(t.el, anchor);
        else if (after && after.nextSibling) this._log.insertBefore(t.el, after.nextSibling);
        else { this._log.appendChild(t.el); this._afterAppend({count: false}); }
      }
    } else if (steps) {
      // A stored row supersedes live state; an older history poll that
      // knows fewer steps never shrinks a block mid-turn.
      if (!t.live || live === false || steps.length >= t.row.steps.length) {
        t.row = {...t.row, ...row, steps};
      }
    }
    if (live !== null) t.live = live;
    this._markTrace(tid);
    return t;
  }

  _endTrace(tid) {
    const t = this._traces.get(tid);
    if (!t || !t.live) return;
    t.live = false;
    this._markTrace(tid);
  }

  _makeTraceElement(tid) {
    const el = document.createElement("div");
    el.className = "trace";
    el.setAttribute("part", "trace");
    el.dataset.turn = tid;
    const det = document.createElement("details");
    const sum = document.createElement("summary");
    const icon = document.createElement("span");
    icon.className = "trace-icon";
    icon.setAttribute("aria-hidden", "true");
    icon.innerHTML = TRACE_ICON_SVG;
    const label = document.createElement("span");
    label.className = "trace-sum";
    const chev = document.createElement("span");
    chev.className = "trace-chev";
    chev.setAttribute("aria-hidden", "true");
    chev.textContent = "›";
    sum.append(icon, label, chev);
    const body = document.createElement("div");
    body.className = "trace-steps";
    det.append(sum, body);
    el.appendChild(det);
    det.open = this._openTraces.has(tid);
    det.addEventListener("toggle", () => {
      if (det.open) this._openTraces.add(tid); else this._openTraces.delete(tid);
      saveOpenTraces(globalThis.localStorage, this._openTraces);
      if (det.open) this._markTrace(tid);
    });
    return {el, det, label, body};
  }

  _markTrace(tid) {
    this._traceDirty.add(tid);
    if (!this._traceRaf) {
      this._traceRaf = requestAnimationFrame(() => {
        this._traceRaf = 0;
        const stick = this._stickToBottom || isNearBottom(this._log, STICK_THRESHOLD_PX);
        for (const id of this._traceDirty) {
          const t = this._traces.get(id);
          if (t) this._paintTrace(t);
        }
        this._traceDirty.clear();
        if (stick) this._log.scrollTop = this._log.scrollHeight;
        this._updateJump();
      });
    }
    this._syncTraceTick();
  }

  _syncTraceTick() {
    const anyLive = Array.from(this._traces.values()).some(t => t.live);
    if (anyLive && !this._traceTick) {
      this._traceTick = setInterval(() => {
        const nowSec = Date.now() / 1000;
        for (const t of this._traces.values()) {
          if (t.live) t.label.textContent = traceSummary(t.row, {nowSec, live: true});
        }
      }, 1000);
    } else if (!anyLive && this._traceTick) {
      clearInterval(this._traceTick);
      this._traceTick = 0;
    }
  }

  _paintTrace(t) {
    const nowSec = Date.now() / 1000;
    t.el.classList.toggle("live", t.live);
    t.label.textContent = traceSummary(t.row, {nowSec, live: t.live});
    t.det.setAttribute("aria-busy", t.live ? "true" : "false");
    if (!t.det.open) { t.body.replaceChildren(); return; }  // built lazily
    const prevScroll = t.body.scrollTop;
    const frag = document.createDocumentFragment();
    for (const step of t.row.steps || []) frag.appendChild(this._traceStepElement(step, nowSec));
    if (!(t.row.steps || []).length) {
      const e = document.createElement("div");
      e.className = "trace-empty";
      e.textContent = "No steps yet.";
      frag.appendChild(e);
    }
    keepSelection(this._shadow, () => t.body.replaceChildren(frag), t.body);
    t.body.scrollTop = prevScroll;
  }

  _traceStepElement(step, nowSec) {
    const el = document.createElement("div");
    const kind = step.kind === "tool" ? "tool" : "thinking";
    el.className = `trace-step ${kind} st-${String(step.state || "done").replace(/[^a-z]/g, "")}`;
    const head = document.createElement("div");
    head.className = "trace-step-head";
    const icon = document.createElement("span");
    icon.setAttribute("aria-hidden", "true");
    icon.textContent = kind === "tool" ? "▸" : "∴";
    const {title, meta} = traceStepMeta(step, {nowSec});
    const name = document.createElement("span");
    name.className = "trace-step-name";
    name.textContent = title;
    const m = document.createElement("span");
    m.className = "trace-step-meta";
    m.textContent = meta;
    head.append(icon, name, m);
    el.appendChild(head);
    const block = (label, text) => {
      if (label) {
        const k = document.createElement("div");
        k.className = "trace-k";
        k.textContent = label;
        el.appendChild(k);
      }
      const pre = document.createElement("pre");
      pre.textContent = text;
      el.appendChild(pre);
    };
    if (kind === "thinking") {
      if (step.text) block("", String(step.text));
      else {
        const e = document.createElement("div");
        e.className = "trace-empty";
        e.textContent = step.state === "running" ? "thinking…" : "(no visible reasoning)";
        el.appendChild(e);
      }
    } else {
      if (step.input) block("input", String(step.input));
      if (step.result) block(step.state === "error" ? "error" : "result", String(step.result));
    }
    return el;
  }

  _makeRowElement(row) {
    if (row.variant === "working-group") {
      const el = document.createElement("div");
      el.className = "working-group";
      const steps = Array.isArray(row.steps) ? row.steps : [];
      el.innerHTML = `
        <details>
          <summary>${steps.length} tool-call step(s) · ${_esc(fmtWhen(row.at))}</summary>
          <div class="steps"></div>
        </details>`;
      const box = el.querySelector(".steps");
      steps.forEach(s => {
        const d = document.createElement("div");
        d.className = "step";
        d.textContent = s.summary || s.text || JSON.stringify(s);
        box.appendChild(d);
      });
      return el;
    }
    const el = document.createElement("div");
    el.className = `chat-bubble ${row.from}`;
    if (row.error) el.classList.add("error");
    if (row.partial) el.classList.add("partial");
    if (row.from === "alice" && isSilentText(row.text) && !(row.attachments || []).length) el.classList.add("silent");
    const body = document.createElement("div");
    body.className = "body";
    const tm = parseTableMessage(row.text);
    const cm = tm ? null : parseFiresideMessage(row.text);
    if (tm) {             // table mode: the transcript window, compact and collapsible
      el.classList.add("table");
      body.replaceChildren(this._tableMsgEl(tm));
    } else if (cm) {      // fireside mode: same compact block, never the framing
      el.classList.add("table", "fireside");
      body.replaceChildren(this._tableMsgEl(cm, `Fireside · ${cm.label}`));
    } else {
      const draw = () => {
        body.innerHTML = renderBody(row.text, this._marked);
        fixLinks(body, this.linkFixer);
      };
      draw();
      if (this._drawnRaw) this._drawnRaw.push(draw);
    }
    const ts = document.createElement("span");
    ts.className = "ts";
    const when = fmtWhen(row.at);
    if (when) {
      const timeEl = document.createElement("time");
      timeEl.dateTime = typeof row.at === "string" ? row.at : "";
      timeEl.textContent = when;
      ts.appendChild(timeEl);
    }
    if (row.input === "voice") {
      el.classList.add("voice");
      const vt = document.createElement("span");
      vt.className = "voice-tag";
      vt.setAttribute("part", "voice-tag");
      const from = String(row.from || "");
      const lab = speakerLabel(row.speaker, row.voice_mode === "call" ? from.charAt(0).toUpperCase() + from.slice(1) : "");
      vt.textContent = lab.text + (row.speaker_confirmed ? " ✓" : "");
      if (lab.kind) vt.dataset.speaker = lab.kind;
      if (row.voice_clip && this._voiceUrl) {
        // "Who said this?": one tap from the console session confirms it.
        vt.classList.add("who-btn");
        vt.setAttribute("role", "button");
        vt.tabIndex = 0;
        vt.title = "Who said this?";
        const open = (e) => { e.preventDefault(); e.stopPropagation(); this._openWhoSheet(row, el); };
        vt.addEventListener("click", open);
        vt.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") open(e); });
        vt.addEventListener("pointerdown", (e) => e.stopPropagation());
        vt.addEventListener("contextmenu", (e) => e.stopPropagation());
      }
      if (lab.kind === "unknown") el.classList.add("voice-unrecognized");
      ts.appendChild(vt);
    }
    if (row.queued && row.from === "jason") {
      el.classList.add("queued");
      const qt = document.createElement("span");
      qt.className = "queued-tag";
      qt.setAttribute("part", "queued-tag");
      qt.setAttribute("role", "status");
      qt.title = "Alice will read this after her current step";
      qt.innerHTML = '<span class="queued-icon" aria-hidden="true">⏳</span>'
        + '<span class="queued-text"></span>';
      ts.appendChild(qt);
    } else if (this._sendNowState && row.from === "jason") {
      this._sendNowState.delete(chatRowKey(row));   // delivered: done
    }
    if (row.private) {
      // From a private call. The words are here because this is the login of the one whose call it was.
      el.classList.add("private");
      const pt = document.createElement("span");
      pt.className = "private-tag";
      pt.setAttribute("part", "private-tag");
      pt.textContent = row.private_call ? "🔒 only you see this" : "🔒 private";
      pt.title = row.private_call
        ? "Said while the call was private. The words are kept for you and shown to nobody else."
        : "Said while the call was private. The words aren't kept, or can't be read right now.";
      ts.appendChild(pt);
    }
    if (row.edited_at) {
      const ed = document.createElement("span");
      ed.className = "edited";
      ed.textContent = "edited";
      ts.appendChild(ed);
    }
    const ab = this._aboutRefEl(row);
    if (ab) el.appendChild(ab);
    const rq = this._replyQuoteEl(row);
    if (rq) el.appendChild(rq);
    el.appendChild(body);
    el.appendChild(ts);
    if (row.from === "alice" && rowIsActionable(row)) {
      const add = document.createElement("button");
      add.type = "button";
      add.className = "react-add";
      add.setAttribute("part", "react-add");
      add.setAttribute("aria-label", "React to this message");
      add.title = "React";
      add.innerHTML = REACT_SVG;
      add.addEventListener("pointerdown", (e) => e.stopPropagation());
      add.addEventListener("click", () => this._openMenu(el, {reactOnly: true}));
      ts.appendChild(add);
    }
    this._paintReactions(el, row);
    if (row.queued && row.from === "jason") {
      const qa = this._queuedActionsEl(row, el);
      if (qa) el.appendChild(qa);
      this._paintSendNow(el, row);
    }
    if (rowIsActionable(row) || this._canRead(row) || this._canReply(row) || this._canCopy(row)) {
      el.classList.add("actionable");
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "msg-actions-btn";
      btn.setAttribute("part", "msg-actions-btn");
      btn.setAttribute("aria-label", "Message actions");
      btn.textContent = "⋯";
      el.appendChild(btn);
    }
    // Attachment strip — images render as inline thumbnails, non-images
    // as a chip with filename + size. ``row.attachments`` is the single
    // source of truth for both live-echo and history-loaded rows: the
    // server's ``url`` field is a session-gated backend path (e.g.
    // ``/api/chat/attachments/<...>``), so thumbnails survive a hard
    // refresh instead of depending on in-memory data URIs. The optional
    // ``_localAttachments`` on the live echo carries blob URLs so the
    // user sees an immediate preview; those get replaced by history-
    // sourced rows on the first ``/api/chat`` poll after send.
    this._appendAttachments(el, ts, row);
    return el;
  }

  // Render image + chip entries for every attachment on ``row``. Called
  // from ``_makeRowElement`` — split out so the live-send path and the
  // history-load path share the same renderer.
  _appendAttachments(el, before, row) {
    const atts = Array.isArray(row && row.attachments) ? row.attachments : [];
    if (!atts.length) return;
    const strip = document.createElement("div");
    strip.className = "bubble-attachments";
    strip.setAttribute("part", "bubble-attachments");
    let rendered = 0;
    for (const a of atts) {
      if (!a || typeof a !== "object") continue;
      const href = a.url || a.previewUrl || "";
      const name = a.name || "attachment";
      const ctype = String(a.content_type || a.type || "").toLowerCase();
      const isImage = ctype.startsWith("image/")
        || (!ctype && _looksLikeImageName(name));
      const item = document.createElement("div");
      item.setAttribute("part", "attachment-item");
      if (href && isAudioAttachment({name, content_type: ctype})) {
        item.className = "att-item att-audio";
        const tile = this._audioTile(a, href, name);
        const rowEl = document.createElement("div");
        rowEl.className = "att-row";
        rowEl.appendChild(tile.querySelector(".audio-caption"));
        rowEl.appendChild(this._downloadButton(a, href, name));
        tile.appendChild(rowEl);
        item.appendChild(tile);
        strip.appendChild(item);
        rendered += 1;
        continue;
      }
      if (href && isVideoAttachment({name, content_type: ctype})) {
        item.className = "att-item att-video";
        const tile = this._videoTile(a, href, name);
        // Inline player; caption + ⤢ open the full-screen viewer, where
        // Download / Share live (no download button in the bubble).
        const rowEl = document.createElement("div");
        rowEl.className = "att-row";
        const cap = tile.querySelector(".video-caption");
        rowEl.appendChild(cap);
        const full = document.createElement("button");
        full.type = "button";
        full.className = "att-full";
        full.setAttribute("part", "attachment-fullscreen");
        full.setAttribute("aria-label", "Open " + name + " full screen");
        full.title = "Full screen";
        full.textContent = "⤢";
        rowEl.appendChild(full);
        tile.appendChild(rowEl);
        item.appendChild(tile);
        item._acMedia = this._mediaItem("video", a, href, name);
        for (const el of [cap, full]) {
          el.addEventListener("click", (e) => {
            if (e.defaultPrevented || e.button || e.metaKey || e.ctrlKey || e.shiftKey) return;
            e.preventDefault();
            this._openViewer(item);
          });
        }
        strip.appendChild(item);
        rendered += 1;
        continue;
      }
      if (isImage && href) {
        // Tap → full-screen viewer, the bubble's only action: Download /
        // Share live in the viewer (a download button here is what stranded
        // the home-screen app on iOS's file viewer). Real href kept for
        // middle-click / open-in-new-tab.
        item.className = "att-item att-image";
        const anchor = document.createElement("a");
        if (_isTouchScreen()) {
          // No href on touch: long-press on a linked image gets iOS's link
          // menu; on a bare <img> it gets Save to Photos / Copy / Share.
          anchor.setAttribute("role", "button");
          anchor.tabIndex = 0;
        } else {
          anchor.href = href;
          anchor.target = "_blank";
          anchor.rel = "noopener noreferrer";
        }
        anchor.className = "attachment-link";
        // Long-press on the picture is the OS's (save it), not the bubble menu.
        anchor.addEventListener("pointerdown", (e) => e.stopPropagation());
        anchor.addEventListener("contextmenu", (e) => e.stopPropagation());
        anchor.addEventListener("keydown", (e) => {
          if (!anchor.hasAttribute("href") && (e.key === "Enter" || e.key === " ")) {
            e.preventDefault();
            this._openViewer(item);
          }
        });
        anchor.setAttribute("aria-label", "Open " + name + " full size");
        anchor.addEventListener("click", (e) => {
          if (e.defaultPrevented || e.button || e.metaKey || e.ctrlKey || e.shiftKey) return;
          e.preventDefault();
          this._openViewer(item);
        });
        const img = document.createElement("img");
        img.className = "attachment";
        img.loading = "lazy";
        img.src = href;
        img.alt = name;
        anchor.appendChild(img);
        item.appendChild(anchor);
        item._acMedia = this._mediaItem("image", a, href, name);
        strip.appendChild(item);
        rendered += 1;
        continue;
      }
      item.className = "att-item att-file";
      const chip = document.createElement(href ? "a" : "span");
      chip.className = "attachment-chip bubble-attachment-chip";
      if (href) {
        chip.href = href;
        chip.target = "_blank";
        chip.rel = "noopener noreferrer";
      }
      const sizeKb = Number.isFinite(a.bytes) && a.bytes > 0
        ? " · " + formatBytes(a.bytes)
        : "";
      chip.textContent = (isVideoAttachment({name, content_type: ctype}) ? "🎬 " : "📎 ")
        + name + sizeKb;
      item.appendChild(chip);
      if (href) item.appendChild(this._downloadButton(a, href, name));
      strip.appendChild(item);
      rendered += 1;
    }
    if (rendered) el.insertBefore(strip, before);
  }

  // Explicit download button: a plain same-origin link (no target) to the
  // ``Content-Disposition: attachment`` URL, so iOS Safari and the
  // home-screen app offer Download / Save to Files under the original
  // filename. ``download`` names blob: previews too.
  _downloadButton(a, href, name) {
    const dl = document.createElement("a");
    dl.className = "att-dl";
    dl.setAttribute("part", "attachment-download");
    dl.href = attachmentDownloadHref(a, href);
    dl.setAttribute("download", name);
    dl.setAttribute("aria-label", "Download " + name);
    dl.title = "Download " + name;
    dl.innerHTML = '<span class="dl-icon" aria-hidden="true"></span><span class="dl-label">Download</span>';
    // Phones: native share sheet (Save to Files / Save Image) instead of the
    // "open with" sheet the attachment URL lands on (lightbox.js).
    wireShareSave(dl, () => ({src: href, name, bytes: a && a.bytes}));
    return dl;
  }

  _mediaItem(kind, a, href, name) {
    return {kind, src: href, name, downloadHref: attachmentDownloadHref(a, href),
            poster: (a && a.poster_url) || ""};
  }

  // Gallery = every image / video attachment in the conversation, in order,
  // starting at the tapped one.
  _openViewer(itemEl) {
    const els = [...this._shadow.querySelectorAll(".chat-bubble .att-item")].filter((el) => el._acMedia);
    const idx = Math.max(0, els.indexOf(itemEl));
    this._viewer.open(els.map((el) => el._acMedia), idx, {returnFocus: this._shadow.activeElement || null});
  }

  // Inline player for an audio attachment (wav/mp3/m4a/ogg). The src is
  // the same session-gated URL as every attachment (cookie rides along,
  // same origin), and both backends answer Range with 206, which iOS
  // Safari's <audio> requires. A format the browser can't decode (Ogg on
  // older iOS) says so and leaves the Download button.
  _audioTile(a, href, name) {
    const box = document.createElement("div");
    box.className = "attachment-audio";
    box.setAttribute("part", "attachment-audio");
    const au = document.createElement("audio");
    au.controls = true;
    au.preload = "metadata";
    au.src = href;
    au.setAttribute("aria-label", name);
    // One clip at a time: starting one pauses any other in this chat.
    au.addEventListener("play", () => {
      for (const other of this._shadow.querySelectorAll(".attachment-audio audio")) {
        if (other !== au && !other.paused) other.pause();
      }
    });
    au.addEventListener("error", () => {
      if (box.querySelector(".audio-unplayable")) return;
      const note = document.createElement("span");
      note.className = "audio-unplayable";
      note.textContent = "Can't play this format here — use Download.";
      box.insertBefore(note, au.nextSibling);
    });
    box.appendChild(au);
    const cap = document.createElement("a");
    cap.className = "audio-caption";
    cap.href = href;
    cap.target = "_blank";
    cap.rel = "noopener noreferrer";
    const bits = ["🎵 " + name];
    const dur = a.audio && a.audio.duration_s;
    if (dur) bits.push(_fmtDuration(dur));
    if (Number.isFinite(a.bytes) && a.bytes > 0) bits.push(formatBytes(a.bytes));
    cap.textContent = bits.join(" · ");
    box.appendChild(cap);
    return box;
  }

  // Inline player for a video attachment. ``poster_url`` is the first
  // frame the server extracted; without one (optimistic blob echo,
  // ffmpeg missing) ``#t=0.1`` makes iOS Safari paint a first frame
  // instead of a black box.
  _videoTile(a, href, name) {
    const box = document.createElement("div");
    box.className = "attachment-video";
    box.setAttribute("part", "attachment-video");
    const v = document.createElement("video");
    v.controls = true;
    v.playsInline = true;
    v.setAttribute("playsinline", "");
    v.preload = "metadata";
    if (a.poster_url) v.poster = a.poster_url;
    v.src = (a.poster_url || href.includes("#")) ? href : href + "#t=0.1";
    v.setAttribute("aria-label", name);
    box.appendChild(v);
    const cap = document.createElement("a");
    cap.className = "video-caption";
    cap.href = href;
    cap.target = "_blank";
    cap.rel = "noopener noreferrer";
    const meta = a.video && !a.video.error ? a.video : null;
    const bits = ["🎬 " + name];
    if (meta && meta.duration_s) bits.push(_fmtDuration(meta.duration_s));
    if (Number.isFinite(a.bytes) && a.bytes > 0) bits.push(formatBytes(a.bytes));
    cap.textContent = bits.join(" · ");
    box.appendChild(cap);
    return box;
  }

  // ── send path ──
  async _onSubmit(e) {
    e.preventDefault();
    if (this._edit) { await this._submitEdit(); return; }
    const text = this._textarea.value.trim();
    if (!text && !this._attachments.length) return;
    this._textarea.value = "";
    const files = this._attachments.slice();
    this._attachments = [];
    if (this._fileInput) this._fileInput.value = "";
    this._renderAttachments();
    this._voiceSentAt = 0;  // typing ends voice conversation mode
    if (this._conv) this._convStop("typed");
    await this._doSend(text, {files});
  }

  // ``input: "voice"`` marks a transcribed (push-to-talk / conversation)
  // message: stored on the row and passed to Alice, so Speaking knows it
  // may be misheard. ``voiceMode`` ("conversation" | "table" | "fireside")
  // marks an open-mic send; Speaking answers those with less thinking.
  async _doSend(text, {files = [], replyTo = null, reply = undefined, about = undefined, clientId: retryId = null,
                       input = "", voiceToken = null, voiceTokens = null, speaker = null, voiceMode = "", spokenOver = null} = {}) {
    // Sending from scrolled-up history brings you to the conversation.
    if (!this._stickToBottom) this.jumpToLatest({smooth: false});
    // optimistic echo — include a blob-URL preview per attachment so the
    // user sees the thumbnail immediately. These blob URLs are gone on
    // reload (they're per-document), but a fresh history fetch will
    // supply server-rendered rows with ``url`` set to the session-gated
    // backend route, which is the source of truth after a refresh.
    const now = Math.floor(Date.now() / 1000);
    const liveAtts = files.map(f => {
      try {
        return {
          name: f.name || "attachment",
          content_type: f.type || "",
          bytes: f.size || 0,
          url: URL.createObjectURL(f),
        };
      } catch {
        return {name: f.name || "attachment", bytes: f.size || 0};
      }
    });
    // ``client_id`` travels with the POST; backends persist it on the
    // row so the echo and the stored row share one identity (see
    // chatRowKey / matchPendingEcho).
    const clientId = retryId || newClientId();
    // A pending Reply goes with the next send, typed or spoken.
    if (reply === undefined) reply = this._takeReply();
    if (reply && !replyTo) replyTo = reply.at;
    // A pending "About: <todo>" chip goes with the next send the same way.
    if (about === undefined) about = this._takeAbout();
    this._renderRow({
      from: "jason", text, at: now,
      attachments: liveAtts,
      id: "local:" + clientId,
      client_id: clientId,
      ...(input ? {input} : {}),
      ...(reply ? {reply_to: reply.at, reply_quote: reply.quote, reply_label: reply.label} : {}),
      ...(about ? {about} : {}),
      ...(speaker ? {speaker} : {}),
      _pending: true,
    });
    this.setWorking(true);
    this._sending = (this._sending || 0) + 1;
    this._emit("alice-chat-send", {text, files, replyTo});

    // start-time BEFORE the POST so the polling check compares against
    // a stamp that pre-dates any inline reply row. (podman-exec backends
    // block the POST until the reply row writes — if start were captured
    // AFTER the await, ``latest.at >= start`` would never succeed.)
    const start = Math.floor(Date.now() / 1000);

    // POST shape depends on whether there's any attachment:
    //   - Attachments present → multipart/form-data with ``text`` field +
    //     repeated ``attachments`` file parts. That's the shape every
    //     ``alice-chat``-fronting backend (status-site via alice-console,
    //     podman-exec mode) already parses; sending files as a JSON
    //     base64 array would silently drop them on the backends we ship.
    //   - No attachments → unchanged JSON body, matching the original
    //     plain-text send path.
    let fetchInit;
    let formData = null;
    if (files.length) {
      const fd = new FormData();
      fd.append("text", text || "");
      if (replyTo) fd.append("reply_to", replyTo);
      if (reply) { fd.append("reply_quote", reply.quote); fd.append("reply_label", reply.label); }
      if (about) fd.append("about", JSON.stringify(about));
      fd.append("channel", this._channel);
      fd.append("client_id", clientId);
      if (input) fd.append("input", input);
      if (voiceToken) fd.append("voice_token", voiceToken);
      if (voiceMode) fd.append("voice_mode", voiceMode);
      if (voiceTokens && voiceTokens.length) fd.append("voice_tokens", JSON.stringify(voiceTokens));
      files.forEach((f, i) => {
        fd.append("attachments", f, attachmentName(f, i));
      });
      formData = fd;
    } else {
      const body = {text, files: [], channel: this._channel, client_id: clientId};
      if (replyTo) body.reply_to = replyTo;
      if (reply) { body.reply_quote = reply.quote; body.reply_label = reply.label; }
      if (about) body.about = about;
      if (input) body.input = input;
      if (voiceToken) body.voice_token = voiceToken;
      if (voiceMode) body.voice_mode = voiceMode;
      if (spokenOver && (spokenOver.before.length || spokenOver.heard != null)) body.spoken_over = spokenOver;
      if (voiceTokens && voiceTokens.length) body.voice_tokens = voiceTokens;
      fetchInit = {
        method: "POST",
        credentials: "same-origin",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(body),
      };
    }

    let inlineReply = null;
    try {
      let data;
      if (formData) {
        // XHR, not fetch: fetch has no upload progress, and a phone video
        // can take a minute to go up.
        const res = await this._postWithProgress(this._endpoint, formData, clientId);
        if (!res.ok) {
          const err = new Error(sendErrorMessage(res.status, res.json));
          err.status = res.status;
          throw err;
        }
        data = res.json || {};
      } else {
        const r = await fetch(this._endpoint, fetchInit);
        if (!r.ok) {
          const body = await r.json().catch(() => null);
          const err = new Error(sendErrorMessage(r.status, body));
          err.status = r.status;
          throw err;
        }
        data = await r.json().catch(() => ({}));
      }
      // Backends that return the stored user row (podman-exec) confirm
      // the echo right away instead of waiting for the next poll.
      if (data && data.user && typeof data.user === "object") this._renderRow(data.user);
      if (data && data.reply) inlineReply = data.reply;
    } catch (e) {
      // A dropped connection (iOS Safari "Load failed", flaky Wi-Fi) or a
      // gateway error says nothing about whether the message landed.
      // Ask the server before showing a failure.
      // A lapsed sign-in looks like a dropped connection (the Access
      // redirect dies as a bare "Load failed"): probe first, so it says
      // "signed out" and keeps the text instead of failing quietly.
      const signedOut = mayBeAuthFailure(e) && (await this._authCheck({force: true})) === "signed-out";
      const ambiguous = !signedOut && (!e.status || e.status >= 500);
      const landed = ambiguous ? await this._sendLanded(clientId) : false;
      this._clearProgress(clientId);
      if (signedOut) {
        this._stashUnsent(text);
        if (this._putBackText(text)) this._showComposerError("Signed out — your message is still in the box. Sign in, then tap Send.");
        e = Object.assign(new Error("signed out"), {status: 401});
      }
      if (!landed) {
        // Restore pending attachments so the user can retry — matches
        // the clear-on-dispatch (not clear-on-success) UX contract.
        if (files.length) {
          this._attachments = files.slice();
          this._renderAttachments();
        }
        if (e.status === 413 || e.status === 415) this._showComposerError(e.message);
        this._sending = Math.max(0, this._sending - 1);
        this._markSendFailed(clientId, {text, files, replyTo, reply, about, input}, e);
        this.setWorking(false);
        this._emit("alice-chat-error", {phase: "send", error: String(e)});
        return;
      }
    }

    this._clearProgress(clientId);
    this._sending = Math.max(0, this._sending - 1);
    // It went: a copy parked for the sign-in round trip is spent.
    try {
      const key = unsentKey(this._channel);
      const parked = JSON.parse(globalThis.localStorage?.getItem(key) || "null");
      if (parked && parked.text === text) globalThis.localStorage.removeItem(key);
    } catch {}
    if (this._authLost) this._setSignedOut(false);

    // If the backend returned an inline reply (podman-exec mode), render
    // it now and clear the indicator — no polling needed.
    if (inlineReply) {
      this._renderRow(inlineReply);
      this.setWorking(false);
      return;
    }

    // Otherwise poll /history until an alice row newer than ``start``
    // arrives (SSE will usually beat this). No deadline: Alice's turns can
    // run for many minutes; the loop ends when the reply lands or the
    // backend reports the turn over (working off), backing off to 5 s.
    let delay = 1500;
    const tick = async () => {
      if (!this._working || !this.isConnected) return;
      try {
        const r = await fetch(this._historyUrl, {credentials: "same-origin"});
        if (r.ok) {
          const data = await r.json();
          const rows = data.messages || data.rows || [];
          rows.forEach(m => this._renderRow(m));
          const found = rows.slice().reverse().find(m => {
            const nr = normalizeRow(m);
            return nr.from === "alice" && parseAt(nr.at) >= start;
          });
          if (found) { if (!this._turnLive) this.setWorking(false); return; }
        }
      } catch {}
      delay = Math.min(5000, delay * 1.5);
      setTimeout(tick, delay);
    };
    setTimeout(tick, delay);
  }

  // multipart POST via XHR with an in-bubble progress bar. Resolves
  // ``{ok, status, json}``; rejects (no ``status``) on a network error.
  _postWithProgress(url, formData, clientId) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open("POST", url, true);
      xhr.withCredentials = true;
      const bar = this._progressBar(clientId);
      if (bar) {
        xhr.upload.addEventListener("progress", (ev) => {
          if (ev.lengthComputable) bar.update(ev.loaded, ev.total);
        });
        xhr.upload.addEventListener("load", () => bar.update(1, 1));
      }
      xhr.onload = () => {
        let json = null;
        try { json = JSON.parse(xhr.responseText || "null"); } catch {}
        resolve({ok: xhr.status >= 200 && xhr.status < 300, status: xhr.status, json});
      };
      xhr.onerror = () => reject(new Error("Load failed"));
      xhr.onabort = () => reject(new Error("Upload aborted"));
      xhr.ontimeout = () => reject(new Error("Upload timed out"));
      xhr.send(formData);
    });
  }

  _progressBar(clientId) {
    const el = this._rendered.get("cid:" + clientId);
    if (!el) return null;
    el.querySelector(".upload-progress")?.remove();
    const box = document.createElement("div");
    box.className = "upload-progress";
    box.setAttribute("part", "upload-progress");
    box.setAttribute("role", "progressbar");
    box.setAttribute("aria-valuemin", "0");
    box.setAttribute("aria-valuemax", "100");
    const label = document.createElement("span");
    label.textContent = "Uploading…";
    const bar = document.createElement("div");
    bar.className = "bar";
    const fill = document.createElement("span");
    bar.appendChild(fill);
    box.append(bar, label);
    el.insertBefore(box, el.querySelector(".ts"));
    (this._progress ||= new Map()).set(clientId, box);
    this._repin();
    return {
      update: (loaded, total) => {
        const pct = total ? Math.min(100, Math.round((loaded / total) * 100)) : 0;
        fill.style.width = pct + "%";
        box.setAttribute("aria-valuenow", String(pct));
        box.classList.toggle("processing", !!total && loaded >= total);
        label.textContent = uploadProgressLabel(loaded, total);
      },
    };
  }

  _clearProgress(clientId) {
    // Remove the exact box we created: the bubble holding it may have
    // been swapped for the server row (or not) by the time we get here.
    this._progress?.get(clientId)?.remove();
    this._progress?.delete(clientId);
    this._rendered.get("cid:" + clientId)?.querySelector(".upload-progress")?.remove();
  }

  // True when the server's history holds our ``client_id`` — the POST
  // landed even though its response didn't make it back.
  async _sendLanded(clientId) {
    for (const waitMs of [0, 1200, 2500, 4000]) {
      if (waitMs) await new Promise(res => setTimeout(res, waitMs));
      try {
        const r = await fetch(this._historyUrl, {credentials: "same-origin"});
        if (!r.ok) continue;
        const data = await r.json();
        const rows = data.messages || data.rows || [];
        const hit = rows.find(m => m && m.client_id === clientId);
        if (hit) {
          rows.forEach(m => this._renderRow(m));
          return true;
        }
      } catch {}
    }
    return false;
  }

  _markSendFailed(clientId, {text, files, replyTo, reply = null, about = null, input = ""}, err) {
    const el = this._rendered.get("cid:" + clientId);
    if (!el) {
      this._renderRow({
        from: "alice",
        text: "[alice-chat] send failed: " + (err.message || err),
        at: Math.floor(Date.now() / 1000),
        _local: true,
      });
      return;
    }
    el.classList.add("failed");
    el.querySelector(".send-failed")?.remove();
    const bar = document.createElement("div");
    bar.className = "send-failed";
    bar.setAttribute("part", "send-failed");
    const msg = document.createElement("span");
    // Client errors say why (e.g. "clip.mov is over the 500 MB limit");
    // network / server failures keep the short label + retry.
    const why = err && err.status >= 400 && err.status < 500 ? String(err.message || "") : "";
    msg.textContent = why ? "Not sent — " + why : "Not sent";
    msg.title = String(err.message || err);
    const btn = document.createElement("button");
    btn.type = "button";
    btn.textContent = "Retry";
    btn.addEventListener("click", () => {
      // Same client_id: a backend that did get the first try dedupes it.
      this._pending = this._pending.filter(p => p.client_id !== clientId);
      this._rendered.delete("cid:" + clientId);
      el.remove();
      if (files.length) { this._attachments = []; this._renderAttachments(); }
      this._doSend(text, {files, replyTo, reply, about, clientId, input});
    });
    bar.appendChild(msg);
    bar.appendChild(btn);
    el.appendChild(bar);
  }

  setWorking(on, {since = null} = {}) {
    const was = this._working;
    this._working = !!on;
    if (this._conv && was !== this._working) this._convPaint();
    if (this._listen && was !== this._working) this._lsnPaint();
    this._working_el.hidden = !on;
    // Showing/hiding the bar resizes the log: stay pinned to the latest.
    if (was !== this._working) this._repin();
    if (on) {
      const s = Number(since);
      if (Number.isFinite(s) && s > 0) {
        // Server start time wins (survives a reload), unless it's ahead
        // of the local clock (skew) — never show negative elapsed time.
        this._workingSince = Math.min(s * 1000, Date.now());
      } else if (!was || !this._workingSince) {
        this._workingSince = Date.now();
      }
      if (!this._workTimer) this._workTimer = setInterval(() => this._paintWorking(), 1000);
    } else {
      this._workingSince = 0;
      this._activity = "";
      this._step = "";
      this._detail = "";
      this._lost = false;
      if (this._workTimer) { clearInterval(this._workTimer); this._workTimer = null; }
    }
    this._paintWorking();
  }

  // ── what Alice is doing right now ──
  _startActivity() {
    if (!this._actTimer) this._actTimer = setInterval(() => this._paintActivity(), 1000);
    this._paintActivity();
  }

  _onActivity(ev) {
    this._act = ev;
    this._actAt = Date.now();
    this._actErrAt = 0;
    this._actLostAt = 0;
    this._paintActivity();
  }

  _paintActivity() {
    const el = this._actEl;
    if (!el) return;
    const now = Date.now();
    const lost = activityLost({now, at: this._actAt, errAt: this._actErrAt});
    if (!lost) this._actLostAt = 0;
    else if (!this._actLostAt) this._actLostAt = now;
    const v = activityView(this._act, {
      now, at: this._actAt, lostFor: lost ? now - this._actLostAt : null,
      expected: this.hasAttribute("activity"),
    });
    const wasHidden = el.hidden;
    el.hidden = !v;
    if (v) {
      const open = el.classList.contains("open");
      el.dataset.state = v.state;
      const set = (sel, text) => {
        const n = el.querySelector(sel);
        if (n.textContent !== text) n.textContent = text;
        return n;
      };
      set(".activity-text", v.text);
      set(".activity-time", v.time);
      set(".activity-more", v.jobs.length
        ? v.jobs.length + (v.jobs.length === 1 ? " job " : " jobs ") + (open ? "▴" : "▾") : "")
        .hidden = !v.jobs.length;
      el.querySelector(".activity-line").setAttribute("aria-expanded", String(open));
      const ul = el.querySelector(".activity-jobs");
      ul.hidden = !(open && v.jobs.length);
      while (ul.children.length > v.jobs.length) ul.lastChild.remove();
      v.jobs.forEach((j, i) => {
        let li = ul.children[i];
        if (!li) {
          li = document.createElement("li");
          li.append(document.createElement("span"), document.createElement("span"));
          li.lastChild.className = "activity-time";
          ul.appendChild(li);
        }
        if (li.firstChild.textContent !== j.text) li.firstChild.textContent = j.text;
        if (li.lastChild.textContent !== j.time) li.lastChild.textContent = j.time;
      });
    }
    if (wasHidden !== el.hidden) this._repin();
  }

  _paintWorking() {
    if (!this._working_label) return;
    const elapsed = this._working && this._workingSince
      ? (Date.now() - this._workingSince) / 1000 : null;
    this._working_label.textContent = workingLabel({
      activity: this._activity, step: this._step, detail: this._detail, elapsed, lost: this._lost || this._connLost,
    });
    this._working_el.classList.toggle("lost", !!(this._lost || this._connLost));
  }

  // ── jump-to-latest ──
  _endJump() {
    this._jumping = false;
    clearTimeout(this._jumpTimer);
    this._jumpTimer = 0;
  }

  _updateJump() {
    const btn = this._jumpBtn;
    if (!btn || !this._log) return;
    const st = jumpButtonState({
      distance: distanceFromBottom(this._log),
      unread: this._unread,
      jumping: this._jumping,
    });
    btn.hidden = !st.visible;
    btn.classList.toggle("has-new", !!st.label);
    this._jumpLabel.textContent = st.label;
    btn.setAttribute("aria-label", st.label
      ? "Jump to latest messages (" + st.label + ")" : "Jump to latest messages");
  }

  // A new row / draft landed at the bottom: follow it when stuck,
  // otherwise count it on the jump button.
  _afterAppend({count = true} = {}) {
    const tl = this._listen && this._listen.box;
    if (tl && tl.parentNode === this._log && tl !== this._log.lastChild) this._log.appendChild(tl);
    if (this._stickToBottom) {
      this._log.scrollTop = this._log.scrollHeight;
    } else if (count) {
      this._unread += 1;
    }
    this._updateJump();
  }

  _repin() {
    if (this._stickToBottom && this._log) this._log.scrollTop = this._log.scrollHeight;
    this._updateJump();
  }

  _showComposerError(msg) {
    const el = this._composerErr;
    if (!el) return;
    this._status.textContent = msg;
    el.textContent = msg;
    el.hidden = !msg;
    clearTimeout(this._errTimer);
    if (msg) this._errTimer = setTimeout(() => { el.hidden = true; }, 8000);
  }

  // ── attachments ──
  _onFiles(ev) {
    const files = Array.from(ev.target.files || []);
    files.forEach(f => this._addAttachment(f));
    ev.target.value = "";
  }

  _onPaste(ev) {
    const files = imageFilesFromClipboard(ev.clipboardData);
    if (!files.length) return;
    // Don't stop the paste event — plain text pastes should still land.
    files.forEach(f => this._addAttachment(f));
  }

  _addAttachment(f) {
    const err = this._attachments.length >= this._maxFiles
      ? "At most " + this._maxFiles + " attachments."
      : validateAttachment(f, 0);
    if (err) {
      this._showComposerError(err);
      return;
    }
    if (f.size > MAX_PER_FILE) { // belt-and-braces; validate already checks
      this._showComposerError(f.name + " is too large");
      return;
    }
    this._showComposerError("");
    this._attachments.push(f);
    this._renderAttachments();
  }

  // While a voice mode runs and the composer is empty, Send hides (the
  // toolbar must never overlap on a 320 px phone); typing brings it back.
  _paintComposerTools() {
    const f = this._form;
    if (!f || !this._textarea) return;
    f.classList.toggle("voice-on", !!(this._conv || this._listen));
    f.classList.toggle("conv-on", !!this._conv);   // stop lives on the bar, not the toolbar
    this._log?.classList.toggle("voice-quiet",
      !!(this._conv || (this._listen && this._listen.kind !== "transcript")));
    f.classList.toggle("empty", !this._textarea.value.trim() && !(this._attachments || []).length);
    f.classList.toggle("typing", composerTyping({
      touch: this._touchUi(),
      // The box itself, or (already compact) anything left in the composer
      // — e.g. Send / the reply ✕ — so a tap there doesn't reflow it.
      focused: this._shadow.activeElement === this._textarea
        || (f.classList.contains("typing") && !!this._shadow.activeElement
            && f.contains(this._shadow.activeElement)),
      hasText: !!this._textarea.value.trim(),
      voiceActive: !!(this._conv || this._listen || this._rec),
    }));
  }

  _touchUi() {
    try {
      return !!(window.matchMedia && window.matchMedia("(hover: none) and (pointer: coarse)").matches);
    } catch { return false; }
  }

  _renderAttachments() {
    this._paintComposerTools();
    const box = this._attBox;
    box.innerHTML = "";
    if (!this._attachments.length) { box.hidden = true; return; }
    box.hidden = false;
    this._attachments.forEach((f, i) => {
      const chip = document.createElement("span");
      chip.className = "attachment-chip";
      const label = document.createElement("span");
      label.textContent = (isAudioAttachment(f) ? "🎵 " : isVideoAttachment(f) ? "🎬 " : "")
        + (f.name || "file") + " · " + formatBytes(f.size || 0);
      const rm = document.createElement("button");
      rm.type = "button";
      rm.setAttribute("aria-label", "Remove attachment");
      rm.textContent = "×";
      rm.addEventListener("click", () => {
        this._attachments.splice(i, 1);
        this._renderAttachments();
      });
      chip.appendChild(label);
      chip.appendChild(rm);
      box.appendChild(chip);
    });
  }

  // ── message actions: rewind / edit / delete ──
  // The message menu exists when there's anything in it: mutations
  // (mutate-url) and/or Read aloud (voice-url).
  // The menu is always available: Reply needs neither mutate-url nor voice-url.
  get _menuOn() { return true; }

  _canMutate(row) { return !!this._mutateUrl && rowIsActionable(row); }

  _canReply(row) {
    return !!row && !!row.at && !row._pending && row.variant !== "working-group"
      && (row.from === "jason" || row.from === "alice");
  }

  // The quote at the top of a reply bubble: who + snippet (from the row, or
  // looked up from the quoted message if it's on screen). Tap → jump to it.
  _replyQuoteEl(row) {
    if (!row || !row.reply_to) return null;
    let quote = row.reply_quote || "";
    let label = row.reply_label || "";
    if (!quote) {
      const orig = Array.from(this._rendered.values()).map(e => e._row)
        .find(r => r && String(r.at) === String(row.reply_to));
      if (!orig) return null;
      quote = replyPreview(orig, 140);
      label = `${orig.from === "jason" ? "Jason" : "Alice"}, ${fmtWhen(orig.at)}`;
    }
    const q = document.createElement("div");
    q.className = "reply-quote";
    q.setAttribute("part", "reply-quote");
    const b = document.createElement("b");
    b.textContent = "↩ " + (label.split(",")[0] || "Reply");
    q.append(b, document.createTextNode(` “${quote}”`));
    q.title = label;
    q.addEventListener("click", (e) => {
      e.stopPropagation();
      const target = Array.from(this._rendered.values()).find(e2 => e2._row && String(e2._row.at) === String(row.reply_to));
      if (target) {
        target.scrollIntoView({block: "center", behavior: "smooth"});
        target.classList.add("flash");
        setTimeout(() => target.classList.remove("flash"), 1200);
      }
    });
    return q;
  }

  // ── Reply ──
  // A quoted-reply strip above the input. The send carries ``reply_to`` (the
  // quoted message's ``at``), a short ``reply_quote`` and ``reply_label``
  // ("Alice, 9:48 PM"), so the bubble shows the quote and Speaking's turn
  // starts with (Replying to Alice, 9:48 PM: "…").
  _startReply(row) {
    if (!this._canReply(row)) return;
    const who = row.from === "jason" ? "You" : "Alice";
    this._replyTo = {at: String(row.at), quote: replyPreview(row, 140),
                     label: `${row.from === "jason" ? "Jason" : "Alice"}, ${fmtWhen(row.at)}`, who};
    const strip = this._shadow.querySelector(".reply-strip");
    const body = strip.querySelector(".reply-strip-body");
    body.textContent = "";
    const b = document.createElement("b");
    b.textContent = `↩ ${who} · ${fmtWhen(row.at)}`;
    body.append(b, document.createTextNode(` “${this._replyTo.quote}”`));
    strip.hidden = false;
    this._textarea.focus({preventScroll: true});
    this._emit("alice-chat-reply-start", {at: this._replyTo.at});
  }

  _clearReply() {
    this._replyTo = null;
    const strip = this._shadow.querySelector(".reply-strip");
    if (strip) strip.hidden = true;
  }

  // ── "Ask Alice about this todo" ──
  // The host page (alice-console Tasks) calls setAbout({kind, id, title}):
  // a removable "About: <title>" chip above the input; the next send (typed
  // or spoken) carries ``about: {kind, id, title}`` and the bubble shows it
  // as a chip. Tapping that chip fires ``alice-chat-about-open`` {kind, id}
  // so the host can jump back to the item.
  setAbout(item, {focus = true} = {}) {
    const a = this._aboutOf({about: item});
    if (!a) { this.clearAbout(); return; }
    this._about = a;
    const strip = this._shadow.querySelector(".about-strip");
    if (!strip) return;
    strip.querySelector(".about-chip-title").textContent = a.title;
    strip.querySelector(".about-chip").title = `${a.title} (${a.id})`;
    strip.hidden = false;
    if (!this._aboutWired) {
      this._aboutWired = true;
      strip.querySelector(".about-strip-x").addEventListener("click", () => this.clearAbout());
    }
    if (focus && this._textarea) this._textarea.focus({preventScroll: true});
    this._emit("alice-chat-about-set", {...a});
  }

  clearAbout() {
    const had = !!this._about;
    this._about = null;
    const strip = this._shadow.querySelector(".about-strip");
    if (strip) strip.hidden = true;
    if (had) this._emit("alice-chat-about-cleared", {});
  }

  get about() { return this._about ? {...this._about} : null; }

  _takeAbout() {
    const a = this._about || null;
    if (a) { this._about = null; const st = this._shadow.querySelector(".about-strip"); if (st) st.hidden = true; }
    return a;
  }

  _aboutRefEl(row) {
    const a = this._aboutOf(row);
    if (!a || row.from === "alice") return null;
    const b = document.createElement("button");
    b.type = "button";
    b.className = "about-ref";
    b.setAttribute("part", "about-ref");
    b.title = `Open ${a.title} (${a.id})`;
    b.dataset.kind = a.kind;
    b.dataset.id = a.id;
    const icon = Object.assign(document.createElement("span"), {className: "about-ref-icon"});
    icon.innerHTML = TODO_ICON_SVG;
    icon.setAttribute("aria-hidden", "true");
    const t = Object.assign(document.createElement("span"), {className: "about-ref-title", textContent: a.title});
    b.append(icon, t);
    b.addEventListener("click", (e) => {
      e.stopPropagation();
      this._emit("alice-chat-about-open", {kind: a.kind, id: a.id, title: a.title});
    });
    return b;
  }

  // The pending reply, consumed by the next send (typed or spoken).
  _takeReply() {
    const r = this._replyTo || null;
    if (r) this._clearReply();
    return r;
  }

  // Touch: swipe a bubble right to reply (the long-press menu has it too).
  _wireSwipeReply() {
    const log = this._log;
    let sw = null;
    log.addEventListener("touchstart", (e) => {
      const el = e.target && e.target.closest ? e.target.closest(".chat-bubble.actionable") : null;
      if (!el || !el._row || !this._canReply(el._row) || e.touches.length !== 1) { sw = null; return; }
      sw = {el, x: e.touches[0].clientX, y: e.touches[0].clientY, dx: 0, on: false};
    }, {passive: true});
    log.addEventListener("touchmove", (e) => {
      if (!sw) return;
      const dx = e.touches[0].clientX - sw.x, dy = e.touches[0].clientY - sw.y;
      if (!sw.on) {
        if (Math.abs(dy) > 12 && Math.abs(dy) > Math.abs(dx)) { sw = null; return; }  // scrolling
        if (dx < 14) return;
        sw.on = true;
        sw.el.classList.add("swiping");
      }
      sw.dx = Math.max(0, Math.min(dx, 90));
      sw.el.style.transform = `translateX(${sw.dx}px)`;
    }, {passive: true});
    const end = () => {
      if (!sw) return;
      const {el, dx, on} = sw;
      sw = null;
      if (!on) return;
      el.classList.remove("swiping");
      el.classList.add("swipe-snap");
      el.style.transform = "";
      setTimeout(() => el.classList.remove("swipe-snap"), 200);
      if (dx >= 64) this._startReply(el._row);
    };
    log.addEventListener("touchend", end);
    log.addEventListener("touchcancel", end);
  }

  // ── Copy ──
  // Any message with text: the bubble's rendered plain text (what he sees —
  // no markdown syntax, no attachment chrome). Copied inside the tap, before
  // the sheet closes, so iOS's execCommand fallback (plain-http LAN hosts
  // have no navigator.clipboard) still counts as a user gesture.
  _canCopy(row) {
    return !!row && row.variant !== "working-group" && !!String(row.text || "").trim();
  }

  _copyText(text) {
    const s = String(text || "");
    if (!s) return;
    copyToClipboard(s).then((ok) => {
      this._flashCopyToast(ok ? "Copied" : "Couldn't copy");
      if (ok) this._emit("alice-chat-copied", {chars: s.length});
    });
  }

  _flashCopyToast(text) {
    const t = this._shadow.querySelector(".copy-toast");
    if (!t) return;
    t.textContent = text;
    t.hidden = false;
    clearTimeout(this._copyToastTimer);
    this._copyToastTimer = setTimeout(() => { t.hidden = true; }, 1600);
  }

  _canRead(row) {
    return !!this._voiceUrl && !!row && row.variant !== "working-group"
      && !!String(row.text || "").trim();
  }

  _wireMessageActions() {
    const log = this._log;
    if (!this._replyWired) {
      this._replyWired = true;
      this._shadow.querySelector(".reply-strip-x").addEventListener("click", () => this._clearReply());
      this._shadow.querySelector(".edit-strip-x").addEventListener("click", () => this._cancelEdit());
      this._wireSwipeReply();
    }
    log.classList.toggle("actions-on", this._menuOn);
    log.classList.toggle("react-on", !!this._reactUrl);
    // Holding a finger on the player (play, seek) is the player's.
    const onPlayer = (t) => !!(t && t.closest && t.closest("audio"));
    const bubbleOf = (t) => {
      const el = t && t.closest ? t.closest(".chat-bubble.actionable") : null;
      return el && el._row && (this._canMutate(el._row) || this._canRead(el._row) || this._canReply(el._row)
        || this._canCopy(el._row)) ? el : null;
    };
    const cancelPress = () => {
      if (!this._press) return;
      clearTimeout(this._press.timer);
      this._press.el.classList.remove("pressing");
      this._press = null;
    };
    log.addEventListener("pointerdown", (e) => {
      if (!this._menuOn || e.pointerType === "mouse" || e.button > 0 || onPlayer(e.target)) return;
      const el = bubbleOf(e.target);
      if (!el) return;
      cancelPress();
      el.classList.add("pressing");
      this._press = {
        x: e.clientX, y: e.clientY, el,
        timer: setTimeout(() => {
          const p = this._press;
          cancelPress();
          if (!p) return;
          // Swallow only the ghost click the release synthesizes (armed
          // on pointerup below), not the user's next real tap.
          this._lpFired = true;
          this._lpOpenedAt = Date.now();
          try { navigator.vibrate && navigator.vibrate(10); } catch {}
          this._openMenu(p.el);
        }, LONG_PRESS_MS),
      };
    });
    log.addEventListener("pointermove", (e) => {
      if (this._press && longPressMoved(this._press, {x: e.clientX, y: e.clientY})) cancelPress();
    });
    for (const ev of ["pointerup", "pointercancel", "pointerleave"]) {
      log.addEventListener(ev, cancelPress);
    }
    log.addEventListener("pointerup", () => {
      if (this._lpFired) {
        this._lpFired = false;
        this._suppressClickUntil = Date.now() + 400;
      }
    });
    log.addEventListener("scroll", cancelPress, {passive: true});
    // Right-click on desktop; Android also fires contextmenu on long-press
    // (we may already have opened the menu from the timer — don't double up).
    log.addEventListener("contextmenu", (e) => {
      if (!this._menuOn || onPlayer(e.target)) return;
      const el = bubbleOf(e.target);
      if (!el) return;
      e.preventDefault();
      cancelPress();
      if (Date.now() - this._lpOpenedAt < 1500) return;
      this._openMenu(el);
    });
    log.addEventListener("click", (e) => {
      if (Date.now() < this._suppressClickUntil) {
        this._suppressClickUntil = 0;
        e.preventDefault();
        e.stopPropagation();
        return;
      }
      const btn = e.target.closest && e.target.closest(".msg-actions-btn");
      if (btn && this._menuOn) {
        const el = bubbleOf(btn);
        if (el) { e.preventDefault(); this._openMenu(el); }
      }
    }, true);
    const backdrop = this._shadow.querySelector(".msg-sheet-backdrop");
    this._sheetBackdrop = backdrop;
    backdrop.addEventListener("click", (e) => {
      // The click synthesized after a long-press's touchend lands on the
      // freshly-opened backdrop — swallow it instead of closing.
      if (Date.now() < this._suppressClickUntil) {
        this._suppressClickUntil = 0;
        e.preventDefault();
        e.stopPropagation();
        return;
      }
      if (e.target === backdrop && !this._sheetBusy && !this._sheetSticky) this._closeMenu();
    }, true);
    backdrop.addEventListener("contextmenu", (e) => e.preventDefault());
    this._shadow.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !backdrop.hidden && !this._sheetBusy && !this._sheetSticky) this._closeMenu();
    });
  }

  _openMenu(el, {reactOnly = false} = {}) {
    if (!this._menuOn || !el || !el._row) return;
    if (this._sheetEl) this._sheetEl.classList.remove("selected");
    this._sheetEl = el;
    this._sheetRow = el._row;
    el.classList.add("selected");
    const row = el._row;
    const who = row.from === "jason" ? "You" : "Alice";
    const ex = this._shadow.querySelector(".sheet-excerpt");
    ex.textContent = who + " · " + fmtWhen(row.at) + "\n" + String(row.text || "").slice(0, 400);
    if (reactOnly) this._sheetBody(this._reactRow(row), this._btn("Cancel", "", () => this._closeMenu(), "cancel"));
    else this._sheetActions();
    this._sheetBackdrop.hidden = false;
    const first = this._sheetBackdrop.querySelector(reactOnly ? ".react-btn" : ".sheet-btn");
    if (first) first.focus({preventScroll: true});
  }

  _closeMenu() {
    if (this._sheetBackdrop) this._sheetBackdrop.hidden = true;
    if (this._sheetEl) this._sheetEl.classList.remove("selected");
    this._sheetEl = null;
    this._sheetRow = null;
    this._sheetBusy = false;
    this._sheetSticky = false;
  }

  // "Who said this?" on a voice message: the enrolled people + Someone else.
  // The pick (made in this logged-in console) confirms it: the clip joins that
  // person's voiceprint and the message shows the name from then on.
  async _people() {
    if (this._peopleCache && Date.now() - this._peopleCache.t < 60000) return this._peopleCache.list;
    let list = [];
    try {
      const r = await fetch(this._voiceUrl + "/speakers", {credentials: "same-origin"});
      if (r.ok) {
        const j = await r.json();
        const names = new Map((j.defaults || []).map(n => [n, n.charAt(0).toUpperCase() + n.slice(1)]));
        for (const s of j.speakers || []) names.set(s.name, s.display || s.name);
        list = [...names].map(([name, display]) => ({name, display}));
      }
    } catch {}
    this._peopleCache = {t: Date.now(), list};
    return list;
  }

  async _openWhoSheet(row, el) {
    if (!row || !row.voice_clip) return;
    if (this._sheetEl) this._sheetEl.classList.remove("selected");
    this._sheetEl = el || null;
    this._sheetRow = row;
    if (el) el.classList.add("selected");
    const ex = this._shadow.querySelector(".sheet-excerpt");
    ex.textContent = "Who said this?\n" + String(row.text || "").slice(0, 200);
    this._sheetBody(this._note("Loading…"));
    this._sheetBackdrop.hidden = false;
    const people = await this._people();
    const pick = (display) => this._labelClip(row, display);
    const items = people.map(p => this._btn(`It's ${p.display}`, "", () => pick(p.display), "who-" + p.name));
    items.push(this._btn("Someone else…", "", () => {
      const input = document.createElement("input");
      input.type = "text";
      input.className = "sheet-input";
      input.placeholder = "Their name (e.g. Junie)";
      input.maxLength = 40;
      const save = this._btn("Save", "primary", () => input.value.trim() && pick(input.value.trim()), "who-save");
      input.addEventListener("keydown", (e) => { if (e.key === "Enter" && input.value.trim()) pick(input.value.trim()); });
      this._sheetBody(input, save, this._btn("Cancel", "", () => this._closeMenu(), "cancel"));
      input.focus();
    }, "who-other"));
    items.push(this._btn("Cancel", "", () => this._closeMenu(), "cancel"));
    if (this._sheetRow === row) this._sheetBody(...items);
  }

  async _labelClip(row, display) {
    this._sheetBody(this._note("Saving…"));
    let j = null, err = "";
    try {
      const r = await fetch(`${this._voiceUrl}/clips/${encodeURIComponent(row.voice_clip)}/speaker`, {
        method: "POST", credentials: "same-origin", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({display}),
      });
      j = await r.json().catch(() => ({}));
      if (!r.ok) { err = j.detail || `HTTP ${r.status}`; j = null; }
    } catch (e) { err = String(e.message || e); }
    if (!j) { this._sheetBody(this._note(`Couldn't save: ${err}`, "sheet-err"),
                              this._btn("Close", "", () => this._closeMenu(), "cancel")); return; }
    row.speaker = j.speaker;
    row.speaker_confirmed = true;
    this._peopleCache = null;
    this._closeMenu();
    this._rerenderRow(row);
    this._emit("alice-chat-speaker-confirmed", {clip: row.voice_clip, speaker: j.speaker});
  }

  // Redraw one rendered row after a local change (speaker relabel).
  _rerenderRow(row) {
    for (const [k, el] of this._rendered) {
      if (el._row === row || (el._row && row.voice_clip && el._row.voice_clip === row.voice_clip)) {
        const fresh = this._makeRowElement({...el._row, speaker: row.speaker, speaker_confirmed: true});
        fresh._row = {...el._row, speaker: row.speaker, speaker_confirmed: true};
        this._swap(el, fresh);
        this._rendered.set(k, fresh);
      }
    }
  }

  _sheetBody(...nodes) {
    const body = this._shadow.querySelector(".sheet-body");
    body.replaceChildren(...nodes);
    return body;
  }

  _btn(label, cls, onClick, action) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "sheet-btn " + (cls || "");
    b.textContent = label;
    if (action) b.dataset.action = action;
    b.addEventListener("click", onClick);
    return b;
  }

  _note(text, cls = "sheet-note") {
    const p = document.createElement("p");
    p.className = cls;
    p.textContent = text;
    return p;
  }

  _sheetActions() {
    const row = this._sheetRow;
    const mine = row.from === "jason";
    const items = [];
    if (this._canReact(row)) items.push(this._reactRow(row));
    if (this._canCopy(row)) {
      const el = this._sheetEl;
      const body = el && el.querySelector(":scope > .body");
      items.push(this._btn("📋 Copy", "", () => {
        const text = (body && copyTextOf(body)) || stripLeadingQuoteBlock(String(row.text || "")).rest.trim();
        this._copyText(text);
        this._closeMenu();
      }, "copy"));
      const blocks = body ? Array.from(body.querySelectorAll("pre")) : [];
      if (blocks.length && !el.classList.contains("table")) {
        blocks.forEach((pre, i) => {
          const label = blocks.length > 1 ? `📋 Copy code ${i + 1}` : "📋 Copy code";
          items.push(this._btn(label, "", () => {
            this._copyText(String(pre.textContent || "").replace(/\n$/, ""));
            this._closeMenu();
          }, "copy-code"));
        });
      }
    }
    if (this._canRead(row)) {
      // Labelled at creation: painting can't wait for the sheet to be in the
      // DOM (the old isConnected guard left it blank on iOS until a repaint).
      const b = this._btn(readAloudLabel(false), "", () => this._toggleReadAloud(row), "read-aloud");
      this._readBtn = b;
      this._paintReadBtn();
      items.push(b);
    }
    if (this._canReply(row)) {
      items.push(this._btn("↩ Reply", "", () => { const r = row; this._closeMenu(); this._startReply(r); }, "reply"));
    }
    if (canSendNow(row, this._sendNowUrl)) {
      items.push(this._btn("⚡ Send now", "", () => {
        const r = row, el = this._sheetEl;
        this._closeMenu();
        this._sendNow(r, el);
      }, "send-now"));
    }
    if (row.private_call && this._privateUrl) {
      items.push(this._btn("🔒 Delete this call's words", "danger", () => this._sheetForgetCall(row), "forget-call"));
    }
    if (this._canMutate(row) && row.private) {
      // Sent again or edited, its words would stand in the chat log as something typed.
      items.push(this._btn("✕ Delete", "danger", () => this._sheetConfirm("delete"), "delete"));
    } else if (this._canMutate(row)) {
      items.push(
        this._btn("↶ Rewind to here", "", () => this._sheetConfirm("rewind"), "rewind"),
        this._btn(mine ? "✎ Edit & resend" : "✎ Edit", "", () => {
          const r = row, el = this._sheetEl;
          this._closeMenu();
          this._startEdit(r, el);
        }, "edit"),
        this._btn("✕ Delete", "danger", () => this._sheetConfirm("delete"), "delete"),
      );
    }
    items.push(this._btn("Cancel", "", () => this._closeMenu(), "cancel"));
    this._sheetBody(...items);
  }

  // ── Reactions ──
  // Alice's messages: an emoji row at the top of the message menu, or the
  // small button on the time line. His shows under the message at once, and
  // tapping it takes it off. The backend stores them (``row.reactions``:
  // {emoji: [{from, at}]}); history refetches bring everybody else's.
  _canReact(row) {
    return !!this._reactUrl && !!row && row.from === "alice" && rowIsActionable(row);
  }

  _reactRow(row) {
    const box = document.createElement("div");
    box.className = "react-row";
    box.setAttribute("role", "group");
    box.setAttribute("aria-label", "React");
    const mine = new Set(summarizeReactions(row.reactions).filter(r => r.mine).map(r => r.emoji));
    for (const emoji of QUICK_REACTS) {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "react-btn";
      b.dataset.emoji = emoji;
      b.textContent = emoji;
      b.setAttribute("aria-pressed", String(mine.has(emoji)));
      b.addEventListener("click", () => {
        const el = this._sheetEl;
        this._closeMenu();
        if (el) this._toggleReaction(el, emoji);
      });
      box.appendChild(b);
    }
    return box;
  }

  _paintReactions(el, row) {
    let box = el.querySelector(":scope > .reactions");
    const list = summarizeReactions(row.reactions);
    if (!list.length) { if (box) box.remove(); return; }
    if (!box) {
      box = document.createElement("div");
      box.className = "reactions";
      box.setAttribute("part", "reactions");
      el.querySelector(":scope > .ts").after(box);
    }
    box.replaceChildren(...list.map(({emoji, count, mine}) => {
      const tap = this._canReact(row);
      const chip = document.createElement(tap ? "button" : "span");
      chip.className = "reaction";
      chip.dataset.emoji = emoji;
      chip.textContent = emoji;
      if (count > 1) {
        const n = document.createElement("span");
        n.className = "reaction-n";
        n.textContent = String(count);
        chip.appendChild(n);
      }
      const label = `${mine ? "You" : "Alice"} reacted ${emoji}`;
      if (tap) {
        chip.type = "button";
        chip.setAttribute("aria-pressed", String(mine));
        chip.setAttribute("aria-label", mine ? label + ", tap to remove" : label);
        chip.addEventListener("click", () => this._toggleReaction(el, emoji));
      } else {
        chip.setAttribute("role", "img");
        chip.setAttribute("aria-label", label);
      }
      return chip;
    }));
  }

  _setReactions(el, reactions) {
    if (reactionsSignature(el._row.reactions) === reactionsSignature(reactions)) return;
    el._row.reactions = reactions || {};
    this._paintReactions(el, el._row);
    this._repin();
  }

  // From a history fetch: one that left before our last tap was stored
  // would undo it on screen.
  _syncReactions(el, reactions) {
    if (el._reactBusy || this._historyAt <= (el._reactAt || 0)) return;
    this._setReactions(el, reactions);
  }

  _toggleReaction(el, emoji) {
    const row = el._row;
    if (!this._canReact(row)) return;
    const now = row.reactions || {};
    const on = !summarizeReactions(now).some(r => r.emoji === emoji && r.mine);
    // One reaction per person: another emoji replaces it.
    const next = Object.fromEntries(Object.entries(now).map(([e, us]) => [e, us.filter(u => u.from !== "jason")]));
    if (on) next[emoji] = [...(next[emoji] || []), {from: "jason"}];
    if (!el._reactBusy) el._reactSaved = now;
    el._reactBusy = (el._reactBusy || 0) + 1;
    this._setReactions(el, next);
    // One request at a time, in the order he tapped.
    el._reactQueue = (el._reactQueue || Promise.resolve()).then(async () => {
      try {
        const r = await fetch(this._reactUrl, {
          method: "POST",
          credentials: "same-origin",
          headers: {"Content-Type": "application/json"},
          body: JSON.stringify({at: row.at, emoji, action: on ? "add" : "remove"}),
        });
        if (!r.ok) throw new Error("HTTP " + r.status);
        el._reactSaved = (await r.json()).reactions;
      } catch (e) {
        this._flashCopyToast("Couldn't save the reaction");
        this._emit("alice-chat-error", {phase: "react", error: String(e)});
        this._authCheck();
      }
      el._reactBusy -= 1;
      el._reactAt = Date.now();
      if (!el._reactBusy) this._setReactions(el, el._reactSaved);
    });
  }

  // ── Read aloud (any message, via the message menu) ──
  // Kokoro via `${voice-url}/speak`, one sentence chunk at a time (the
  // next is synthesised while one plays); markdown and code are stripped
  // (code blocks here, formatting server-side), a quoted reply-to block
  // isn't read. While it plays the menu item is "Stop".
  _toggleReadAloud(row) {
    const key = spokenKey(row);
    if (this._readingKey === key && this._speakingNow) {
      this._stopSpeaking();
      return;
    }
    this._stopSpeaking();
    this._unlockAudio();        // inside the tap: iOS lets the audio play
    const src = stripLeadingQuoteBlock(String(row.text || "")).rest;
    if (!speakableChunks(src, 0, {final: true}).chunks.length) return;
    this._readingKey = key;
    this._speakMessage(src, key);
    this._paintReadBtn();
  }

  _paintReadBtn() {
    const b = this._readBtn;
    if (!b || !this._sheetRow) return;
    const on = this._speakingNow && this._readingKey === spokenKey(this._sheetRow);
    b.textContent = readAloudLabel(on);
    b.dataset.state = on ? "playing" : "";
    b.setAttribute("aria-pressed", on ? "true" : "false");
  }

  _readAloudDone() {
    if (this._readingKey == null) return;
    this._readingKey = null;
    this._paintReadBtn();
  }

  async _preview(op, text) {
    const r = await fetch(this._mutateUrl, {
      method: "POST",
      credentials: "same-origin",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({action: "preview", op, target: this._targetOf(this._sheetRow), text}),
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.detail || data.error || ("HTTP " + r.status));
    return data;
  }

  _targetOf(row) {
    return {id: row.id || null, client_id: row.client_id || null,
            from: row.from, at: row.at, text: row.text || ""};
  }

  // The words of a private call, deleted for good; the messages stay, with the marker. Asks first.
  _sheetForgetCall(row) {
    const go = this._btn("Delete the words", "primary danger", async () => {
      this._sheetBody(this._note("Deleting…"));
      try {
        const r = await fetch(this._privateUrl + "/delete", {
          method: "POST", credentials: "same-origin", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({id: row.private_call}),
        });
        if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || "HTTP " + r.status);
      } catch (e) {
        this._sheetError(e);
        return;
      }
      this._closeMenu();
      await this._reloadAll();
    }, "confirm");
    const buttons = document.createElement("div");
    buttons.className = "sheet-row";
    buttons.append(this._btn("Back", "", () => this._sheetActions(), "back"), go);
    this._sheetBody(this._note("Delete all that was said in private on this call, by you and by Alice? "
      + "If the sound of the call was kept, it goes too. “(said in private)” stays in the chat. This can't be undone."), buttons);
    go.focus({preventScroll: true});
  }

  async _sheetConfirm(action) {
    const row = this._sheetRow;
    const verb = {rewind: row.from === "jason" ? "Rewind & resend" : "Rewind", delete: "Delete"}[action];
    this._sheetBody(this._note("Checking what this changes…"));
    let preview;
    try {
      preview = await this._preview(action);
    } catch (e) {
      this._sheetError(e);
      return;
    }
    if (this._sheetRow !== row) return;
    const nodes = [this._note(describeMutation(action, row, preview))];
    if (preview.busy) nodes.push(this._note("Alice is mid-turn — wait until she's done.", "sheet-err"));
    const go = this._btn(verb, "primary danger", () => this._apply(action, null), "confirm");
    go.disabled = !!preview.busy;
    const row2 = document.createElement("div");
    row2.className = "sheet-row";
    row2.append(this._btn("Back", "", () => this._sheetActions(), "back"), go);
    nodes.push(row2);
    this._sheetBody(...nodes);
    go.focus({preventScroll: true});
  }

  // ── Queued bubble: "⚡ Send now" (+ "✎ Edit") ──
  // Visible buttons, not hidden behind long-press: on a phone the queued
  // correction has to be one obvious tap. Send now asks the backend to
  // inject the message into Alice's running turn (mid-turn correction);
  // the bubble keeps its Queued style until her ``read`` lands.
  _queuedActionsEl(row, el) {
    const canNow = canSendNow(row, this._sendNowUrl);
    const canEdit = this._isQueuedRow(row);
    if (!canNow && !canEdit) return null;
    const box = document.createElement("div");
    box.className = "queued-actions";
    box.setAttribute("part", "queued-actions");
    const guard = (b) => {
      // Keep the bubble's long-press / menu handlers out of these taps.
      b.addEventListener("pointerdown", (e) => e.stopPropagation());
      b.addEventListener("contextmenu", (e) => e.stopPropagation());
    };
    if (canEdit) {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "queued-edit-btn";
      b.setAttribute("part", "queued-edit-btn");
      b.textContent = "✎ Edit";
      b.title = "Take it out of the queue and edit it";
      guard(b);
      b.addEventListener("click", (e) => { e.preventDefault(); e.stopPropagation(); this._startEdit(row, el); });
      box.appendChild(b);
    }
    if (canNow) {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "send-now-btn";
      b.setAttribute("part", "send-now-btn");
      b.title = "Interrupt: Alice reads this at her next step instead of after this turn";
      b.setAttribute("aria-label", "Send now: interrupt Alice's current turn with this message");
      guard(b);
      b.addEventListener("click", (e) => { e.preventDefault(); e.stopPropagation(); this._sendNow(row, el); });
      box.appendChild(b);
    }
    return box;
  }

  _paintSendNow(el, row) {
    if (!el) return;
    const state = this._sendNowState ? this._sendNowState.get(chatRowKey(row)) : undefined;
    const st = state && typeof state === "object" ? state : {state};
    const view = sendNowView(st.state);
    const qt = el.querySelector(".queued-text");
    if (qt) qt.textContent = view.tag;
    el.classList.toggle("sending-now", st.state === "sending" || st.state === "requested");
    const b = el.querySelector(".send-now-btn");
    if (b) { b.textContent = view.btn; b.disabled = view.disabled; }
    const box = el.querySelector(".queued-actions");
    let note = box && box.querySelector(".send-now-note");
    if (box && st.note) {
      if (!note) {
        note = document.createElement("span");
        note.className = "send-now-note";
        note.setAttribute("role", "alert");
        box.appendChild(note);
      }
      note.textContent = st.note;
    } else if (note) note.remove();
  }

  async _sendNow(row, el) {
    if (!this._sendNowState) this._sendNowState = new Map();
    const key = chatRowKey(row);
    const cur = this._sendNowState.get(key);
    if (cur && (cur.state === "sending" || cur.state === "requested")) return;
    this._sendNowState.set(key, {state: "sending"});
    this._paintSendNow(el, row);
    let status = 0, data = {};
    try {
      const r = await fetch(this._sendNowUrl, {
        method: "POST", credentials: "same-origin",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({target: this._targetOf(row)}),
      });
      status = r.status;
      data = await r.json().catch(() => ({}));
    } catch (e) {
      data = {detail: String(e.message || e)};
    }
    const out = sendNowOutcome(status, data);
    if (out.state === "delivered") this._sendNowState.delete(key);
    else this._sendNowState.set(key, out);
    // The bubble may have been re-rendered (poll) while the POST ran.
    const live = (el && el.isConnected) ? el : this._findRowEl(row);
    this._paintSendNow(live, row);
    if (out.state === "requested" && this._status) this._status.textContent = "Sending now. Alice sees it at her next step.";
    this._emit("alice-chat-send-now", {row, status, state: out.state});
  }

  _findRowEl(row) {
    return (this._rendered && this._rendered.get(chatRowKey(row))) || null;
  }

  // ── Edit in the composer ──
  // Edit loads the message into the normal input (caret at the end) with an
  // "✎ Editing" strip above it; Send saves. The draft that was in the input
  // comes back afterwards (cancel or save).
  //  * A delivered message: Send = the rewind/edit mutation (Jason's own
  //    rows are then resent), same as the old sheet's "Save & resend".
  //  * A queued message (not yet delivered): Edit takes it out of the queue
  //    at once (POST cancel-url), so it can't reach Alice while he types.
  //    Send queues the edited text as a normal send; ✕ re-queues the
  //    original. If it was delivered just as he tapped Edit, the server
  //    says so and the edit falls back to the delivered path.
  get _cancelUrl() {
    const a = this.getAttribute("cancel-url");
    if (a) return a;
    const m = this._mutateUrl;
    return m && /\/mutate$/.test(m) ? m.replace(/\/mutate$/, "/cancel-queued") : "";
  }

  _isQueuedRow(row) {
    return !!row && row.from === "jason" && !!row.queued && !row._pending
      && !(row.attachments && row.attachments.length) && !!this._cancelUrl;
  }

  _aboutOf(row) {
    const a = row && row.about;
    return a && a.kind && a.id ? {kind: String(a.kind), id: String(a.id), title: String(a.title || a.id)} : null;
  }

  _replyOf(row) {
    return row && row.reply_to
      ? {at: String(row.reply_to), quote: row.reply_quote || "", label: row.reply_label || ""}
      : null;
  }

  async _startEdit(row, el) {
    if (!row) return;
    if (this._edit) await this._cancelEdit();
    this._clearReply();
    const ta = this._textarea;
    const edit = {row, el: el || null, draft: ta.value, mode: "delivered", pull: null, busy: false};
    this._edit = edit;
    ta.value = String(row.text || "");
    this._paintComposerTools();
    ta.dispatchEvent(new Event("input", {bubbles: true}));
    const strip = this._shadow.querySelector(".edit-strip");
    const who = row.from === "jason" ? "You" : "Alice";
    strip.querySelector(".edit-strip-quote").textContent = `${who} · ${fmtWhen(row.at)} “${replyPreview(row, 140)}”`;
    strip.hidden = false;
    this._form.classList.add("editing");
    const send = this._shadow.querySelector('[part="btn-send"]');
    if (send) send.textContent = "Save";
    try {
      ta.focus({preventScroll: true});
      const n = ta.value.length;
      ta.setSelectionRange(n, n);
    } catch {}
    this._emit("alice-chat-edit-start", {row, queued: !!row.queued});
    if (this._isQueuedRow(row)) {
      edit.mode = "pulling";
      if (edit.el) edit.el.classList.add("editing");
      this._editNote("Taking it out of the queue…");
      edit.pull = this._pullQueued(edit);
      await edit.pull;
    } else {
      this._editPreview(edit);
    }
  }

  _editNote(text, err = false) {
    const n = this._shadow.querySelector(".edit-strip-note");
    if (!n) return;
    n.textContent = text || "";
    n.classList.toggle("err", !!err);
  }

  async _pullQueued(edit) {
    let status = 0, data = {};
    try {
      const r = await fetch(this._cancelUrl, {
        method: "POST", credentials: "same-origin",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({target: this._targetOf(edit.row)}),
      });
      status = r.status;
      data = await r.json().catch(() => ({}));
    } catch (e) {
      data = {detail: String(e.message || e)};
    }
    if (this._edit !== edit) {
      // Cancelled while the pull was in flight: put the original back.
      if (status === 200) await this._doSend(String(edit.row.text || ""), {reply: this._replyOf(edit.row), about: this._aboutOf(edit.row)});
      return;
    }
    if (status === 200) {
      edit.mode = "queued";
      const row = edit.row;
      this._dropRendered(r => r === row || (row.id && r.id === row.id)
        || (row.client_id && r.client_id === row.client_id));
      this._editNote("Out of the queue. Save queues your edit; ✕ puts the original back.");
      this._emit("alice-chat-queued-cancelled", {row});
      return;
    }
    // Delivered just as Edit was tapped (409), or the cancel failed: the
    // message is with Alice (or will be) — edit it the delivered way.
    edit.mode = "delivered";
    if (edit.el) edit.el.classList.remove("editing");
    edit.row = {...edit.row, queued: false};
    const why = status === 409 || (data && data.delivered)
      ? "Alice got this one just before you tapped Edit."
      : `Couldn't take it out of the queue (${(data && (data.detail || data.error)) || "HTTP " + status}).`;
    this._editNote(why + " Save will rewind and resend it once she's done with this turn.");
    this._emit("alice-chat-queued-delivered", {row: edit.row, status});
  }

  async _editPreview(edit) {
    if (!this._mutateUrl) return;
    try {
      const r = await fetch(this._mutateUrl, {
        method: "POST", credentials: "same-origin",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({action: "preview", op: "edit", target: this._targetOf(edit.row),
                              text: String(edit.row.text || "") || "x"}),
      });
      const p = await r.json().catch(() => ({}));
      if (this._edit !== edit || edit.mode !== "delivered") return;
      if (!r.ok) { this._editNote(p.detail || p.error || ("HTTP " + r.status), true); return; }
      this._editNote(describeMutation("edit", edit.row, p)
        + (p.busy ? " Alice is mid-turn — Save works once she's done." : ""));
    } catch {}
  }

  // Leave edit mode and put the pre-edit draft back in the input.
  _endEdit() {
    const edit = this._edit;
    this._edit = null;
    const strip = this._shadow.querySelector(".edit-strip");
    if (strip) strip.hidden = true;
    this._editNote("");
    this._form?.classList.remove("editing");
    const send = this._shadow.querySelector('[part="btn-send"]');
    if (send) send.textContent = "Send";
    if (edit && edit.el) edit.el.classList.remove("editing");
    if (edit) {
      this._textarea.value = edit.draft || "";
      this._textarea.dispatchEvent(new Event("input", {bubbles: true}));
    }
    this._paintComposerTools();
    return edit;
  }

  async _cancelEdit() {
    const edit = this._edit;
    if (!edit || edit.busy) return;
    if (edit.mode === "pulling" && edit.pull) await edit.pull;
    if (this._edit !== edit) return;
    this._endEdit();
    this._emit("alice-chat-edit-cancel", {row: edit.row});
    if (edit.mode === "queued") {
      // Taken out of the queue for this edit: queue the original again.
      await this._doSend(String(edit.row.text || ""), {reply: this._replyOf(edit.row), about: this._aboutOf(edit.row)});
    }
  }

  async _submitEdit() {
    const edit = this._edit;
    if (!edit || edit.busy) return;
    const text = this._textarea.value.trim();
    if (!text) { this._editNote("Message can't be empty.", true); return; }
    if (edit.mode === "pulling" && edit.pull) await edit.pull;
    if (this._edit !== edit) return;
    if (edit.mode === "queued") {
      this._endEdit();
      this._voiceSentAt = 0;
      if (this._conv) this._convStop("typed");
      await this._doSend(text, {reply: this._replyOf(edit.row), about: this._aboutOf(edit.row)});
      return;
    }
    edit.busy = true;
    this._editNote("Saving…");
    let data;
    try {
      const r = await fetch(this._mutateUrl, {
        method: "POST", credentials: "same-origin",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({action: "edit", target: this._targetOf(edit.row), text}),
      });
      data = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(data.detail || data.error || ("HTTP " + r.status));
    } catch (e) {
      edit.busy = false;
      if (this._edit === edit) this._editNote(`Not saved: ${String(e.message || e)}`, true);
      this._emit("alice-chat-error", {phase: "mutate", error: String(e)});
      return;
    }
    this._endEdit();
    this._emit("alice-chat-mutate", {action: "edit", row: edit.row, result: data});
    await this._reloadAll();
    if (data.resend) await this._doSend(text);
  }

  // Remove rendered bubbles whose row matches ``pred`` (and keep a later
  // poll from re-adding them).
  _dropRendered(pred) {
    this._historyText = null;  // next history fetch re-renders in full
    this._removedKeys = this._removedKeys || new Set();
    for (const [k, el] of Array.from(this._rendered)) {
      const r = el && el._row;
      if (r && pred(r)) {
        el.remove();
        this._rendered.delete(k);
        this._removedKeys.add(k);
      }
    }
  }

  _sheetError(e) {
    this._sheetBody(
      this._note(String((e && e.message) || e), "sheet-err"),
      this._btn("Back", "", () => this._sheetActions(), "back"),
    );
  }

  async _apply(action, text) {
    const row = this._sheetRow;
    if (!row || this._sheetBusy) return;
    this._sheetBusy = true;
    this._sheetBody(this._note(action === "delete" ? "Deleting…" : action === "edit" ? "Saving…" : "Rewinding…"));
    let data;
    try {
      const r = await fetch(this._mutateUrl, {
        method: "POST",
        credentials: "same-origin",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({action, target: this._targetOf(row), text}),
      });
      data = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(data.detail || data.error || ("HTTP " + r.status));
    } catch (e) {
      this._sheetBusy = false;
      this._sheetError(e);
      this._emit("alice-chat-error", {phase: "mutate", error: String(e)});
      return;
    }
    this._closeMenu();
    this._emit("alice-chat-mutate", {action, row, result: data});
    await this._reloadAll();
    if (data.resend) {
      const resendText = action === "edit" ? text : String(row.text || "");
      if (resendText.trim()) await this._doSend(resendText);
    }
  }

  async _reloadAll() {
    this._rendered.clear(); this._historyText = null;
    this._pending = [];
    this._drafts.clear();
    this._traces.clear();
    if (this._log) this._log.innerHTML = "";
    this._stickToBottom = true;
    this._unread = 0;
    this._endJump();
    await this._loadHistory();
    // Held voice clips live only here, not in history: keep them.
    for (const box of this._heldBubbles || []) this._log?.appendChild(box);
    if (this._listen && this._listen.box) this._log?.appendChild(this._listen.box);
    if (this._log) this._log.scrollTop = this._log.scrollHeight;
    this._updateJump();
  }

  // ── voice mode ──
  // Push-to-talk: hold the mic and release to send, or tap to start and
  // tap again to send. The clip goes to `${voice-url}/transcribe`, and the
  // transcript is sent through _doSend like typed text (marked
  // ``input: "voice"``). Replies to a voice message are spoken via
  // `${voice-url}/speak` while the speaker toggle is on.
  //
  // Conversation mode (the waveform toggle): hands-free. The mic stays
  // open; an energy VAD (chat-helpers vadStep) finds where Jason starts
  // and stops talking, each utterance is transcribed and sent, Alice's
  // reply is spoken sentence by sentence as it streams, then it listens
  // again. Talking over Alice stops her (barge-in) — except on iOS, where
  // the mic is paused while she talks (an open mic routes playback to
  // the earpiece); the ■ button interrupts there.
  _wireVoice(r) {
    this._voiceCtl = r.querySelector(".voice-ctl");
    this._micBtn = r.querySelector(".voice-btn.mic");
    this._convBtn = r.querySelector(".voice-btn.conv");
    this._spkBtn = r.querySelector(".voice-btn.speaker");
    this._stopBtn = r.querySelector(".voice-btn.stop");
    this._voiceStatus = r.querySelector(".voice-status");
    this._convBar = r.querySelector(".conv-bar");
    this._shell = r.querySelector(".chat-shell");
    this._modesBtn = r.querySelector(".voice-btn.modes");
    this._tableBar = r.querySelector(".table-bar");
    this._txView = r.querySelector(".tx-view");
    this._txBar = r.querySelector(".tx-bar");
    this._txStateEl = r.querySelector(".tx-state");
    this._txDocEl = r.querySelector(".tx-doc");
    this._txSessionsEl = r.querySelector(".tx-sessions");
    this._listen = null;        // table / transcript open mic (see _lsnStart)
    this._tx = null;            // the transcript session on screen
    this._convLabelEl = r.querySelector(".conv-label");
    this._convMain = r.querySelector(".conv-main");
    this._convMuteBtn = r.querySelector(".conv-mute");
    this._convToast = r.querySelector(".conv-toast");
    this._turnDebugEl = r.querySelector(".turn-debug");
    this._rec = null;           // {t0, latched, wantStop, mic, chunks, timer}
    this._voiceBusy = false;    // transcribing
    this._voiceSentAt = 0;      // epoch s of this tab's last voice send (0 = typed)
    this._spoken = new Set();
    this._speakSince = Date.now() / 1000;  // read-aloud covers replies after this, never history
    this._speakQ = [];          // [{text, res?: Promise<{blob, ms, t0, t1}>}]
    this._speakGen = 0;         // bumped by stop; stale fetches drop out
    this._fillGen = 0;          // …and this one when what is left is dropped as well
    this._speakingNow = false;
    this._audio = null;
    this._conv = null;          // conversation-mode state (see _convStart)
    this._convIdleMs = CONV_IDLE_MS;
    this._voiceMetrics = [];    // per conversation turn: latency breakdown
    let pref = "1";
    try { pref = globalThis.localStorage?.getItem(SPEAK_PREF_KEY) ?? "1"; } catch {}
    this._speakOn = pref !== "0";
    this._paintSpeaker();
    this._voiceCtl.hidden = !this._voiceUrl;

    const mic = this._micBtn;
    mic.addEventListener("pointerdown", (e) => {
      if (e.button !== undefined && e.button !== 0) return;
      e.preventDefault();
      try { mic.setPointerCapture(e.pointerId); } catch {}
      this._micPress(e.timeStamp);
    });
    mic.addEventListener("pointerup", (e) => { e.preventDefault(); this._micRelease(e.timeStamp); });
    mic.addEventListener("pointercancel", (e) => this._micRelease(e.timeStamp));
    mic.addEventListener("contextmenu", (e) => e.preventDefault());
    // Keyboard (Enter / Space): click with detail 0 = tap semantics.
    mic.addEventListener("click", (e) => {
      if (e.detail !== 0) return;
      this._micPress();
      if (this._rec) this._rec.latched = true;
    });
    this._convBtn.addEventListener("click", () => {
      if (this._conv && this._conv.state === "paused") { this._convResumeMic(); return; }
      if (this._conv) this._convStop("off"); else this._convStart();
    });
    r.querySelector(".conv-end").addEventListener("click", () => this._convEnd());
    this._convMuteBtn.addEventListener("click", () => this._convSetMuted(!(this._conv && this._conv.muted)));
    this._convMain.addEventListener("click", () => {
      const c = this._conv;
      if (!c) return;
      if (c.state === "paused") this._convResumeMic();
      else this._convUserStop();
    });
    // Debug strip: double-tap the bar (or localStorage alice-chat:turn-debug=1).
    this._convBar.addEventListener("dblclick", () => this._toggleTurnDebug());
    r.querySelector(".conv-undo").addEventListener("click", () => {
      const f = this._convToast._undo;
      this._convToast._gone = null;
      this._convHideToast();
      if (f) f();
    });
    this._modesBtn.addEventListener("click", () => this._openModeSheet());
    const tb = this._tableBar;
    tb.querySelector(".table-end").addEventListener("click", () => {
      if (this._listen && this._listen.kind === "fireside") this._firesideWrap(this._listen);
      else this._lsnStop("off");
    });
    tb.querySelector(".table-resume").addEventListener("click", () => this._lsnResume());
    tb.querySelector(".table-ask").addEventListener("click", () => {
      if (this._listen && this._listen.kind === "table") this._tableAsk(this._listen, "manual");
      else if (this._listen && this._listen.kind === "fireside") this._firesideAsk(this._listen, "manual");
    });
    tb.querySelector(".table-tts").addEventListener("click", (e) => {
      const L = this._listen;
      if (!L || (L.kind !== "table" && L.kind !== "fireside")) return;
      L.tts = !L.tts;
      e.currentTarget.setAttribute("aria-pressed", L.tts ? "true" : "false");
      if (L.tts) this._unlockAudio(); else this._stopSpeaking();
    });
    const tv = this._txView;
    tv.querySelector(".tx-rec").addEventListener("click", () => this._txToggleRec());
    tv.querySelector(".tx-stop").addEventListener("click", () => this._txStop());
    tv.querySelector(".tx-list-btn").addEventListener("click", () => this._txShowSessions());
    tv.querySelector(".tx-close").addEventListener("click", () => this._txCloseView());
    tv.querySelector(".tx-new").addEventListener("click", () => {
      if (this._listen && this._listen.kind === "transcript") this._lsnStop("");
      this._txStartNew();
    });
    tv.querySelectorAll(".tx-seg button").forEach(b => b.addEventListener("click", () => {
      this._txViewMode = b.dataset.v;
      if (this._tx) { this._tx.view = b.dataset.v; this._txRender(); }
    }));
    if (this._voiceUrl) this._txRecoverPending();
    this._askForLine();
    if (this._voiceUrl) setTimeout(() => this._firesideRecover(), 1500);
    this._spkBtn.addEventListener("click", () => {
      this._speakOn = !this._speakOn;
      try { globalThis.localStorage?.setItem(SPEAK_PREF_KEY, this._speakOn ? "1" : "0"); } catch {}
      this._paintSpeaker();
      if (this._speakOn) { this._speakSince = Date.now() / 1000; this._unlockAudio(); } else this._stopSpeaking();
    });
    this._stopBtn.addEventListener("click", () => this._convUserStop());
    this.addEventListener("alice-chat-reply", (e) => {
      const row = e.detail && e.detail.row;
      // Said in private on a call, for one pair of ears: never out of this page's loudspeaker by itself.
      if (row && row.private) return;
      if (row && this._byLine && this._byLine.has(String(row.in_reply_to))) return;      // said on the line, or too late for it
      if (this._conv) this._convOnReply(row);
      else if (this._listen && this._listen.kind === "table") this._tableOnReply(row);
      else if (this._listen && this._listen.kind === "fireside") this._firesideOnReply(row, this._listen);
      else if (this._firesideDone && this._firesideDone.awaitReply) this._firesideOnReply(row, this._firesideDone);
      else if (!this._listen) this._maybeSpeak(row);
    });
    if (this._onVis) document.removeEventListener("visibilitychange", this._onVis);
    this._onVis = () => {
      if (!document.hidden) return;
      if (this._conv) this._convStop("hidden");
      if (this._listen) this._lsnHidden();
      this._micAbort();
    };
    document.addEventListener("visibilitychange", this._onVis);
  }

  _paintSpeaker() {
    if (!this._spkBtn) return;
    this._spkBtn.setAttribute("aria-pressed", this._speakOn ? "true" : "false");
  }

  _setVoiceStatus(text) {
    if (this._voiceStatus) this._voiceStatus.textContent = text || "";
  }

  _paintMic() {
    const m = this._micBtn;
    if (!m) return;
    // Red only once real audio is flowing — not at the press — so the
    // cue never says "listening" while a cold mic is still waking up.
    const rec = !!(this._rec && this._rec.mic && this._rec.mic.live && !this._rec.stopping);
    m.classList.toggle("recording", rec);
    m.classList.toggle("busy", this._voiceBusy);
    m.setAttribute("aria-pressed", rec ? "true" : "false");
    if (this._conv) return;     // the conversation bar owns the status
    if (this._voiceBusy) this._setVoiceStatus("Transcribing…");
    else if (rec) this._setVoiceStatus(this._rec.latched ? "Listening… tap to send" : "Listening… release to send");
    else if (this._rec && !this._rec.stopping) this._setVoiceStatus("Starting mic…");
    else if (!this._rec) this._setVoiceStatus("");
  }

  // Inside the user gesture: lets iOS auto-play replies later.
  _unlockAudio() {
    if (!this._audio) {
      this._audio = new Audio();
      this._audio.preload = "auto";
    }
    if (this._speakingNow) return;
    try {
      this._audio.src = SILENT_WAV;
      const p = this._audio.play();
      if (p && p.catch) p.catch(() => {});
    } catch {}
  }

  // The mic: one warm Web Audio capture shared by every press. While warm it
  // fills a PTT_PREROLL_MS ring, so a press starts with the audio from just
  // before the finger landed. Released after MIC_WARM_MS idle, when the tab
  // hides, and on WebKit before a reply is spoken (an open mic moves iOS
  // playback to the earpiece at call volume).
  //
  // ``aec``: echo cancellation. Off for push-to-talk (never records while
  // Alice talks, and on iOS the canceller is what switches the audio session
  // to call mode); on in desktop conversation mode, where the mic stays
  // open while she talks. The AudioContext is reused across a pause
  // (``_keepCtx``) because iOS only lets one start inside a user gesture.
  _openMic({aec = false} = {}) {
    if (this._mic && this._mic.aec !== aec) this._releaseMic();
    if (this._mic) return this._mic.ready;
    const AC = globalThis.AudioContext || globalThis.webkitAudioContext;
    let ctx = this._keepCtx;
    this._keepCtx = null;
    if (!ctx || ctx.state === "closed") ctx = new AC();   // inside the gesture (iOS)
    setAudioSession("play-and-record");    // before getUserMedia, always (iOS)
    const mic = {ctx, stream: null, rate: ctx.sampleRate, ring: [], live: false, idle: 0, aec};
    this._mic = mic;
    try { ctx.resume(); } catch {}
    mic.ready = navigator.mediaDevices.getUserMedia({
      audio: {echoCancellation: aec, noiseSuppression: true, autoGainControl: true, channelCount: 1},
    }).then((stream) => {
      if (this._mic !== mic) { stream.getTracks().forEach(t => t.stop()); throw new Error("mic closed"); }
      mic.stream = stream;
      const src = ctx.createMediaStreamSource(stream);
      const proc = ctx.createScriptProcessor(2048, 1, 1);
      const sink = ctx.createGain();
      sink.gain.value = 0;       // the processor must reach destination to run; keep it silent
      proc.onaudioprocess = (e) => this._onPcm(mic, new Float32Array(e.inputBuffer.getChannelData(0)));
      src.connect(proc); proc.connect(sink); sink.connect(ctx.destination);
      mic.nodes = [src, proc, sink];
      return mic;
    }, (err) => {
      if (this._mic === mic) this._releaseMic();
      throw err;
    });
    return mic.ready;
  }

  _onPcm(mic, chunk) {
    if (this._mic !== mic) return;
    if (!mic.live) {
      if (!hasSignal(chunk)) return;   // hardware not live yet: exact zeros
      mic.live = true;
      if (this._rec) this._paintMic();
      if (this._conv) this._convPaint();
      if (this._listen) this._lsnPaint();
    }
    if (this._conv) { this._convPcm(mic, chunk); return; }
    if (this._listen) { this._lsnPcm(mic, chunk); return; }
    const rec = this._rec;
    if (rec && rec.mic === mic) rec.chunks.push(chunk);
    else mic.ring = trimPreroll([...mic.ring, chunk], Math.round(mic.rate * PTT_PREROLL_MS / 1000));
  }

  _releaseMic({keepCtx = false} = {}) {
    const mic = this._mic;
    if (!mic) return;
    this._mic = null;
    clearTimeout(mic.idle);
    try { (mic.nodes || []).forEach(n => n.disconnect()); } catch {}
    try { mic.stream && mic.stream.getTracks().forEach(t => t.stop()); } catch {}
    if (keepCtx) this._keepCtx = mic.ctx;
    else { try { mic.ctx.close(); } catch {} }
    setAudioSession("playback");           // mic released: loudspeaker again
  }

  _armMicIdle() {
    const mic = this._mic;
    if (!mic || this._conv || this._listen) return;
    clearTimeout(mic.idle);
    mic.idle = setTimeout(() => { if (this._mic === mic && !this._rec && !this._conv && !this._listen) this._releaseMic(); }, MIC_WARM_MS);
  }

  // ``at``: when the finger landed, by the event's own clock. Starting a cold mic can hold up the
  // page for longer than PTT_HOLD_MS, and a tap handled that late is still a tap.
  _micPress(at = 0) {
    if (this._voiceBusy) return;
    // Push-to-talk takes over from conversation mode.
    if (this._conv) this._convStop("ptt");
    if (this._listen) this._lsnStop("ptt");
    if (this._rec) {            // second tap of a latched recording → send
      if (this._rec.latched) this._micStop(true);
      return;
    }
    const why = this._micWhyNot();
    if (why) { this._showComposerError(why); return; }
    this._stopSpeaking();       // barge-in
    this._unlockAudio();
    const rec = {t0: at, latched: false, wantStop: false, mic: null, chunks: []};
    this._rec = rec;
    const attach = (mic) => {
      if (this._rec !== rec) return;
      clearTimeout(mic.idle);
      rec.mic = mic;
      rec.chunks = mic.ring;    // pre-roll: audio from just before the press
      mic.ring = [];
      rec.timer = setTimeout(() => { if (this._rec === rec) this._micStop(true); }, PTT_MAX_MS);
      this._paintMic();
      if (rec.wantStop) this._micStop(rec.wantStop === "send");
    };
    if (this._mic && this._mic.stream && !this._mic.aec) { attach(this._mic); return; }
    this._setVoiceStatus("Starting mic…");
    let p;
    try { p = this._openMic({aec: false}); } catch (err) { p = Promise.reject(err); }
    p.then(attach).catch((err) => {
      if (this._rec === rec) this._rec = null;
      this._paintMic();
      if (err && err.message === "mic closed") return;
      this._showComposerError(micErrorText(err));
    });
  }

  _micWhyNot() {
    return micUnavailableReason({
      secure: globalThis.isSecureContext !== false,
      hasGetUserMedia: !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia),
      hasAudioContext: !!(globalThis.AudioContext || globalThis.webkitAudioContext),
    });
  }

  _micRelease(at) {
    const rec = this._rec;
    if (!rec || rec.latched || rec.stopping) return;
    if (pttReleaseAction(at - rec.t0) === "latch") {
      rec.latched = true;
      this._paintMic();
      return;
    }
    this._micStop(true);
  }

  _micStop(send) {
    const rec = this._rec;
    if (!rec || rec.stopping) return;
    rec.send = !!send;
    if (!rec.mic) { rec.wantStop = send ? "send" : "drop"; return; }  // still starting
    clearTimeout(rec.timer);
    rec.stopping = true;
    // Keep capturing briefly: the last syllable is often still in flight
    // when the finger lifts, and the processor delivers in ~45 ms blocks.
    if (send) setTimeout(() => this._micFinished(rec), MIC_TAIL_MS);
    else this._micFinished(rec);
  }

  _micAbort() {
    if (this._rec) this._micStop(false);
    this._releaseMic();
  }

  // POST a clip to /transcribe → {text, ms (server STT time)}.
  async _transcribe(pcm, rate, meta = {}) {
    const blob = new Blob([encodeWav16(resampleTo(pcm, rate), STT_UPLOAD_RATE)], {type: "audio/wav"});
    const fd = new FormData();
    fd.append("audio", blob, "voice.wav");
    // Segment timings ride along so the server's clip log can explain a
    // phantom ("what did the VAD cut?") later.
    fd.append("meta", JSON.stringify(meta));
    const r = await fetch(this._voiceUrl + "/transcribe", {method: "POST", body: fd, credentials: "same-origin"});
    let data = {};
    try { data = await r.json(); } catch {}
    if (!r.ok) throw Object.assign(new Error(data.detail || `HTTP ${r.status}`), {status: r.status});
    return voiceResult(data);
  }

  // A transcript that isn't safe to send as-is goes into the composer
  // (unsent) with a note, so a misheard "All in. All in." can't approve
  // anything by itself.
  _holdTranscript(text, why) {
    if (!this._textarea.value.trim()) this._textarea.value = text;
    this._showComposerError(`Not sent: heard “${text}” (${why}). Say it again, or tap Send.`);
  }

  async _micFinished(rec) {
    if (rec.done) return;
    rec.done = true;
    if (this._rec === rec) this._rec = null;
    this._armMicIdle();
    if (!rec.send) { this._paintMic(); return; }
    const rate = (rec.mic && rec.mic.rate) || STT_UPLOAD_RATE;
    const pcm = concatF32(rec.chunks);
    if (!pcm.length || (pcm.length / rate) * 1000 < PTT_MIN_MS) {
      this._paintMic();
      this._showComposerError(pcm.length
        ? "Too short. Hold the mic while you talk, or tap once to start."
        : "The mic didn't pick anything up. Try again.");
      return;
    }
    return this._sendClip(pcm, rate);
  }

  // A finished push-to-talk clip (or one saved across a sign-in) →
  // /transcribe → send.
  async _sendClip(pcm, rate) {
    this._voiceBusy = true;
    this._paintMic();
    let text = "";
    let res = null;
    try {
      res = await this._transcribe(pcm, rate, {mode: "ptt", total_ms: Math.round(pcm.length / rate * 1000)});
      text = res.text;
    } catch (err) {
      this._voiceBusy = false;
      this._paintMic();
      if (mayBeAuthFailure(err) && (await this._authCheck({force: true})) === "signed-out") {
        await this._stashClip(pcm, rate);
        this._showComposerError("Signed out — your voice clip is saved. Sign in to send it.");
        return;
      }
      this._showComposerError(`Transcription failed: ${err.message || err}`);
      return;
    }
    this._voiceBusy = false;
    this._paintMic();
    const v = res.noise ? {action: "drop", reason: "noise"} : transcriptVerdict(text);
    if (v.action === "drop") {
      this._clipOutcome(res, "dropped", v.reason || "empty");
      this._showComposerError("Didn't catch that. Try again.");
      return;
    }
    if (v.action === "hold") { this._clipOutcome(res, "held", v.reason); this._holdTranscript(text, v.reason); return; }
    this._clipOutcome(res, "sent", "");
    this._voiceSentAt = Date.now() / 1000;
    this._emit("alice-chat-voice", {text, speaker: res.speaker});
    // Push-to-talk always sends, whoever spoke; the server tags the row
    // ("Katie (voice)", "unrecognized voice") from the token.
    await this._doSend(text, {input: "voice", voiceToken: res.voiceToken,
      speaker: res.speaker && res.speaker.speaker});
  }

  _maybeSpeak(row) {
    if (!this._voiceUrl || !row) return;
    // Speaker on = every new reply is read aloud, typed or voice. A voice
    // send keeps its 10 s slack; otherwise only replies after page load /
    // toggle-on, so opening the chat never reads the backlog.
    const voice = this._voiceSentAt > this._speakSince;
    if (!shouldSpeakRow(row, {speakOn: this._speakOn,
        voiceSentAt: voice ? this._voiceSentAt : this._speakSince,
        spoken: this._spoken, slackSec: voice ? 10 : 0, elsewhereAt: this._elsewhereAt})) return;
    this._spoken.add(spokenKey(row));
    this._speakMessage(row.text, spokenKey(row));
  }

  // A whole message → `${voice-url}/speakable` (rewritten for the ear:
  // no tables/emoji/markdown, NDJSON, one sentence per line as it's
  // ready) → the speech queue. The first queue slot is taken right away
  // and filled by the first sentence, so the queue can't drain early.
  // Later sentences go right after this message's previous one, so
  // anything queued meanwhile (a streamed reply's next prose) stays after
  // it. Any failure falls back to the local sentence chunker.
  // ``said``: {t, from, to}, where on the screen it stands (conversation mode, as-said.js).
  async _speakMessage(text, id, context = "", said = null) {
    text = stripFiresideDirectives(text);
    if (!speakableChunks(text, 0, {final: true}).chunks.length) return;
    const gen = this._fillGen;
    let fill, drop;
    const slot = {text: "…"};
    if (said) said.t.loading = (said.t.loading || 0) + 1;
    const partOf = (to) => said ? this._told.add(said.t, to ? said.from + to : said.t.next) : null;
    slot.res = new Promise((r, j) => { fill = r; drop = j; })
      .then(t => { slot.text = t; slot.res = null; return this._fetchSpeech(slot); });
    slot.res.catch(() => {});
    this._enqueueSpeech(slot.text, slot);
    let n = 0, prev = slot;
    const put = (t, to) => {
      if (gen !== this._fillGen || !t) return;
      if (!n++) { slot.part = partOf(to); if (slot.current && slot.part) this._told.wait(slot.part); fill(t); return; }
      const item = {text: t, part: partOf(to)};
      this._speakQ.splice(this._speakQ.indexOf(prev) + 1, 0, item);   // -1 (already playing) → front
      prev = item;
      if (!this._speakingNow && !(this._conv && !tmCanSpeak(this._conv.tm)) && !(this._listen && this._listen.utter)) this._drainSpeech();
    };
    try {
      const r = await fetch(this._voiceUrl + "/speakable", {
        method: "POST", credentials: "same-origin",
        headers: {"Content-Type": "application/json"}, body: JSON.stringify({text, id, context}),
      });
      if (!r.ok || !r.body) throw new Error(`HTTP ${r.status}`);
      const rd = r.body.getReader(), dec = new TextDecoder();
      let buf = "";
      for (;;) {
        const {value, done} = await rd.read();
        if (gen !== this._fillGen) { rd.cancel().catch(() => {}); break; }
        buf += done ? "" : dec.decode(value, {stream: true});
        const lines = done ? (buf + "\n").split("\n") : buf.split("\n");
        buf = done ? "" : lines.pop();
        for (const ln of lines) if (ln.trim()) { const s = JSON.parse(ln); put(s.text, s.to); }
        if (done) break;
      }
    } catch {}
    if (!n) speakableChunks(text, 0, {final: true}).chunks.forEach(t => put(t));
    if (!n) drop(new Error("stopped"));   // stopped before the first sentence
    if (said) {
      // What of it isn't said, or in other words, comes when its last sentence is over.
      if (gen === this._fillGen && prev.part && !prev.part.done && prev.part.t.next === prev.part.to) prev.part.to = said.t.next = said.to;
      said.t.loading--;
      this._told.write(said.t, said.t.text);
    }
  }

  _enqueueSpeech(text, item) {
    if (!text) return;
    this._speakQ.push(item || {text});
    // In conversation mode, never START talking while he talks or inside
    // his end-of-turn window (turn-machine owns the floor); the queue plays
    // once the floor is free.
    if (this._conv && !tmCanSpeak(this._conv.tm)) return;
    if (this._listen && this._listen.utter) return;   // table mode: never talk over the table
    if (!this._speakingNow) this._drainSpeech();
  }

  _fetchSpeech(item) {
    if (!item.res) {
      const t0 = performance.now();
      item.res = fetch(this._voiceUrl + "/speak", {
        method: "POST", credentials: "same-origin",
        headers: {"Content-Type": "application/json"},
        // Where it is said decides whether it may be kept (kept_audio.py). Never while people talk among themselves.
        body: JSON.stringify({text: item.text, mode: this._listen ? this._listen.kind : this._conv ? "conv" : "ptt",
          ...(item.part ? {shown: this._told.shown(item.part)} : {})}),
      }).then(async (r) => {
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        const blob = await r.blob();
        return {blob, clip: r.headers.get("X-Voice-Clip"), t0, t1: performance.now(), ms: Number(r.headers.get("X-Voice-Ms")) || null,
          words: parseWords(r.headers.get("X-Voice-Words"))};
      });
      item.res.catch(() => {});
    }
    return item.res;
  }

  async _drainSpeech() {
    const gen = this._speakGen;
    const conv = this._conv;
    // Jason is talking: hold the queue (it drains when his utterance ends),
    // so playback can't pause the mic (iOS) or talk over him.
    if (conv && !tmCanSpeak(conv.tm)) return;
    if (this._listen && this._listen.utter) return;
    // WebKit (navigator.audioSession): an open mic plays replies through
    // the earpiece at call volume, so close it; the next press reopens it.
    // Conversation mode pauses it (keeping the AudioContext) and reopens
    // it once Alice is done.
    // Conversation mode never closes the mic for playback (barge-in).
    if (conv) this._convDispatch({type: "tts_started"});
    else if (this._listen) { if (this._listen.pauseForPlay) this._lsnPauseMic(); }
    else if (!this._rec && navigator.audioSession) this._releaseMic();
    this._speakingNow = true;
    this._stopBtn.hidden = false;
    if (conv) this._convPaint(); else this._whoSpeaks("she");
    while (this._speakQ.length && gen === this._speakGen) {
      const item = this._speakQ.shift();
      if (conv && !item.check) conv.playing = item;
      if (conv) conv.still = !!item.still;
      item.current = true;
      if (item.part) this._told.wait(item.part);
      let url = "";
      try {
        if (!this._conv) this._setVoiceStatus(this._rec ? this._voiceStatus.textContent : "Alice is speaking…");
        const res = await this._fetchSpeech(item);
        // Synthesise the next chunk while this one plays.
        if (this._speakQ.length) this._fetchSpeech(this._speakQ[0]);
        if (gen !== this._speakGen) break;
        url = URL.createObjectURL(res.blob);
        if (!this._audio) { this._audio = new Audio(); }
        const a = this._audio;
        await new Promise((resolve) => {
          const done = () => {
            if (res.clip) this._clipOutcome({clipId: res.clip}, a.ended ? "played" : "cut", "", Math.round((a.currentTime || 0) * 1000));
            a.removeEventListener("ended", done);
            a.removeEventListener("error", done);
            a.removeEventListener("ac-stop", done);
            a.removeEventListener("playing", onPlaying);
            resolve();
          };
          const onPlaying = () => {
            this._convFirstAudio(res);
            if (item.part && gen === this._speakGen) this._told.begin(item.part, a, res.words);
            if (conv && conv.sounds) conv.sounds.answer();
            if (conv && !item.check) conv.unheard.clear();      // he hears the answer to it
          };
          a.addEventListener("ended", done);
          a.addEventListener("error", done);
          a.addEventListener("ac-stop", done);
          a.addEventListener("playing", onPlaying, {once: true});
          a.src = url;
          this._applyDuck(a);
          const p = a.play();
          if (p && p.catch) p.catch((err) => {
            if (err && err.name === "NotAllowedError") {
              this._showComposerError("Tap the speaker button once so the browser lets Alice talk.");
            }
            done();
          });
        });
      } catch (err) {
        if (gen === this._speakGen && !item.still) this._showComposerError(`Couldn't speak the reply (${err.message || err}).`);
      } finally {
        if (url) URL.revokeObjectURL(url);
        item.current = false;
        if (item.part && gen === this._speakGen) this._told.end(item.part);     // also if it failed
        if (conv && conv.playing === item) { conv.playing = null; conv.said.push(item.text); }
      }
    }
    if (gen === this._speakGen) {
      this._speakingNow = false;
      if (!this._conv) this._whoSpeaks("nobody");
      this._readAloudDone();
      if (this._stopBtn) this._stopBtn.hidden = true;
      if (this._conv) this._convAfterSpeech();
      else if (this._listen) this._lsnAfterSpeech();
      else if (!this._rec && !this._voiceBusy) this._setVoiceStatus("");
    }
  }

  // Tentative barge-in (turn-machine duck / unduck): her voice drops to
  // CONV_DUCK_VOLUME until his clip's words confirm the interruption.
  // (No-op on iOS, see _applyDuck.) ``silent``: she pauses instead, and goes on
  // from the start of the sentence.
  _duckSpeech(on, silent = false) {
    const a = this._audio, held = this._ducked === "silent";
    this._ducked = on && silent ? "silent" : !!on;
    if (!a) return;
    if (on && silent) { try { a.pause(); a.currentTime = 0; } catch {} }
    else if (on) this._applyDuck(a);
    else {
      try { a.volume = 1; } catch {}
      if (held && this._speakingNow && a.paused) { const p = a.play(); if (p && p.catch) p.catch(() => a.dispatchEvent(new Event("ac-stop"))); }
    }
  }

  // iOS WebKit ignores HTMLMediaElement.volume (read-only, always 1): there
  // a duck does nothing and she keeps talking until his words confirm the
  // interruption. (It used to pause her instead, so any sound — a crying
  // baby — held her silent until its clip was transcribed.)
  _applyDuck(a) {
    try { a.volume = this._ducked ? CONV_DUCK_VOLUME : 1; } catch {}
  }

  // ``hold`` (conversation mode, he talks over her): what is left stays in the
  // queue, from the sentence she was in, until it is clear that he said something.
  _stopSpeaking({hold = false} = {}) {
    this._speakGen += 1;
    this._ducked = false;
    const a = this._audio, c = this._conv;
    if (hold && c && c.playing) {
      const words = c.playing.text.split(/\s+/);
      const part = a && a.duration ? Math.min(1, a.currentTime / a.duration) : 0;
      c.part = words.slice(0, Math.round(words.length * part)).join(" ");
      this._speakQ.unshift(c.playing);
    }
    if (this._told) this._told.hush();
    if (c) { c.playing = null; c.still = false; }
    if (!hold) { this._fillGen += 1; this._speakQ = []; }
    if (a) {
      try { a.volume = 1; } catch {}
      try { a.pause(); } catch {}
      a.dispatchEvent(new Event("ac-stop"));
    }
    const was = this._speakingNow;
    this._speakingNow = false;
    if (!this._conv) this._whoSpeaks("nobody");
    this._readAloudDone();
    if (this._stopBtn) this._stopBtn.hidden = true;
    if (this._conv) { if (was) this._convAfterSpeech(); }
    else if (this._listen) { if (was) this._lsnAfterSpeech(); }
    else if (this._voiceStatus && !this._rec && !this._voiceBusy) this._setVoiceStatus("");
  }

  // For whatever else on the page makes a sound (the console's Read aloud).
  stopSpeaking() { if (this._speakingNow) this._stopSpeaking(); }
  _whoSpeaks(who) {
    if (who === (this._whoSpoke || "nobody")) return;
    this._whoSpoke = who;
    this._emit("alice-chat-speaking", {who});
  }

  // ── conversation mode ──
  // Every turn-taking rule (endpointing, what cuts her off, barge-in,
  // the floor, which messages may speak) is a transition in
  // turn-machine.js. This section only feeds it events (VAD, STT, replies,
  // playback, taps) and carries out the effects it returns.
  // ``line``: the conversation on the server that he has just ended, and wants back.
  _convStart({resume = null, line = null} = {}) {
    const why = this._micWhyNot();
    if (why) { this._showComposerError(why); return; }
    if (this._rec) this._micStop(false);
    if (this._listen) this._lsnStop("conv");
    this._stopSpeaking();
    this._unlockAudio();        // inside the tap: lets replies auto-play (iOS)
    this._convHideToast();
    let pauses = null;
    try { pauses = JSON.parse(localStorage.getItem(TM_PAUSES_KEY) || "null"); } catch {}
    const c = {
      state: "starting", vad: vadInit(), ring: [], utter: null,
      // Word mode only once this session's socket is open (Undo resumes in VAD mode until then).
      tm: resume ? {...resume, words: false} : tmInit({at: performance.now(), pauses, windowDefaultMs: TM_WINDOW_CONV_MS}),
      timers: new Set(), verdicts: new Map(), replies: new Map(),
      turnClient: new Map(), clientTurn: new Map(),
      // Answering the present: what he said that nothing of an answer was heard to
      // (turn → text), turns she was told to stop thinking about, and what was heard
      // of the answer being spoken (whole pieces, then part of the one she was in).
      unheard: new Map(), stopped: new Set(), playing: null, said: [], part: "", done: new Set(),
      clipRes: new Map(), inflight: 0, idle: 0, metric: null, micPaused: false, note: "",
      lastEndAt: 0, muted: false,
      // She is looking something up: which turn, how many lines were said about it
      // (``stills``: in the whole conversation), and when there was last something to hear.
      since: Date.now(), looking: null, stills: 0, quietAt: performance.now(), still: false, stillTimer: 0,
      // Streaming STT (word mode): one socket per conversation, one open stream.
      ws: null, wsOpen: false, wantWords: false, stream: null, streamSeq: 0, finals: new Map(),
    };
    this._conv = c;
    if (line || (this._lineOn && !resume)) c.line = talkOnLine(this, c, line);
    c.stillTimer = setInterval(() => this._convStill(c), 500);
    // Headset mute (AirPods crown / stem) → togglemicrophone, where supported.
    const ms = globalThis.navigator && navigator.mediaSession;
    micSessionBind(ms, () => this._convSetMuted(!(this._conv && this._conv.muted)));
    micSessionActive(ms, true);
    this._convBtn.setAttribute("aria-pressed", "true");
    this._convBar.hidden = false;
    this._paintComposerTools();
    this._convArmIdle();
    this._convPaint();
    // The mic stays open while Alice talks, on every platform (iOS too):
    // echo cancellation + noise suppression + AGC on, so he can barge in
    // and nothing he says while she talks is lost.
    try { if (this._turnDebugEl) this._turnDebugEl.hidden = localStorage.getItem(TM_DEBUG_KEY) !== "1"; } catch {}
    this._convOpenMic();
    if (!c.line) this._convOwnEngine(c);
    this._emit("alice-chat-conversation", {on: true});
  }

  // The engine in this page, for whoever the one on the server isn't switched on for (conversation-line.js).
  _convOwnEngine(c) {
    this._convOpenStream(c);
    this._convSounds(c, "conversation");
  }

  // Is a conversation on the server's? Asked before he begins one: that can't wait for an answer.
  async _askForLine() {
    if (!this._voiceUrl) return;
    this._lineOn = await lineIsOn(`${this._voiceUrl}/conversation`).catch(() => null) === true;
    // What he says on a line, here, in the app or on a call: the answer is heard there, and never read aloud by a page
    // that is open as well (on an iPhone that would take the microphone from the app).
    if (this._lineOn && !this._byLine) {
      this._byLine = new Set();
      for (const el of this._log.querySelectorAll(".chat-bubble.jason")) if (el._row) this._saidOnLine(el._row);
    }
  }

  _saidOnLine(row) {
    const yes = !!this._byLine && String(row.client_id).startsWith("call-");
    if (yes) this._byLine.add(String(row.at));
    return yes;
  }

  // Small listening sounds ("mm-hm"), only where the console has switched them on for this
  // person and for this ``mode`` (listening-sounds.js, which says all there is to know about them).
  async _convSounds(c, mode) {
    if (!this._voiceUrl) return;
    try {
      const r = await fetch(`${this._voiceUrl}/listening?mode=${encodeURIComponent(mode)}`, {credentials: "same-origin"});
      const set = r.ok ? await r.json() : {};
      if (!set.module) return;
      const {ListeningSounds} = await import(new URL(set.module, location.href).href);
      if (this._conv === c) c.sounds = new ListeningSounds(set, () => this._mic && this._mic.ctx);
    } catch {}
  }

  // ── streaming STT (word mode, backend/stream_stt.py) ──
  // While he talks the audio streams to the server, which sends partial
  // transcripts about every 400 ms; the turn ends a window after the last
  // new word (turn-machine word mode), and the whole clip is re-transcribed
  // once for the message. No socket (old server, voice off) → VAD clips.
  _convOpenStream(c) {
    if (!this._voiceUrl || typeof WebSocket === "undefined") return;
    let ws;
    try {
      const u = new URL(this._voiceUrl + "/stream", location.href);
      u.protocol = u.protocol === "https:" ? "wss:" : "ws:";
      ws = new WebSocket(u.href);
    } catch { return; }
    ws.binaryType = "arraybuffer";
    c.ws = ws;
    ws.onopen = () => {
      if (this._conv !== c || c.ws !== ws) { try { ws.close(); } catch {} return; }
      c.wsOpen = true;
      if (!c.tm.utt && !c.utter) this._convWordsOn(c);
      else c.wantWords = true;
      this._convPaint();
    };
    ws.onmessage = (ev) => this._convStreamMsg(c, ev.data);
    ws.onclose = () => this._convStreamLost(c, ws);
    ws.onerror = () => this._convStreamLost(c, ws);
  }

  _convWordsOn(c) {
    c.tm = {...c.tm, words: true};
    c.wantWords = false;
  }

  _convStreamSend(c, s, chunk, rate) {
    s.chunks.push(chunk);                      // kept for the HTTP fallback
    if (!c.ws || !c.wsOpen) return;
    try { c.ws.send(pcm16(resampleTo(chunk, rate))); } catch {}
  }

  _convStreamMsg(c, data) {
    if (this._conv !== c) return;
    let m;
    try { m = JSON.parse(data); } catch { return; }
    if (m.type === "settings") {
      c.tm = {...c.tm, interrupt: m.interrupt};
      this._convIdleMs = convIdleMs(m.quiet_min);
      this._convArmIdle();
    }
    else if (m.type === "partial") {
      const s = c.stream;
      if (!s || s.id !== m.id) return;
      s.partials += 1;
      s.lastPartialAt = performance.now();
      if (c.sounds) m = c.sounds.words(m, s);
      const ev = tmPartialEvent(m, s);
      if (ev.spans.length) c.lastEndAt = ev.spans[ev.spans.length - 1][1];
      this._convDispatch(ev);
    } else if (m.type === "final") {
      const f = c.finals.get(m.id);
      if (!f) return;
      c.finals.delete(m.id);
      clearTimeout(f.timer);
      const res = voiceResult(m.result || {});
      if (c.sounds) res.text = c.sounds.final(res.text, m.id);
      this._convClipResult(c, f.start, res, res.speechS != null ? res.speechS * 1000 : f.speechMs, {words: true});
    } else if (m.type === "error") {
      const f = c.finals.get(m.id);
      if (f) this._convStreamFallback(c, f);
    }
  }

  // The socket died: what's streaming / awaiting its final pass goes
  // through /transcribe instead, and the rest of the session uses VAD clips.
  _convStreamLost(c, ws) {
    if (c.ws !== ws) return;
    c.ws = null;
    c.wsOpen = false;
    c.wantWords = false;
    if (this._conv !== c) return;
    const s = c.stream;
    c.stream = null;
    if (c.tm.words) this._convDispatch({type: "stream_lost"});
    if (s) this._convStreamFallback(c, s);
    for (const f of [...c.finals.values()]) this._convStreamFallback(c, f);
  }

  _convStreamFallback(c, s) {
    c.finals.delete(s.id);
    clearTimeout(s.timer);
    if (this._conv !== c || s.fellBack) return;
    s.fellBack = true;
    this._convClip(c, concatF32(s.chunks), s.rate, Math.max(s.speechMs || 0, CONV_MIN_SPEECH_MS),
      {start: s.start, prerollMs: s.prerollMs}, {trailMs: 0, cut: "stream-fallback"});
  }

  // A stream ended (final pass or dropped): the VAD must be able to open the
  // next one even if loudness (a breath) never dropped, and the next one
  // gets the last moment of this one as pre-roll.
  _convAfterStream(c, s) {
    const keep = Math.round(s.rate * CONV_PREROLL_MS / 1000);
    c.ring = trimPreroll(s.chunks.slice(-8), keep);
    c.vad = {...c.vad, inSpeech: false, onsetMs: 0, onE: 0, onF: 0};
  }

  _convFinalize(c, e) {
    const s = c.stream;
    if (!s || s.start !== e.capture_start) return;
    c.stream = null;
    this._convAfterStream(c, s);
    if (!c.ws || !c.wsOpen) { this._convStreamFallback(c, s); return; }
    c.finals.set(s.id, s);
    // The final pass is the full /transcribe pipeline; give up on the socket
    // after 20 s and post the clip instead.
    s.timer = setTimeout(() => { if (c.finals.has(s.id)) this._convStreamFallback(c, s); }, 20000);
    const meta = {mode: "conv", cut: "words", preroll_ms: s.prerollMs || 0,
                  speech_ms: Math.round(s.speechMs || 0), partials: s.partials};
    try { c.ws.send(JSON.stringify({type: "final", id: s.id, meta})); }
    catch { this._convStreamFallback(c, s); }
  }

  _convCancelStream(c, e) {
    const s = c.stream;
    if (!s || s.start !== e.capture_start) return;
    c.stream = null;
    this._convAfterStream(c, s);
    if (c.ws && c.wsOpen) { try { c.ws.send(JSON.stringify({type: "cancel", id: s.id})); } catch {} }
  }

  _convOpenMic() {
    const c = this._conv;
    if (!c) return;
    c.reopening = true;
    let p;
    try { p = this._openMic({aec: true}); } catch (err) { p = Promise.reject(err); }
    p.then(() => {
      c.reopening = false;
      if (this._conv !== c) return;
      if (c.state === "paused") c.state = "";
      c.micPaused = false;
      c.vad = vadInit();
      c.ring = [];
      this._convApplyMute(c);     // a reopened stream keeps the mute
      if (c.line) c.line.opened();
      this._convPaint();
    }).catch((err) => {
      c.reopening = false;
      if (this._conv !== c || (err && err.message === "mic closed")) return;
      // Reopening without a tap can fail on iOS (permission re-prompt
      // after a long pause, NotReadableError). One tap fixes it.
      if (c.everOpened) { c.micPaused = true; c.state = "paused"; this._convPaint(); return; }
      this._convStop("");
      this._showComposerError(micErrorText(err));
    });
    p.then(() => { c.everOpened = true; }, () => {});
  }

  // Mute: the track is disabled (silence at the source, and the browser's
  // mic indicator shows it) AND _convPcm drops every frame, so nothing
  // reaches VAD or STT. Conversation mode, Alice's playback and her pending
  // reply carry on. What he said before the press still goes: an
  // utterance in progress is cut there and transcribed.
  _convSetMuted(on) {
    const c = this._conv;
    if (!c || !!c.muted === !!on) return;
    c.muted = !!on;
    if (c.muted && c.utter) {
      const u = c.utter;
      c.utter = null;
      const at = performance.now();
      this._convDispatch({type: "vad_end", at});
      this._convClip(c, concatF32(u.chunks), u.rate, c.vad.speechMs, u, {trailMs: 0, cut: "mute"});
    }
    // Word mode: the open stream is cut here too (loudness ended now; it is
    // fed silence while muted, see _convPcm), so it ends on his last word.
    if (c.muted && c.stream) this._convDispatch({type: "vad_end", at: performance.now()});
    c.vad = vadInit();
    c.ring = [];
    this._convApplyMute(c);
    if (c.line) c.line.mute(c.muted);
    micSessionActive(globalThis.navigator && navigator.mediaSession, !c.muted);
    if (!c.muted) this._convArmIdle();
    this._convPaint();
  }

  _convApplyMute(c) {
    const mic = this._mic;
    if (!mic || !mic.stream || this._conv !== c) return;
    try { mic.stream.getAudioTracks().forEach(t => { t.enabled = !c.muted; }); } catch {}
  }

  _convResumeMic() {           // the bar / button, tapped in the "paused" state
    const c = this._conv;
    if (!c) return;
    c.state = "starting";
    this._unlockAudio();
    this._convOpenMic();
    this._convPaint();
  }

  // ── the machine ──
  _convDispatch(ev) {
    const c = this._conv;
    if (!c || c.line) return;
    const {st, effects} = tmStep(c.tm, {...ev, at: ev.at == null ? performance.now() : ev.at,
                                        busy: this._convAnswering(c)});
    c.tm = st;
    for (const e of effects) this._convEffect(c, e);
    if (this._conv === c) this._convPaint();
  }

  _convEffect(c, e) {
    switch (e.do) {
      case "arm": {
        const t = setTimeout(() => {
          c.timers.delete(t);
          if (this._conv === c) this._convDispatch({type: "window_elapsed"});
        }, Math.max(0, e.at - performance.now()) + 5);
        c.timers.add(t);
        break;
      }
      case "bubble": this._convBubble(c, e); break;
      case "send": this._convSend(c, e); break;
      case "cut":                                // nothing of the answer was heard: she needn't go on
        for (const turn of c.unheard.keys()) this._convStopTurn(c, turn);
        break;
      case "go_on": this._convGoOn(c); break;
      case "check":
        if (!this._convAnswering(c)) this._enqueueSpeech("Yes, I can hear you.", {text: "Yes, I can hear you.", check: true});
        break;
      case "play":
        if (this._speakQ.length && !this._speakingNow) this._drainSpeech();
        break;
      case "duck": this._duckSpeech(true, e.silent); break;
      case "unduck": this._duckSpeech(false); break;
      case "stop_tts":
        if (e.why === "floor") break;          // not started: the queue waits
        if (e.why === "barge-in") {
          this._stopSpeaking({hold: true});
          c.bargeIns = (c.bargeIns || 0) + 1;
        } else {
          this._convMuteReplies();
          this._stopSpeaking();
        }
        break;
      case "reply":
        if (e.key) c.verdicts.set(e.key, e.verdict);
        if (e.verdict === "superseded") this._convMarkSuperseded(e.key);
        break;
      case "end": this._convEnded(c, e); break;
      case "finalize": this._convFinalize(c, e); break;
      case "cancel_stream": this._convCancelStream(c, e); break;
      case "clips_dropped":
        for (const s of e.starts || []) {
          const res = c.clipRes.get(s);
          if (res) { this._clipOutcome(res, "dropped", e.why || ""); c.clipRes.delete(s); }
        }
        break;
      default: break;
    }
  }

  // His live bubble, one per utterance: "…" while he talks, the words so
  // far while he pauses (never styled like a sent message).
  _convBubble(c, e) {
    if (e.status === "dropped") { this._removeLiveBubble(e.utt); return; }
    const text = e.text ? (e.status === "hearing" || e.pending ? e.text + " …" : e.text) : "…";
    this._showLiveBubble(text, e.utt, {state: e.status});
  }

  _convSend(c, e) {
    const spokenOver = this._convOvertake(c);
    c.unheard.set(e.turn, e.text);
    const clientId = newClientId();
    c.turnClient.set(e.turn, clientId);
    c.clientTurn.set(clientId, e.turn);
    this._removeLiveBubble(e.utt);
    for (const s of e.starts || []) {
      const res = c.clipRes.get(s);
      if (res) this._clipOutcome(res, "sent", "");
    }
    // The echo's chip until the server's verdict replaces it.
    const idOn = (e.starts || []).some(s => (c.clipRes.get(s) || {}).speaker);
    const sp = !idOn ? null
      : e.confidence === "high" ? e.speaker
        : e.speaker && !["you", "unknown", "short", "multiple"].includes(e.speaker) && !e.speaker.includes(":")
          ? "probably:" + e.speaker : (e.speaker && e.speaker.includes(":") ? e.speaker : "unknown");
    this._voiceSentAt = Date.now() / 1000;
    // vad_ms = his end-of-turn window (STT runs inside it, so stt_ms ≈ 0).
    const now = performance.now();
    c.metric = {end_of_speech: c.lastEndAt || now, vad_end: now, stt_done: now,
                speech_ms: null, send_start: now};
    this._emit("alice-chat-voice", {text: e.text, speaker: sp, label: e.label});
    const single = e.tokens.length === 1 && !e.tokens[0].inherit;
    this._doSend(e.text, {input: "voice", clientId,
      voiceToken: single ? e.tokens[0].token : null,
      voiceTokens: single ? null : e.tokens, speaker: sp, voiceMode: "conversation", spokenOver})
      .then(() => { if (c.metric) c.metric.sent = performance.now(); });
  }

  // ── he speaks while she thinks or answers (rules: turn-machine.js) ──

  // Is part of an answer still to be said?
  _convAnswering(c) {
    return !!(c.playing || this._speakQ.some(i => !i.check) || this._convMidReply());
  }

  // ── she looks something up, and that takes a while ──
  // "Still looking." is only sound: no row, no part of her answer, and nothing of it
  // reaches her. It never begins while he is talking, and goes as soon as there is more.

  _convLooking(turn) {
    const c = this._conv;
    if (c && c.turnClient.size && !(c.looking && c.looking.turn === turn)) c.looking = {turn, said: 0};
  }

  // ``turn``: only if it is that one.
  _convLooked(turn = "") {
    const c = this._conv;
    if (!c || !c.looking || (turn && turn !== c.looking.turn)) return;
    c.looking = null;
    if (c.still) this._stopSpeaking();
  }

  _convStill(c) {
    if (this._conv !== c) return;
    const now = performance.now();
    if (this._speakingNow || this._speakQ.length) c.quietAt = now;
    if (!c.looking || !stillDue(now - c.quietAt, c.looking.said) || !tmCanSpeak(c.tm) || tmHearing(c.tm)) return;
    c.looking.said += 1;
    const text = STILL_LINES[c.stills++ % STILL_LINES.length];
    this._enqueueSpeech(text, {text, check: true, still: true});
  }

  // Nothing came of it: she carries on, with the sentence she was in.
  _convGoOn(c) {
    c.part = "";
    if (c.stopped.size && c.unheard.size) {     // her turn has been ended: the same words again
      const texts = [...c.unheard.values()], turn = Math.max(...c.unheard.keys());
      this._convMuteReplies();
      this._stopSpeaking();
      c.stopped.clear();
      const clientId = newClientId();
      c.turnClient.set(turn, clientId);
      c.clientTurn.set(clientId, turn);
      this._doSend(texts.pop(), {input: "voice", clientId, voiceMode: "conversation", spokenOver: {before: texts}});
    } else if (this._speakQ.length && !this._speakingNow) this._drainSpeech();
  }

  // He has said more: whatever she was thinking or saying is over. What she has to
  // know about it for the one answer that follows.
  _convOvertake(c) {
    this._convLooked();
    c.quietAt = performance.now();
    const about = {before: [...c.unheard.values()]};
    const cutOff = this._convAnswering(c);
    const heard = [...c.said, c.part].filter(Boolean).join(" ");
    if (cutOff) about.heard = heard ? heard + " …" : "";
    const last = Math.max(0, ...c.turnClient.keys());
    if (last && (cutOff || c.unheard.has(last))) this._convStopTurn(c, last, about.heard);
    if (cutOff && !heard) for (const key of c.verdicts.keys()) if (!c.done.has(key)) this._convMarkSuperseded(key);
    for (const key of c.verdicts.keys()) c.done.add(key);
    this._convMuteReplies();
    if (cutOff) this._stopSpeaking();
    c.said = [];
    c.part = "";
    c.unheard.clear();
    c.stopped.clear();
    return about;
  }

  // She needn't think about that message any more. A backend that can't end a turn
  // says so; that answer then comes too late to be spoken.
  _convStopTurn(c, turn, heard = "") {
    if (c.stopped.has(turn)) return;
    c.stopped.add(turn);
    fetch(this._endpoint.replace(/\/+$/, "") + "/cut", {
      method: "POST", credentials: "same-origin", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({client_id: c.turnClient.get(turn), heard}),
    }).catch(() => {});
  }

  _rowElByClient(cid) {
    if (!cid || !this._log) return null;
    for (const el of this._log.querySelectorAll(".chat-bubble.jason")) {
      if (el._row && el._row.client_id === cid) return el;
    }
    return null;
  }

  // A reply to a turn he abandoned by carrying on: collapsed, never spoken.
  _convMarkSuperseded(key) {
    if (key && this._told) this._told.release(key);
    const d = key && this._drafts.get(key);
    if (d) this._collapseSuperseded(d.el);
    for (const el of this._log.querySelectorAll(".chat-bubble.alice")) {
      if (el._row && (draftKeyOf(el._row) || spokenKey(el._row)) === key) this._collapseSuperseded(el);
    }
  }

  _collapseSuperseded(el) {
    el.classList.add("reply-superseded");
  }

  // Every rendered row passes through here (stored, echo, or swapped):
  // conversation-mode styling, and "the backend took his message in".
  _convDecorateRow(el, row) {
    if (!el || !row) return;
    if (row.from === "jason") {
      if (row.continues_text && !this._contPass) {   // history: hide the bubble it grew from
        this._contPass = true;
        queueMicrotask(() => { this._contPass = false; this._hideContinued(); });
      }
      const c = this._conv;
      if (this._saidOnLine(row) && c && c.line) c.line.onHeard("");
      if (!c || !row.client_id) return;
      const turn = c.clientTurn.get(row.client_id);
      if (turn && !row._pending && !row.queued) this._convDispatch({type: "turn_ingested", turn});
    } else if (row.from === "alice" && this._elsewhere && !el.parentNode && !this._conv) {
      this._holdBack(el, row.text, row.kind !== "status" && !isSilentText(row.text));
    } else if (row.from === "alice" && this._conv) {
      const line = this._conv.line, t = this._toldOf(row) || line && this._lineHolds(row);
      if (t) {
        t.el = el;
        this._told.retext(t, String(row.text || ""));
        if (line) {
          if (!t.row && !t.held) line.hold(t);
          t.row = String(row.id);
          line.words.stored(t);
        }
        this._drawSaid(t);
      }
      const v = this._conv.verdicts.get(draftKeyOf(row) || spokenKey(row));
      if (v === "superseded") this._collapseSuperseded(el);
    }
  }

  // A continuation row (his message carried on after a pause) replaces the
  // bubble it grew from: hide the nearest earlier message with that text.
  // Runs after a render batch (history pages prepend, so order isn't known
  // when a row is made).
  _hideContinued() {
    const all = [...this._log.querySelectorAll(".chat-bubble.jason")];
    all.forEach((el, i) => {
      const prev = el._row && el._row.continues_text;
      if (!prev) return;
      for (let j = i - 1; j >= 0; j--) {
        const r = all[j]._row;
        if (r && String(r.text || "").trim() === prev.trim()) { all[j].classList.add("superseded"); break; }
      }
    });
  }

  // ── her words when she says them (as-said.js) ──

  // The message with this key is going to be spoken: from now on it comes with her voice.
  _asSaid(key, text) {
    if (!this._told) {
      const still = globalThis.matchMedia && matchMedia("(prefers-reduced-motion: reduce)");
      const ear = this.shadowRoot.querySelector(".said-lines");
      const line = (text) => { const p = document.createElement("p"); p.textContent = ttsSource(text); ear.appendChild(p); };
      this._told = new AsSaid({draw: t => this._drawSaid(t), line, calm: () => !!(still && still.matches),
        held: () => this._ducked === "silent"});
    }
    const t = this._told.open(key, text);
    if (!t.el) {
      const d = this._drafts.get(key);
      t.el = d ? d.el : [...this._log.querySelectorAll(".chat-bubble.alice")].reverse()
        .find(el => el._row && (draftKeyOf(el._row) || spokenKey(el._row)) === key);
      this._drawSaid(t);
    }
    return t;
  }

  // ``line``: the conversation on the server says her words itself (HerWords). They belong to the message with that id, which
  // as a rule is stored only after she has said it: until then it stands there as a draft.
  _toldOf(row) {
    const all = this._told;
    return all && (all.get(draftKeyOf(row) || spokenKey(row)) || all.get(lineKey(row.id)));
  }
  _lineSays(id, text, from) {
    if (id.startsWith("say-")) return null;                 // a greeting, "still looking": it isn't in the chat
    const k = lineKey(id), head = text.trim().slice(0, 40);
    let t = this._told && [...this._told.all.values()].find(t => t.row === id || t.key === k || t.held && !t.row && head && t.text.trim().startsWith(head));
    if (t) return t;
    if ([...this._log.querySelectorAll(".chat-bubble.alice")].some(el => el._row && String(el._row.id) === id)) return null;
    if (!this._drafts.has(k)) this._newDraft(k, k, true);
    t = this._asSaid(k, text);
    t.next = from;
    t.upto = Math.max(from, this._drafts.get(k).text.length);      // after End and Undo: what stood there stays
    this._drawSaid(t);
    return t;
  }
  // An answer to what he said on the line, before she says it: nothing of it yet.
  _lineHolds(row) {
    const c = this._conv;
    if (!row.id || row.kind !== "reply" || row.written || row.cut || isSilentText(row.text) || !this._byLine
        || !this._byLine.has(String(row.in_reply_to)) || (parseAt(row.at) || 0) * 1000 < c.since) return null;
    const t = this._asSaid(lineKey(row.id), String(row.text || ""));
    t.held = true;
    c.line.hold(t);
    return t;
  }
  // The conversation is over, or another has begun: this is the chat again. What she was going to say and never said isn't
  // in it; if it is stored, it comes from there.
  _lineOver() {
    for (const [k, d] of [...this._drafts]) {
      if (!d.line) continue;
      const t = this._told && this._told.get(k);
      if (t) d.text = t.text = t.text.slice(0, t.upto);
      if (t && !t.upto) { this._told.all.delete(k); this._dropDraft(k); } else d.el.removeAttribute("aria-busy");
    }
    if (this._told) this._told.releaseAll();
  }

  // What can be seen of it. A screen reader gets whole sentences, each when she begins it.
  _drawSaid(t) {
    const d = this._drafts.get(t.key), el = t.el = d ? d.el : t.el, body = el && el.querySelector(".body");
    if (!body) return;
    const stick = this._stickToBottom || isNearBottom(this._log, STICK_THRESHOLD_PX);
    el.classList.toggle("as-said", !t.whole);
    el.classList.toggle("nothing-yet", !t.whole && !t.upto);
    if (!t.whole) el.removeAttribute("aria-busy");
    if (!t.whole) body.setAttribute("aria-hidden", "true");
    keepSelection(this._shadow, () => {
      body.innerHTML = renderBody(t.whole ? t.text : visible(t.text, t.upto), this._marked);
      fixLinks(body, this.linkFixer);
    }, body);
    if (t.whole) body.removeAttribute("aria-hidden");
    if (stick) this._log.scrollTop = this._log.scrollHeight;
    this._updateJump();
  }

  // The phone app has the conversation, and this page is open in it: ``full`` is her answer, ``said`` its
  // beginning that was heard, both empty while she thinks. Nothing here is ahead of her voice. null: she isn't speaking.
  saying(x) {
    this._elsewhere = x ? {full: String(x.full || ""), said: String(x.said || "").length} : null;
    for (const d of this._drafts.values()) { d.dirty = true; }
    if (this._drafts.size) this._scheduleDraftPaint();
    for (const el of [...this._log.children].reverse()) {
      if (el.classList.contains("jason")) break;
      if (el._row && el._row.from === "alice") this._holdBack(el, el._row.text);
    }
    for (const el of this._log.querySelectorAll(".as-said")) if (!this._elsewhere && el._row) this._holdBack(el, el._row.text);
  }

  // True: only a part of it can be seen, and that is drawn.
  // ``live``: it is being written, or came just now. Until the app has it too, nothing of it can be seen.
  _holdBack(el, text, live = false) {
    text = String(text || "");
    const x = this._elsewhere, was = el.classList.contains("as-said");
    let upto = text.length;
    if (x) {
      const head = (s) => s.trim().slice(0, 40), full = head(x.full);
      const at = full && text.trim().startsWith(full) ? 0 : x.full.indexOf(head(text));    // it may only have its beginning
      if (at >= 0) upto = Math.max(0, x.said - at); else if (live || was) upto = 0;
    }
    if (upto < text.length || was) this._drawSaid({key: "", el, text, upto, whole: upto >= text.length});
    return upto < text.length;
  }

  _convAfterSpeech() {
    const c = this._conv;
    if (!c) return;
    c.quietUntil = performance.now() + CONV_REOPEN_GRACE_MS;
    this._convDispatch({type: "tts_ended", more: this._convMidReply()});
    this._convArmIdle();
  }

  // A streamed reply Alice is still writing, with part of it already
  // spoken: the gap between its sentences is still "speaking".
  _convMidReply() {
    const c = this._conv;
    if (!c || !this._working) return false;
    for (const r of c.replies.values()) if (r.next > 0 && !r.muted) return true;
    return false;
  }

  // Interrupted (barge-in / stop / superseded): the rest of the replies
  // being streamed right now is shown but not spoken.
  _convMuteReplies() {
    const c = this._conv;
    if (c) for (const r of c.replies.values()) r.muted = true;
  }

  _convUserStop() {
    if (this._conv && this._conv.line) { this._stopSpeaking(); this._conv.line.tap(); }
    else if (this._conv) this._convDispatch({type: "user_stop_tap"});
    else { this._convMuteReplies(); this._stopSpeaking(); }
  }

  // End: no confirm. The mode stops at once and a toast offers Undo for
  // TM_UNDO_MS; Undo resumes with the same turn state (and his pauses).
  _convEnd() {
    const line = this._conv && this._conv.line;
    if (!line) { if (this._conv) this._convDispatch({type: "end_tap"}); return; }
    // She waits meanwhile, and hears nothing; without Undo it is over then.
    this._conv.line = null;
    line.interrupted(true);
    this._convStop("off");
    this._convShowToast("Conversation ended", () => this._convStart({line}), TM_UNDO_MS, () => line.bye());
  }

  _convEnded(c, e) {
    const tm = c.tm;
    this._convStop("off");
    this._convShowToast("Conversation ended", () => {
      const r = tmStep(tm, {type: "undo", at: performance.now()});
      if (r.effects.some(x => x.do === "resume")) this._convStart({resume: r.st});
    }, Math.max(0, e.undoUntil - performance.now()));
  }

  // ``onGone``: he didn't take it.
  _convShowToast(text, onUndo, ms, onGone = null) {
    const t = this._convToast;
    if (!t) return;
    clearTimeout(this._convToastTimer);
    t.querySelector(".conv-toast-text").textContent = text;
    t._undo = onUndo;
    t._gone = onGone;
    t.hidden = false;
    this._convToastTimer = setTimeout(() => this._convHideToast(), ms);
  }

  _convHideToast() {
    clearTimeout(this._convToastTimer);
    const t = this._convToast, gone = t && t._gone;
    if (t) { t.hidden = true; t._undo = t._gone = null; }
    if (gone) gone();
  }

  _convStop(reason) {
    const c = this._conv;
    if (!c) return;
    for (const t of c.timers) clearTimeout(t);
    clearInterval(c.stillTimer);
    if (c.sounds) c.sounds.close();
    if (c.line) c.line.bye();
    this._askForLine();
    // Never lose a heard utterance on the way out: what's transcribed goes.
    const u = c.tm.utt;
    if (c.ws) { const ws = c.ws; c.ws = null; try { ws.close(); } catch {} }
    for (const f of c.finals.values()) clearTimeout(f.timer);
    if (u && u.status === "open" && reason !== "off") {
      const text = c.tm.words ? tmUttLiveText(u) : tmUttText(u);
      if (text) this._doSend(text, {input: "voice", voiceMode: "conversation"});
    }
    try { localStorage.setItem(TM_PAUSES_KEY, JSON.stringify(tmPausesOf(c.tm))); } catch {}
    this._conv = null;
    this.shadowRoot.querySelector(".said-lines").replaceChildren();
    this._lineOver();
    clearTimeout(c.idle);
    const ms = globalThis.navigator && navigator.mediaSession;
    micSessionBind(ms, null);
    micSessionActive(ms, false);
    this._stopSpeaking();
    this._releaseMic();
    if (this._keepCtx) { try { this._keepCtx.close(); } catch {} this._keepCtx = null; }
    this._removeLiveBubble();
    this._convBtn.setAttribute("aria-pressed", "false");
    this._convBar.hidden = true;
    this._convBar.dataset.state = "";
    if (this._turnDebugEl) this._turnDebugEl.hidden = true;
    this._paintComposerTools();
    this._setVoiceStatus("");
    const msg = {
      idle: `Conversation ended after ${quietText(this._convIdleMs)} of quiet.`,
      hidden: "Conversation ended (tab hidden).",
      typed: "Conversation ended (you typed).",
    }[reason];
    if (msg) this._setVoiceStatus(msg);
    this._emit("alice-chat-conversation", {on: false, reason});
  }

  _convArmIdle() {
    const c = this._conv;
    if (!c) return;
    clearTimeout(c.idle);
    if (!this._convIdleMs || c.line) return;      // switched off: only he ends it
    c.idle = setTimeout(() => {
      if (this._conv !== c) return;
      // Still mid-exchange (Alice working / talking, Jason talking): wait.
      if (c.muted || c.utter || c.stream || c.tm.utt || c.inflight || this._speakingNow
          || (c.tm.alice.state === "thinking" && this._working)) {
        this._convArmIdle();
        return;
      }
      this._convStop("idle");
    }, this._convIdleMs);
  }

  _convState() {
    const c = this._conv;
    if (!c) return "";
    if (c.state === "paused") return "paused";
    if (c.line) {
      const st = this._speakingNow ? "speaking" : c.line.view;
      return st === "listening" && !(this._mic && this._mic.live) ? "starting" : st;
    }
    const tm = c.tm;
    // Ducked under a possible barge-in: she is still talking, and the bar
    // must stay the stop target.
    if (this._speakingNow && tm.tentative) return "speaking";
    if (tmHearing(tm)) return "hearing";
    if (this._speakingNow || tm.alice.state === "speaking" || this._convMidReply()) return "speaking";
    if (tm.utt && tm.utt.status === "open") return "pausing";
    if (c.inflight || tm.alice.state === "thinking" || tm.alice.state === "reply_queued") return "thinking";
    if (c.muted) return "muted";
    if (c.micPaused || !this._mic || !this._mic.live) return "starting";
    return "listening";
  }

  _convPaint() {
    const c = this._conv;
    if (!c || !this._convBar) return;
    const st = this._convState();
    if (c.state !== "paused") c.state = st;
    this._convBar.dataset.state = st;
    this._whoSpeaks(st === "speaking" ? "she" : st === "hearing" || st === "pausing" ? "they" : "nobody");
    let label = convLabel(st, {soft: c.unheard.size > 0});
    if (c.note && st === "listening") label += ` · ${c.note}`;
    this._convLabelEl.textContent = label;
    this._convMain.setAttribute("aria-label", st === "speaking" ? "Stop Alice speaking" : label);
    this._convMain.disabled = !["speaking", "paused", "waiting", "taken"].includes(st);
    if (this._convMuteBtn) {
      this._convMuteBtn.setAttribute("aria-pressed", c.muted ? "true" : "false");
      this._convMuteBtn.setAttribute("aria-label", c.muted ? "Unmute microphone" : "Mute microphone");
      this._convMuteBtn.querySelector("span").textContent = c.muted ? "Unmute" : "Mute";
    }
    this._setVoiceStatus("");
    if (this._turnDebugEl && !this._turnDebugEl.hidden) this._turnDebugEl.textContent = tmDebug(c.tm);
  }

  _convPcm(mic, chunk) {
    const c = this._conv;
    if (!c || c.micPaused) return;
    if (c.line) { c.line.sound(chunk, mic.rate); return; }
    if (c.muted) {              // muted: nothing he says reaches VAD / STT
      // An open word-mode stream is fed silence, so the recogniser's coverage
      // keeps moving and his turn ends on his last word before the press
      // (without it the stream would wait for audio until unmute).
      if (c.stream && c.tm.words) {
        this._convPcmWords(c, mic, new Float32Array(chunk.length), {...c.vad, inSpeech: false}, null);
      }
      return;
    }
    const frameMs = chunk.length / mic.rate * 1000;
    // While Alice plays (and CONV_REOPEN_GRACE_MS after: the room still
    // rings with her last word) the VAD needs a higher bar and a sustained
    // ≥300 ms run: her own audio leaking past the canceller must not count.
    const playing = this._speakingNow || performance.now() < (c.quietUntil || 0);
    // While an interruption is undecided, cut clips short (and end them on
    // a shorter pause) so their transcript — which decides it — comes back
    // fast; the rest of what he says is the next clip of the same utterance.
    // Noise (a crying baby) is cut short too: each short clip that comes back
    // wordless keeps the room "noisy" (turn-machine TM_NOISE_HOLD_MS).
    const tent = !!c.tm.tentative || (c.unheard.size > 0 && !c.tm.over) || tmNoisy(c.tm);
    if (c.wantWords && !c.tm.utt && !c.utter && c.wsOpen) this._convWordsOn(c);
    const words = !!c.tm.words;
    const {st, event} = vadStep(c.vad, frameDb(chunk), frameMs, {playing,
      flat: frameFlatness(chunk, mic.rate),   // in speech too: a breath is silence
      // Word mode: the VAD only finds onsets (and quiet, for wordless
      // streams); a stream is never cut by loudness.
      maxMs: words ? Infinity : tent ? CONV_TENTATIVE_CUT_MS : undefined,
      endSilenceMs: !words && tent ? CONV_TENTATIVE_END_SILENCE_MS : undefined});
    c.vad = st;
    if (c.sounds) c.sounds.frame(c.tm, st, chunk, frameMs, {talking: this._speakingNow || !!this._speakQ.length, noisy: tmNoisy(c.tm)});
    if (words) { this._convPcmWords(c, mic, chunk, st, event); return; }
    if (event === "start") {
      const preroll = c.ring.reduce((a, x) => a + x.length, 0);
      const start = performance.now() - st.speechMs;
      c.utter = {chunks: [...c.ring, chunk], rate: mic.rate, start, echo: playing,
                 prerollMs: Math.round(preroll / mic.rate * 1000)};
      c.ring = [];
      c.note = "";
      clearTimeout(c.idle);
      this._convDispatch({type: "vad_start", at: start});
      return;
    }
    if (c.utter) {
      c.utter.chunks.push(chunk);
      if (event === "end") {
        const u = c.utter;
        c.utter = null;
        // Trailing silence beyond CONV_TRAIL_KEEP_MS is just upload time.
        const drop = Math.max(0, Math.round((st.silenceMs - CONV_TRAIL_KEEP_MS) * mic.rate / 1000));
        const pcm = concatF32(u.chunks);
        const clip = drop ? pcm.subarray(0, Math.max(0, pcm.length - drop)) : pcm;
        const endedAt = performance.now() - st.silenceMs;   // last voiced frame
        c.lastEndAt = endedAt;
        this._convDispatch({type: "vad_end", at: endedAt});
        this._convClip(c, clip, mic.rate, st.speechMs, u, {
          trailMs: Math.min(st.silenceMs, CONV_TRAIL_KEEP_MS), cut: "vad"});
      }
      return;
    }
    c.ring = trimPreroll([...c.ring, chunk], Math.round(mic.rate * CONV_PREROLL_MS / 1000));
  }

  _convPcmWords(c, mic, chunk, st, event) {
    // A stream the machine no longer has as an open clip would swallow every
    // later word (its partials are ignored, no new stream ever opens): close
    // it, so the next onset opens a fresh one. The machine says so itself
    // (cancel_stream); this keeps a missed case from making the mode deaf.
    if (c.stream && !tmStreamOpen(c.tm, c.stream.start)) {
      this._convCancelStream(c, {capture_start: c.stream.start});
      st = c.vad;               // _convAfterStream reset the VAD: an onset can open the next stream
    }
    const s = c.stream;
    // No partial for CONV_STREAM_STALL_MS on an open stream: the server is
    // stuck; drop the socket (→ /transcribe fallback, VAD clips from here on).
    if (s && c.wsOpen && performance.now() - (s.lastPartialAt || s.openedAt) > CONV_STREAM_STALL_MS) {
      try { c.ws.close(); } catch {}
      this._convStreamLost(c, c.ws);
      return;
    }
    if (s) {
      this._convStreamSend(c, s, chunk, mic.rate);
      if (st.inSpeech) s.speechMs = (s.speechMs || 0) + chunk.length / mic.rate * 1000;
    }
    if (event === "start") {
      const start = performance.now() - st.speechMs;
      if (!s) {
        const chunks = [...c.ring, chunk];
        const n = chunks.reduce((a, x) => a + x.length, 0);
        const ns = {id: `s${++c.streamSeq}-${Math.round(start)}`, start, rate: mic.rate, openedAt: performance.now(),
                    t0: performance.now() - n / mic.rate * 1000, chunks: [], partials: 0,
                    prerollMs: Math.round((n - chunk.length) / mic.rate * 1000), speechMs: st.speechMs};
        c.stream = ns;
        c.ring = [];
        if (c.ws && c.wsOpen) { try { c.ws.send(JSON.stringify({type: "start", id: ns.id, eager: !!this._speakingNow})); } catch {} }
        for (const x of chunks) this._convStreamSend(c, ns, x, mic.rate);
      }
      c.note = "";
      clearTimeout(c.idle);
      this._convDispatch({type: "vad_start", at: start});
      return;
    }
    if (event === "end") this._convDispatch({type: "vad_end", at: performance.now() - st.silenceMs});
    if (!c.stream) c.ring = trimPreroll([...c.ring, chunk], Math.round(mic.rate * CONV_PREROLL_MS / 1000));
  }

  // One VAD segment → /transcribe → clip_transcribed. Segments of one
  // utterance are transcribed on their own and stitched by capture start
  // (turn-machine), so a slow head can't land after its tail.
  async _convClip(c, pcm, rate, speechMs, u, seg) {
    const at = u.start;
    if (speechMs < CONV_MIN_SPEECH_MS) {        // a cough, a door
      this._convDispatch({type: "clip_transcribed", capture_start: at, text: "", noise: true});
      return;
    }
    c.inflight += 1;
    this._convPaint();
    let res = null;
    try {
      res = await this._transcribe(pcm, rate, {mode: "conv", speech_ms: Math.round(speechMs),
        preroll_ms: u.prerollMs || 0, trail_ms: Math.round(seg.trailMs || 0), cut: seg.cut || "vad"});
    } catch (err) {
      if (this._conv === c) this._showComposerError(`Transcription failed: ${err.message || err}`);
      if (mayBeAuthFailure(err)) this._authCheck({force: true});
    }
    c.inflight -= 1;
    if (this._conv !== c) return;
    this._convClipResult(c, at, res, speechMs);
  }

  // A clip's transcript (VAD clip, or a stream's final pass) → clip_transcribed.
  _convClipResult(c, at, res, speechMs, {words = false} = {}) {
    const text = res ? res.text : "";
    const sp = res && res.speaker;
    let noise = !res || !!res.noise || !text || transcriptVerdict(text, {speechMs}).action === "drop";
    if (res && sp && sp.ignored) { noise = true; this._clipOutcome(res, "dropped", "not-a-person"); }
    else if (res && noise) this._clipOutcome(res, "dropped", res.noise ? "noise" : "empty");
    if (res && !noise) c.clipRes.set(at, res);
    const who = tmSpeakerOf(sp);
    if (c.sounds && !noise) c.sounds.who(who);
    this._convDispatch({type: "clip_transcribed", capture_start: at, text: noise ? "" : text, noise,
      speaker: who.speaker, confidence: who.confidence, token: res && res.voiceToken,
      clip: res && res.clipId,
      // Word mode: partials already said whether he trailed off; the final
      // pass must not stretch a turn that has ended.
      ...(words ? {} : {unfinished: !noise && awaitsMore(text)})});
  }

  // Tell the server's clip log what became of a clip (sent / dropped /
  // …). Best-effort; never blocks the UI.
  // ``heardMs``: how much of something she said was played.
  _clipOutcome(res, outcome, reason, heardMs) {
    const id = res && res.clipId;
    if (!id || !this._voiceUrl) return;
    try {
      fetch(`${this._voiceUrl}/clips/${encodeURIComponent(id)}/outcome`, {
        method: "POST", credentials: "same-origin", keepalive: true,
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({outcome, reason: String(reason || "").slice(0, 80), heard_ms: heardMs}),
      }).catch(() => {});
    } catch {}
  }

  // Which Alice messages may speak is the machine's call (reply to his
  // current turn: yes; status posts, worker milestones, a superseded
  // turn's answer: no). The verdict per message key is sticky once it's
  // "show" / "superseded".
  _convVerdict(c, key, kind, turn = 0) {
    const v = c.verdicts.get(key);
    if (v === "show" || v === "superseded") return v;
    this._convDispatch({type: "reply_arrived", kind, key, ...(turn ? {turn} : {})});
    return c.verdicts.get(key) || "show";
  }

  // Which of his turns a stored reply answers, when the backend says:
  // status-site ``in_reply_to`` (his row's ``at``), podman-exec
  // ``in_reply_to_id`` (his row's id). 0 = unknown (the machine infers it).
  _convReplyTurn(c, row) {
    const at = row.in_reply_to, id = row.in_reply_to_id;
    if (!at && !id) return 0;
    for (const el of this._log.querySelectorAll(".chat-bubble.jason")) {
      const r = el._row;
      if (r && r.client_id && ((id && r.id === id) || (at && String(r.at) === String(at)))) {
        return c.clientTurn.get(r.client_id) || 0;
      }
    }
    return 0;
  }

  // Live replies: speak each sentence as soon as the draft completes it.
  _convOnDraft(key, text) {
    const c = this._conv;
    if (c && c.line && !isSilentText(text) && !(this._told && this._told.get(key))) {
      const t = this._asSaid(key, text);       // she is still writing it, and it is said by the server
      t.held = true;
      c.line.hold(t);
    }
    if (!c || c.line || !this._voiceSentAt || !key) return;
    let r = c.replies.get(key);
    if (!r) { r = {next: 0, src: ""}; c.replies.set(key, r); }
    if (r.muted) return;
    const res = draftSpeech(text, r.next);   // prose now; list/table blocks once they end
    if (!res.items.length && c.verdicts.has(key)) return;
    const v = this._convVerdict(c, key, "reply");
    if (v !== "speak") { r.muted = true; return; }
    if (!res.items.length) { if (!isSilentText(text)) this._asSaid(key, text); return; }
    const t = this._asSaid(key, text), from = r.next;
    this._told.write(t, text);
    r.next = res.next;
    r.src = text.slice(0, r.next);
    this._convGotReply();
    this._speakDraftItems(res, t, from);
  }

  _convOnReply(row) {
    const c = this._conv;
    if (!c || c.line || !row) return;
    const key = draftKeyOf(row) || spokenKey(row);
    const plain = () => { if (this._told) this._told.release(key); };      // not said: it stands there at once
    if (!shouldSpeakRow(row, {speakOn: true, voiceSentAt: this._voiceSentAt, spoken: this._spoken})) { plain(); return; }
    const kind = row.kind === "status" || row.kind === "reply" ? row.kind : undefined;
    const r = c.replies.get(key);
    const v = this._convVerdict(c, key, kind, this._convReplyTurn(c, row));
    this._spoken.add(spokenKey(row));
    if (v === "superseded") { this._convMarkSuperseded(key); return; }
    if (v !== "speak") { plain(); return; }
    this._convLooked();
    let from = 0;
    if (r) {
      c.replies.delete(key);
      if (r.muted) { if (this._told && this._told.get(key)) this._told.write(this._told.get(key), row.text, true); return; }
      // The stored text normally extends the streamed draft; if it was
      // reworded, carry on from where they still agree.
      from = Math.min(r.next, commonPrefixLen(String(row.text || ""), r.src));
      if (from < r.next) from = r.next;
    }
    this._convGotReply();
    const t = this._asSaid(key, row.text);
    this._told.retext(t, row.text);
    if (from === 0) this._speakMessage(row.text, spokenKey(row), "", {t, from: 0, to: row.text.length});
    else this._speakDraftItems(draftSpeech(row.text, from, {final: true, first: false}), t, from);
    this._told.write(t, row.text, true);
  }

  // ``t``, ``from``: the message on the screen, and where in it they begin (as-said.js).
  _speakDraftItems({items, ends}, t, from) {
    for (const [n, it] of items.entries()) {
      if (it.block != null) this._speakMessage(it.block, "", it.context, {t, from: t.text.indexOf(it.block, from), to: ends[n]});
      else this._enqueueSpeech(it.text, {text: it.text, part: this._told.add(t, ends[n])});
      from = ends[n];
    }
  }

  _convGotReply() {
    const c = this._conv;
    this._convArmIdle();
    if (c.metric && !c.metric.reply) c.metric.reply = performance.now();
  }

  _toggleTurnDebug() {
    const el = this._turnDebugEl;
    if (!el) return;
    el.hidden = !el.hidden || !this._conv;
    try { localStorage.setItem(TM_DEBUG_KEY, el.hidden ? "" : "1"); } catch {}
    this._convPaint();
  }

  // First audio of the reply to the last utterance: record the breakdown.
  _convFirstAudio(res) {
    const c = this._conv;
    const m = c && c.metric;
    if (!m || !m.reply || m.audio) return;
    m.audio = performance.now();
    const r = (x) => (x == null ? null : Math.round(x));
    const out = {
      total_ms: r(m.audio - m.end_of_speech),        // end of speech → first audio
      vad_ms: r(m.vad_end - m.end_of_speech),         // end-of-turn silence wait
      stt_ms: r(m.stt_done - m.vad_end),              // upload + STT round trip
      stt_server_ms: r(m.stt_server_ms),
      send_ms: r((m.sent || m.reply) - m.send_start), // POST /api/chat
      alice_ms: r(m.reply - m.send_start),            // send → first speakable text
      tts_ms: r(res.t1 - res.t0),                     // first chunk synth round trip
      tts_server_ms: r(res.ms),
      tts_wait_ms: r(m.audio - m.reply),              // reply text → audio playing
      speech_ms: m.speech_ms,
    };
    c.metric = null;
    this._voiceMetrics.push(out);
    if (this._voiceMetrics.length > 50) this._voiceMetrics.shift();
    this._emit("alice-chat-voice-metrics", out);
    try { console.info("alice-chat voice latency", JSON.stringify(out)); } catch {}
  }

  // A provisional "what I'm hearing" bubble at the end of the log; the
  // transcript replaces it as a normal (voice-tagged) message.
  // One provisional bubble per utterance (``key``): a second utterance
  // heard while the first is still transcribing gets its own, so Jason
  // sees every one of them was heard.
  _showLiveBubble(text, key = "", {after = null, state = ""} = {}) {
    if (!this._liveBubbles) this._liveBubbles = new Map();
    let el = this._liveBubbles.get(key);
    if (el && after && el.previousElementSibling !== after && after.parentNode === this._log) after.after(el);
    if (!el) {
      el = document.createElement("div");
      el.className = "chat-bubble jason voice-live";
      el.setAttribute("part", "voice-live");
      const body = document.createElement("div");
      body.className = "body";
      el.appendChild(body);
      el.dataset.utter = key;
      if (after && after.parentNode === this._log) after.after(el);
      else this._log.appendChild(el);
      this._liveBubbles.set(key, el);
      this._repin();
    }
    el.firstChild.textContent = text;
    if (state) el.dataset.state = state;
  }

  _removeLiveBubble(key = null) {
    if (!this._liveBubbles) return;
    for (const [k, el] of [...this._liveBubbles]) {
      if (key === null || k === key) { el.remove(); this._liveBubbles.delete(k); }
    }
  }

  // ── voice modes picker (Conversation / Table / Transcribe) ──
  // One sheet (the message-actions sheet's shell). Conversation keeps its
  // own one-tap button; Table and Transcribe start from here.
  _modeBtn(title, desc, onClick, action) {
    const b = this._btn("", "mode-item", onClick, action);
    const t = document.createElement("b");
    t.textContent = title;
    const d = document.createElement("span");
    d.textContent = desc;
    b.append(t, d);
    return b;
  }

  _openModeSheet() {
    if (this._sheetEl) this._sheetEl.classList.remove("selected");
    this._sheetEl = null;
    this._sheetRow = null;
    this._shadow.querySelector(".sheet-excerpt").textContent = "Voice modes";
    const L = this._listen;
    const items = [];
    if (L && L.kind === "table") {
      items.push(this._modeBtn("End table mode", `Stop listening to the ${L.label} table.`,
        () => { this._closeMenu(); this._lsnStop("off"); }, "mode-table-end"));
    }
    items.push(this._modeBtn("Conversation", "Hands-free: talk with Alice, she answers out loud.",
      () => { this._closeMenu(); if (!this._conv) this._convStart(); }, "mode-conv"));
    if (L && L.kind === "fireside") {
      items.push(this._modeBtn("Wrap up the talk", "Alice closes with a short summary; then save or discard.",
        () => { this._closeMenu(); this._firesideWrap(L); }, "mode-fireside-end"));
    }
    items.push(this._modeBtn("Table", "Alice listens to your game and weighs in on rules questions.",
      () => this._tableSetupSheet(), "mode-table"));
    items.push(this._modeBtn("Fireside", "Sit down together for a talk. Alice listens and says something when it helps. Private.",
      () => this._firesideSetupSheet(), "mode-fireside"));
    const live = this._tx && this._tx.doc && this._tx.doc.status === "live";
    items.push(this._modeBtn(live ? "Transcribe (open)" : "Transcribe",
      "Open mic → a running transcript, cleaned up, with a summary and margin notes.",
      () => { this._closeMenu(); this._txPick(); }, "mode-transcript"));
    items.push(this._modeBtn("Transcripts…", "Saved transcripts: reopen, resume, download.",
      () => { this._closeMenu(); this._txShowSessions(); }, "mode-transcripts"));
    items.push(this._btn("Cancel", "", () => this._closeMenu(), "cancel"));
    this._sheetBody(...items);
    this._sheetBackdrop.hidden = false;
    const first = this._sheetBackdrop.querySelector(".sheet-btn");
    if (first) first.focus({preventScroll: true});
  }

  _tableSetupSheet() {
    this._shadow.querySelector(".sheet-excerpt").textContent = "Table mode · which game?";
    const start = (id, label) => { this._closeMenu(); this._tableStart(id, label); };
    const items = TABLE_GAMES.filter(g => g.id !== "other")
      .map(g => this._btn(g.label, "", () => start(g.id, g.label), "game-" + g.id));
    items.push(this._btn("Other…", "", () => {
      const input = document.createElement("input");
      input.type = "text";
      input.className = "sheet-input";
      input.placeholder = "Which game? (e.g. Pathfinder 2e, Catan)";
      input.maxLength = 60;
      const go = () => { const v = input.value.trim(); if (v) start("other", v); };
      input.addEventListener("keydown", (e) => { if (e.key === "Enter") go(); });
      this._sheetBody(input, this._btn("Start table mode", "primary", go, "game-start"),
        this._btn("Cancel", "", () => this._closeMenu(), "cancel"));
      input.focus();
    }, "game-other"));
    items.push(this._note("Alice stays quiet unless someone says “Alice, …” or a rules question "
      + "comes up. Answers are text only; turn on read-aloud in the table bar."));
    items.push(this._btn("Cancel", "", () => this._closeMenu(), "cancel"));
    this._sheetBody(...items);
  }

  // ── open mic: table mode + transcript mode ──
  // Same capture as conversation mode (warm Web Audio mic, energy VAD with
  // pre-roll, /transcribe with Silero + Parakeet + speaker ID + per-word
  // diarization), but nothing is sent per utterance: each clip becomes
  // speaker-labelled lines handed to the mode (L.sink), in the order they
  // were spoken. Clips still transcribing when the mode stops are still
  // delivered (transcript mode never loses what was heard).
  _lsnStart(kind, opts = {}) {
    const why = this._micWhyNot();
    if (why) { this._lsnError(kind, why); return null; }
    if (this._conv) this._convStop("");
    if (this._listen) this._lsnStop("");
    if (this._rec) this._micStop(false);
    this._stopSpeaking();
    this._unlockAudio();
    const pauseForPlay = pausesMicForPlayback({
      hasAudioSession: !!navigator.audioSession,
      maxTouchPoints: navigator.maxTouchPoints || 0,
      ua: navigator.userAgent || "",
    });
    const L = {
      kind, pauseForPlay, vad: vadInit(), ring: [], utter: null, seq: 0, next: 1,
      ready: new Map(), inflight: 0, micPaused: false, paused: false,
      lastSpeechEnd: performance.now(), speechMs: 0, err: "", ...opts,
    };
    this._listen = L;
    this._paintComposerTools();
    this._lsnOpenMic();
    return L;
  }

  _lsnOpenMic() {
    const L = this._listen;
    if (!L) return;
    L.reopening = true;
    let p;
    try { p = this._openMic({aec: !L.pauseForPlay}); } catch (err) { p = Promise.reject(err); }
    p.then(() => {
      L.reopening = false;
      if (this._listen !== L) return;
      L.micPaused = false;
      L.paused = false;
      L.err = "";
      L.vad = vadInit();
      L.ring = [];
      L.everOpened = true;
      this._lsnPaint();
    }).catch((err) => {
      L.reopening = false;
      if (this._listen !== L || (err && err.message === "mic closed")) return;
      L.micPaused = true;
      L.paused = true;
      L.err = micErrorText(err);
      this._lsnPaint();
    });
    this._lsnPaint();
  }

  _lsnPcm(mic, chunk) {
    const L = this._listen;
    if (!L || L.micPaused) return;
    const frameMs = chunk.length / mic.rate * 1000;
    const playing = this._speakingNow || performance.now() < (L.quietUntil || 0);
    const db = frameDb(chunk);
    const {st, event} = vadStep(L.vad, db, frameMs, {playing, maxMs: LISTEN_MAX_UTTER_MS});
    L.vad = st;
    if (event === "start") {
      L.seq += 1;
      const preroll = L.ring.reduce((a, x) => a + x.length, 0);
      L.utter = {chunks: [...L.ring, chunk], rate: mic.rate, seq: L.seq, echo: playing,
                 prerollMs: Math.round(preroll / mic.rate * 1000), dbSum: db, dbN: 1};
      L.ring = [];
      this._lsnPaint();
      return;
    }
    if (L.utter) {
      L.utter.chunks.push(chunk);
      if (Number.isFinite(db)) { L.utter.dbSum += db; L.utter.dbN += 1; }
      if (event === "end") {
        const u = L.utter;
        L.utter = null;
        const drop = Math.max(0, Math.round((st.silenceMs - CONV_TRAIL_KEEP_MS) * mic.rate / 1000));
        const pcm = concatF32(u.chunks);
        const clip = drop ? pcm.subarray(0, Math.max(0, pcm.length - drop)) : pcm;
        L.lastSpeechEnd = performance.now() - st.silenceMs;
        this._lsnClip(L, clip, mic.rate, st.speechMs, u, st.silenceMs >= CONV_END_SILENCE_MS ? "vad" : "max");
        if (this._speakQ.length && !this._speakingNow) this._drainSpeech();
      }
      return;
    }
    L.ring = trimPreroll([...L.ring, chunk], Math.round(mic.rate * CONV_PREROLL_MS / 1000));
  }

  // One VAD segment → lines, delivered strictly in spoken order.
  async _lsnClip(L, pcm, rate, speechMs, u, cut) {
    if (speechMs < CONV_MIN_SPEECH_MS) { this._lsnDeliver(L, u.seq, null); return; }
    L.speechMs += speechMs;
    L.inflight += 1;
    this._lsnPaint();
    let res = null;
    try {
      res = await this._transcribe(pcm, rate, {mode: L.kind, speech_ms: Math.round(speechMs),
        preroll_ms: u.prerollMs || 0, cut});
    } catch (err) {
      L.err = `Transcription failed: ${err.message || err}`;
      if (mayBeAuthFailure(err)) this._authCheck({force: true});
    }
    L.inflight -= 1;
    const text = res ? res.text : "";
    let lines = null;
    if (res && !res.noise && transcriptVerdict(text).action !== "drop") {
      this._clipOutcome(res, "transcribed", L.kind);
      const at = new Date().toISOString();
      const clipDb = u.dbN && Number.isFinite(u.dbSum) ? u.dbSum / u.dbN : null;
      const aff = Array.isArray(res.affect) ? res.affect : null;   // fireside clips only
      lines = splitClipMs(clipLines(text, res.speaker), speechMs)
        .map((l, i, all) => ({...l, at, echo: !!u.echo, db: clipDb,
          ...(aff && aff.length === all.length && aff[i] ? {affect: aff[i]} : {})}));
    } else if (res) {
      this._clipOutcome(res, "dropped", res.noise ? "noise" : "empty");
    }
    this._lsnDeliver(L, u.seq, lines);
    this._lsnPaint();
  }

  _lsnDeliver(L, seq, lines) {
    L.ready.set(seq, lines);
    while (L.ready.has(L.next)) {
      const ls = L.ready.get(L.next);
      L.ready.delete(L.next);
      L.next += 1;
      if (ls && ls.length && L.sink) L.sink(ls);
    }
  }

  // iOS: the open mic would route Alice's read-aloud answer to the earpiece,
  // so it is closed while she talks (what was being said is still kept).
  _lsnPauseMic({user = false} = {}) {
    const L = this._listen;
    if (!L || L.micPaused) return;
    L.micPaused = true;
    if (user) L.paused = true;
    const u = L.utter;
    L.utter = null;
    if (u) this._lsnClip(L, concatF32(u.chunks), u.rate, L.vad.speechMs || 0, u, "mic-paused");
    this._releaseMic({keepCtx: !user});
    this._lsnPaint();
  }

  _lsnAfterSpeech() {
    const L = this._listen;
    if (!L) return;
    L.quietUntil = performance.now() + CONV_REOPEN_GRACE_MS;
    if (L.micPaused && !L.paused) {
      clearTimeout(L.reopenTimer);
      L.reopenTimer = setTimeout(() => {
        if (this._listen === L && L.micPaused && !L.paused && !this._speakingNow) this._lsnOpenMic();
      }, CONV_REOPEN_GRACE_MS + 5);
    }
    this._lsnPaint();
  }

  _lsnResume() {              // a tap: reopen a paused mic
    const L = this._listen;
    if (!L) return;
    this._unlockAudio();
    L.paused = false;
    this._lsnOpenMic();
  }

  _lsnStop(reason) {
    const L = this._listen;
    if (!L) return;
    const u = L.utter;
    L.utter = null;
    // Never lose what was being said as it stopped (transcript mode).
    if (u && L.kind === "transcript") this._lsnClip(L, concatF32(u.chunks), u.rate, L.vad.speechMs || 0, u, "stop");
    this._listen = null;
    this._paintComposerTools();
    clearTimeout(L.reopenTimer);
    clearTimeout(L.classifyTimer);
    clearTimeout(L.nameTimer);
    clearTimeout(L.quietTimer);
    clearTimeout(L.dangerTimer);
    clearTimeout(L.safetyTimer);
    if (L.kind !== "fireside" || reason !== "wrap") this._stopSpeaking();
    this._releaseMic();
    if (this._keepCtx) { try { this._keepCtx.close(); } catch {} this._keepCtx = null; }
    if (L.kind === "table") this._tableEnded(L, reason);
    else if (L.kind === "fireside") this._firesideEnded(L, reason);
    else this._txPaint();
    this._emit("alice-chat-listen", {kind: L.kind, on: false, reason});
  }

  _lsnHidden() {
    const L = this._listen;
    if (!L) return;
    if (L.kind === "table") this._lsnStop("hidden");
    else if (L.kind === "fireside") { this._lsnPauseMic({user: true}); L.note = "the tab was hidden"; this._firesidePaint(); }
    else { this._lsnPauseMic({user: true}); L.note = "paused: the tab was hidden"; this._txPaint(); }
  }

  _lsnState(L = this._listen) {
    if (!L) return "";
    if (L.paused) return "paused";
    if (L.utter) return "hearing";
    if (this._speakingNow) return "speaking";
    if (L.micPaused || !this._mic || !this._mic.live) return "starting";
    return "listening";
  }

  _lsnPaint() {
    const L = this._listen;
    if (!L) return;
    if (L.kind === "table") this._tablePaint();
    else if (L.kind === "fireside") this._firesidePaint();
    else this._txPaint();
  }

  _lsnError(kind, msg) {
    if (kind === "transcript" && this._txStateEl) {
      this._txOpenView();
      this._txStateEl.textContent = msg;
    } else {
      this._showComposerError(msg);
    }
  }

  // ── table mode ──
  // A stored table-mode message: "🎲 game · why · N lines" (expands to the
  // whole window) with the last line or two — usually the question — shown.
  _tableMsgEl(tm, title = "") {
    const box = document.createElement("div");
    box.className = "table-msg";
    const det = document.createElement("details");
    const sum = document.createElement("summary");
    const n = tm.lines.length;
    sum.textContent = title
      ? `${title}${n ? ` · ${n} line${n === 1 ? "" : "s"}` : ""}`
      : `Table · ${tm.game}${tm.trigger ? " · " + tm.trigger : ""} · ${n} line${n === 1 ? "" : "s"} of table talk`;
    const groups = groupLines(tm.lines);
    const mk = (gs) => gs.map(g => {
      const d = document.createElement("div");
      d.className = "tl-line";
      if (g.speaker) {
        const b = document.createElement("b");
        b.textContent = g.speaker + ": ";
        d.appendChild(b);
      }
      d.appendChild(document.createTextNode(g.text));
      return d;
    });
    const all = document.createElement("div");
    all.className = "tl-lines";
    all.append(...mk(groups));
    det.append(sum, all);
    const last = document.createElement("div");
    last.className = "tl-last";
    last.append(...mk(groups.slice(-2)));
    det.addEventListener("toggle", () => { last.hidden = det.open; });
    box.append(det, last);
    return box;
  }

  _tableStart(game, label) {
    const L = this._lsnStart("table", {
      game, label, lines: [], sentUpto: 0, lastAskAt: 0, askedAt: 0, tts: false,
      box: null, classifying: false, verdict: "",
    });
    if (!L) return;
    L.sink = (lines) => this._tableAdd(L, lines);
    this._tableBar.hidden = false;
    this._tableBar.dataset.kind = "table";
    this._tableBar.querySelector(".tb-pill").hidden = true;
    this._tableBar.querySelector(".table-ask").textContent = "Ask";
    this._tableBar.querySelector(".table-end").textContent = "End";
    this._tableBar.querySelector(".table-tts").setAttribute("aria-pressed", "false");
    this._tablePaint();
    this._emit("alice-chat-listen", {kind: "table", on: true, game, label});
  }

  _tableEnded(L, reason) {
    this._tableBar.hidden = true;
    this._tableBar.dataset.state = "";
    if (L.box && !L.lines.slice(L.sentUpto).length) { L.box.remove(); }
    else if (L.box) L.box.classList.add("ended");
    const msg = {hidden: "Table mode ended (tab hidden).", ptt: "Table mode ended (push-to-talk).",
                 conv: "Table mode ended (conversation mode)."}[reason];
    this._setVoiceStatus(msg || "");
  }

  _tableAdd(L, lines) {
    if (this._listen !== L) return;     // heard just before End: the mode is gone
    L.lines.push(...lines);
    this._tableRenderLive(L);
    // Talking over Alice's read-aloud answer still counts when it names her;
    // only the classifier ignores what was heard while she was audible (echo).
    const named = lines.find(l => addressesAlice(l.text));
    const fresh = lines.filter(l => !l.echo || l === named);
    if (!fresh.length) return;
    if (named) {
      clearTimeout(L.nameTimer);
      if (addressedOnly(named.text) && fresh[fresh.length - 1] === named) {
        // "Alice?" on its own: the question is the next thing said.
        L.nameWait = true;
        L.nameTimer = setTimeout(() => {
          if (this._listen === L && L.nameWait) { L.nameWait = false; this._tableAsk(L, "name"); }
        }, TABLE_NAME_WAIT_MS);
        this._tablePaint();
        return;
      }
      L.nameWait = false;
      this._tableAsk(L, "name");
      return;
    }
    if (L.nameWait) {
      L.nameWait = false;
      clearTimeout(L.nameTimer);
      this._tableAsk(L, "name");
      return;
    }
    this._tableScheduleClassify(L, TABLE_CLASSIFY_DEBOUNCE_MS);
  }

  _tableScheduleClassify(L, ms) {
    clearTimeout(L.classifyTimer);
    L.classifyTimer = setTimeout(() => this._tableClassify(L), ms);
  }

  async _tableClassify(L) {
    if (this._listen !== L || L.asking) return;
    if (L.utter) { this._tableScheduleClassify(L, TABLE_CLASSIFY_DEBOUNCE_MS); return; }
    const cool = TABLE_COOLDOWN_MS - (performance.now() - L.lastAskAt);
    if (L.lastAskAt && cool > 0) { this._tableScheduleClassify(L, cool + 50); return; }
    if (L.classifying) { L.classifyAgain = true; return; }
    const fresh = L.lines.slice(L.sentUpto).filter(l => !l.echo);
    if (!fresh.length) return;
    L.classifying = true;
    let verdict = null;
    try {
      const r = await fetch(this._voiceUrl + "/table/classify", {
        method: "POST", credentials: "same-origin", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({game: L.game, game_label: L.label,
          lines: tableWindow(L.lines, L.sentUpto, {max: 12, context: 3}).map(l => ({speaker: l.speaker, text: l.text}))}),
      });
      if (r.ok) verdict = await r.json();
    } catch {}
    L.classifying = false;
    if (this._listen !== L) return;
    L.verdict = verdict ? (verdict.rules ? "rules" : verdict.via) : "error";
    this._emit("alice-chat-table-verdict", {verdict});
    if (verdict && verdict.rules) { this._tableAsk(L, "rules"); return; }
    if (L.classifyAgain) { L.classifyAgain = false; this._tableScheduleClassify(L, 0); }
  }

  // Send the recent window to Speaking (one turn), framed for the game.
  async _tableAsk(L, trigger) {
    if (this._listen !== L || L.asking) return;
    const win = tableWindow(L.lines, L.sentUpto);
    if (!win.length) return;
    clearTimeout(L.classifyTimer);
    L.sentUpto = L.lines.length;
    L.lastAskAt = performance.now();
    L.askedAt = Date.now() / 1000;
    L.asking = true;
    this._tableRenderLive(L);
    this._tablePaint();
    try {
      await this._doSend(tableMessage({gameLabel: L.label, trigger, lines: win}), {voiceMode: "table", reply: null, about: null});
    } finally {
      L.asking = false;
      this._tablePaint();
    }
  }

  _tableOnReply(row) {
    const L = this._listen;
    if (!L || !row || row.from !== "alice") return;
    // An answer that landed while read-aloud was off is never read out later
    // (turning it on means "from now on").
    if (!L.tts) { this._spoken.add(spokenKey(row)); return; }
    if (!shouldSpeakRow(row, {speakOn: true, voiceSentAt: L.askedAt, spoken: this._spoken, slackSec: 0})) return;
    this._spoken.add(spokenKey(row));
    this._speakMessage(row.text, spokenKey(row));
  }

  _tablePaint() {
    const L = this._listen;
    const bar = this._tableBar;
    if (!bar || !L || L.kind !== "table") return;
    let st = this._lsnState(L);
    if (st === "listening" && (L.asking || (this._working && L.askedAt))) st = "thinking";
    bar.dataset.state = st;
    const txt = {
      starting: "Starting mic…",
      listening: L.nameWait ? "Listening · go on, I'm listening" : "Listening for rules questions",
      hearing: "Hearing the table…",
      thinking: "Alice is checking the rules…",
      speaking: "Reading Alice's answer",
      paused: L.err ? `Mic paused (${L.err})` : "Mic paused",
    }[st] || "";
    bar.querySelector(".table-label").textContent = `${L.label} · ${txt}`;
    bar.querySelector(".table-resume").hidden = st !== "paused";
    bar.querySelector(".table-ask").disabled = !L.lines.slice(L.sentUpto).length || !!L.asking;
    this._setVoiceStatus("");
  }

  // The table talk since Alice last answered: one compact, collapsible block
  // kept at the end of the thread (never a bubble per utterance).
  _tableRenderLive(L) {
    let box = L.box;
    if (!box) {
      box = document.createElement("div");
      box.className = "table-live";
      box.setAttribute("part", "table-live");
      const det = document.createElement("details");
      const sum = document.createElement("summary");
      const lines = document.createElement("div");
      lines.className = "tl-lines";
      det.append(sum, lines);
      const last = document.createElement("div");
      last.className = "tl-last";
      box.append(det, last);
      L.box = box;
    }
    const since = L.lines.slice(L.sentUpto);
    const groups = groupLines(since);
    box.hidden = !groups.length;
    box.querySelector("summary").textContent = L.kind === "fireside"
      ? `Your talk · ${since.length} line${since.length === 1 ? "" : "s"}`
        + (L.sentUpto ? " since Alice last spoke" : "") + " · not saved"
      : `Table talk · ${since.length} line${since.length === 1 ? "" : "s"}`
        + (L.sentUpto ? " since Alice last answered" : "");
    const fill = (el, gs) => el.replaceChildren(...gs.map(g => {
      const d = document.createElement("div");
      d.className = "tl-line";
      const b = document.createElement("b");
      b.textContent = g.speaker + ": ";
      d.append(b, document.createTextNode(g.text));
      return d;
    }));
    fill(box.querySelector(".tl-lines"), groups);
    fill(box.querySelector(".tl-last"), groups.slice(-2));
    box.querySelector(".tl-last").hidden = box.querySelector("details").open;
    if (!box._wired) {
      box._wired = true;
      box.querySelector("details").addEventListener("toggle", () => {
        box.querySelector(".tl-last").hidden = box.querySelector("details").open;
      });
    }
    if (this._log && (box.parentNode !== this._log || box !== this._log.lastChild)) this._log.appendChild(box);
    this._repin();
  }

  // ── fireside mode (Alice sits in on a talk between people) ──
  // Same open mic as table mode. Silent by default: the diarized
  // talk stays in this tab only (one "Your talk" block, never stored),
  // and Alice gets a turn only when named / Ask, or when
  // `${voice-url}/fireside/decide` (rolling window → prefilter → local model,
  // with a growing cooldown) says it would help to speak up now. Each turn
  // carries the window + talk-time stats + the decider's reason + fireside
  // framing (firesideMessage). Read-aloud is on by default, never over
  // someone mid-utterance. A look for danger goes beside all of it and before
  // all of it (_firesideDanger). Wrap up → a closing pass, then Save summary or
  // Discard (rewinds the talk out of the chat and Alice's context).
  _firesideSetupSheet() {
    this._shadow.querySelector(".sheet-excerpt").textContent = "Fireside · who's here?";
    const mk = (v, ph) => {
      const i = document.createElement("input");
      i.type = "text";
      i.className = "sheet-input";
      i.value = v;
      i.placeholder = ph;
      i.maxLength = 40;
      return i;
    };
    const a = mk("Person A", "First name");
    const b = mk("Person B", "Second name");
    a.dataset.field = "person-a";
    b.dataset.field = "person-b";
    // Only once the server says it has this mode: one from before it (the page
    // is updated first, the console restarts after) would keep the clips.
    const start = this._btn("Start the talk", "primary", () => go(), "fireside-start");
    start.disabled = true;
    const wait = this._note("");
    wait.hidden = true;
    const go = () => {
      if (start.disabled) return;
      const p = [a.value.trim(), b.value.trim()].filter(Boolean);
      if (!p.length || (p.length === 2 && p[0].toLowerCase() === p[1].toLowerCase())) return;
      this._closeMenu();
      this._firesideStart(p);   // one name: a 1:1 talk
    };
    b.addEventListener("keydown", (e) => { if (e.key === "Enter") go(); });
    this._firesideNames([a, b]).then((ok) => {
      start.disabled = !ok;
      wait.hidden = ok;
      wait.textContent = ok ? "" : "Fireside isn't available right now. Alice may just be updating: try again in a minute.";
    });
    this._sheetBody(a, b,
      this._note("Alice opens briefly, then mostly listens. She speaks up only when it helps "
        + "(a point was missed, it's heating up, one of you is doing all the talking), or when you "
        + "say “Alice, …” or tap Ask. She reads her answers aloud."),
      this._note("Private: your talk stays in this tab; only the moments Alice speaks up go to her, "
        + "and no audio is kept. At the end, Save summary or Discard (removes the talk from this "
        + "chat and from Alice's context). Nothing goes to her memory unless you save."),
      wait, start,
      this._btn("Cancel", "", () => this._closeMenu(), "cancel"));
    a.focus();
  }

  // The household's own names, from the console's local settings. A field
  // someone has typed in meanwhile stays as it is. False: the server doesn't
  // have this mode.
  async _firesideNames(inputs) {
    const before = inputs.map(i => i.value);
    try {
      const r = await fetch(this._voiceUrl + "/fireside/names", {credentials: "same-origin"});
      const names = r.ok ? (await r.json()).names : null;
      if (!Array.isArray(names)) return false;
      if (inputs.every((el, i) => el.value === before[i])) {
        inputs.forEach((el, i) => { el.value = String(names[i] || ""); });
      }
      return true;
    } catch { return false; }
  }

  _firesideStart(names) {
    if (this._firesideDone) this._firesideDone = null;
    const L = this._lsnStart("fireside", {
      names, lines: [], sentUpto: 0, lastAskAt: 0, askedAt: 0, tts: true, box: null,
      interventions: 0, newSince: 0, deciding: false, verdict: "", dbs: [], rows: [],
      startedAt: performance.now(),
      mode: names.length === 1 ? "solo" : "auto", instructions: [], aliceRecent: [], background: [],
      dangerUpto: 0, dangerTimer: null, dangerBusy: false, safety: null, stopped: false,
    });
    if (!L) return;
    L.sink = (lines) => this._firesideAdd(L, lines);
    const bar = this._tableBar;
    bar.hidden = false;
    bar.dataset.kind = "fireside";
    bar.querySelector(".tb-pill").hidden = false;
    bar.querySelector(".table-ask").textContent = "Ask";
    bar.querySelector(".table-ask").title = "Bring Alice in now";
    bar.querySelector(".table-end").textContent = "Wrap up";
    bar.querySelector(".table-tts").setAttribute("aria-pressed", "true");
    this._firesidePaint();
    this._emit("alice-chat-listen", {kind: "fireside", on: true, names});
    this._firesideWarm();
    this._firesideAsk(L, "open");
  }

  // Fire-and-forget: has the server load the speech-emotion model now, so
  // the first clip's affect isn't lost to the GPU worker's cold start.
  _firesideWarm() {
    if (!this._voiceUrl) return;
    try {
      fetch(this._voiceUrl + "/fireside/warm", {method: "POST", credentials: "same-origin"}).catch(() => {});
    } catch {}
  }

  _firesideAdd(L, lines) {
    if (this._listen !== L) return;
    // Loudness relative to this talk's own median clip (raised voices).
    for (const l of lines) {
      if (Number.isFinite(l.db) && !l.echo) L.dbs.push(l.db);
    }
    L.dbs = L.dbs.slice(-40);
    const base = L.dbs.length >= 4 ? median(L.dbs) : null;
    for (const l of lines) l.loud = base != null && Number.isFinite(l.db) && l.db >= base + FIRESIDE_LOUD_DB;
    L.lines.push(...lines);
    this._tableRenderLive(L);
    const named = lines.find(l => firesideAddressed(l.text));
    const fresh = lines.filter(l => !l.echo || l === named);
    if (!fresh.length) return;
    this._firesideArmQuiet(L);
    this._firesideArmDanger(L);
    if (named) {
      clearTimeout(L.nameTimer);
      if (addressedOnly(named.text) && fresh[fresh.length - 1] === named) {
        L.nameWait = true;    // "Alice?" alone: the question is the next thing said
        L.nameTimer = setTimeout(() => {
          if (this._listen === L && L.nameWait) { L.nameWait = false; this._firesideAsk(L, "respond"); }
        }, TABLE_NAME_WAIT_MS);
        this._firesidePaint();
        return;
      }
      L.nameWait = false;
      this._firesideAsk(L, "respond");
      return;
    }
    if (L.nameWait) {
      L.nameWait = false;
      clearTimeout(L.nameTimer);
      this._firesideAsk(L, "respond");
      return;
    }
    L.newSince += fresh.length;
    // A rolling window, not every fragment.
    if (L.newSince >= (L.mode === "solo" ? 1 : FIRESIDE_MIN_NEW_LINES)) this._firesideScheduleDecide(L, FIRESIDE_DECIDE_DEBOUNCE_MS);
  }

  _firesideArmQuiet(L) {
    clearTimeout(L.quietTimer);
    L.quietTimer = setTimeout(() => {
      if (this._listen === L) this._firesideDecide(L, {quiet: true});
    }, FIRESIDE_QUIET_CHECK_MS);
  }

  _firesideScheduleDecide(L, ms) {
    clearTimeout(L.classifyTimer);
    L.classifyTimer = setTimeout(() => this._firesideDecide(L), ms);
  }

  async _firesideDecide(L, {quiet = false} = {}) {
    if (this._listen !== L || L.asking) return;
    // Never while someone is talking, Alice's turn is running or she's audible.
    if (L.utter || this._working || this._speakingNow) {
      this._firesideScheduleDecide(L, FIRESIDE_DECIDE_DEBOUNCE_MS);
      return;
    }
    const floor = FIRESIDE_CLIENT_FLOOR_MS - (performance.now() - L.lastAskAt);
    if (L.lastAskAt && floor > 0 && L.mode !== "solo") { this._firesideScheduleDecide(L, floor + 50); return; }
    if (L.deciding) { L.decideAgain = true; return; }
    const win = firesideDecideLines(L.lines, L.sentUpto);
    if (!win.some(l => l.fresh)) return;
    const history = firesideHistory(L.lines, win.length);
    L.deciding = true;
    L.newSince = 0;
    const looked = L.dangerUpto;
    L.dangerUpto = L.lines.length;      // the decider looks for danger too
    let v = null;
    try {
      const r = await fetch(this._voiceUrl + "/fireside/decide", {
        method: "POST", credentials: "same-origin", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({
          lines: win, history, names: L.names, interventions: L.interventions,
          since_last_s: L.lastAskAt ? (performance.now() - L.lastAskAt) / 1000 : null,
          quiet_s: quiet ? Math.max(0, (performance.now() - L.lastSpeechEnd) / 1000) : 0,
          session: this._firesideSession(L),
        }),
      });
      if (r.ok) v = await r.json();
    } catch {}
    L.deciding = false;
    if (this._listen !== L) return;
    if (!v || v.danger_check === "pending") {   // it didn't, or didn't wait for it
      L.dangerUpto = Math.min(L.dangerUpto, looked);
      this._firesideDanger(L);
    }
    L.verdict = v ? v.action : "error";
    if (v && typeof v.affect === "string") L.voice = v.affect;
    if (v && v.session) {     // the server's read of who's here (memory only)
      L.mode = v.session.mode === "solo" ? "solo" : "group";
      L.instructions = Array.isArray(v.session.instructions) ? v.session.instructions : [];
      L.background = Array.isArray(v.session.background) ? v.session.background : [];
      this._firesidePaint();
    }
    this._emit("alice-chat-fireside-verdict", {verdict: v});
    if (v && v.action === "safety") { this._firesideSafety(L, v); return; }
    if (v && v.speak && !L.utter) { this._firesideAsk(L, v.action, v); return; }
    if (L.decideAgain) { L.decideAgain = false; this._firesideScheduleDecide(L, 0); }
  }

  // New speech gets a look for danger within FIRESIDE_DANGER_MS, also where
  // the decider doesn't run: one line only, her floor, a turn by name. Not
  // put off by more speech; lines the decider has seen meanwhile are done.
  _firesideArmDanger(L) {
    if (L.dangerTimer) return;
    L.dangerTimer = setTimeout(() => { L.dangerTimer = null; this._firesideDanger(L); }, FIRESIDE_DANGER_MS);
  }

  async _firesideDanger(L) {
    if (this._listen !== L || L.dangerBusy) return;
    const upto = L.lines.length;
    const win = firesideDecideLines(L.lines, L.dangerUpto);
    if (!win.some(l => l.fresh)) return;
    const before = L.dangerUpto;
    L.dangerUpto = upto;
    L.dangerBusy = true;
    let d = null;
    try {
      const r = await fetch(this._voiceUrl + "/fireside/danger", {
        method: "POST", credentials: "same-origin", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({lines: win, names: L.names, session: this._firesideSession(L)}),
      });
      if (r.ok) d = (await r.json()).danger;
      else L.dangerUpto = Math.min(L.dangerUpto, before);   // with the next speech again
    } catch { L.dangerUpto = Math.min(L.dangerUpto, before); }
    L.dangerBusy = false;
    if (this._listen !== L) return;
    // A safety turn that went out meanwhile had these lines in it.
    if (d && upto > (L.safetyUpto || 0)) this._firesideSafety(L, {action: "safety", danger: d});
    else if (L.lines.length > upto && L.dangerUpto < L.lines.length) this._firesideArmDanger(L);
  }

  // The next turn is a safety turn, as soon as nobody is talking.
  _firesideSafety(L, v) {
    if (this._listen !== L) return;
    L.safety = v;
    if (L.utter || L.asking || this._working || this._speakingNow) {
      clearTimeout(L.safetyTimer);
      L.safetyTimer = setTimeout(() => { if (L.safety) this._firesideSafety(L, L.safety); }, 500);
      return;
    }
    this._firesideAsk(L, "safety", v);
  }

  // The state of the talk the decider reads (memory only, never stored).
  _firesideSession(L) {
    return {mode: L.mode, instructions: L.instructions, voices: firesideVoices(L.lines),
      alice_recent: L.aliceRecent, stopped: L.stopped, elapsed_s: (performance.now() - L.startedAt) / 1000,
      pause_s: Math.max(0, (performance.now() - L.lastSpeechEnd) / 1000)};
  }

  // Voice-cue line for a turn the decider didn't pick (by name, Ask, opening):
  // a quick server read vs each speaker's baseline; "" on any failure. It also
  // says whether the words mean danger (no model, so it takes no time).
  async _firesideVoice(L, marked) {
    const win = firesideDecideLines(marked, marked.findIndex(l => l.fresh) < 0 ? marked.length
      : marked.findIndex(l => l.fresh));
    let danger = null;
    try {
      const ctl = new AbortController();
      const t = setTimeout(() => ctl.abort(), 1500);
      const r = await fetch(this._voiceUrl + "/fireside/voice", {
        method: "POST", credentials: "same-origin", signal: ctl.signal,
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({lines: win, names: L.names,
          history: firesideHistory(L.lines.filter(l => !marked.includes(l)), 0)}),
      });
      clearTimeout(t);
      if (r.ok) {
        const j = await r.json();
        if (typeof j.affect === "string" && win.some(l => l.affect)) L.voice = j.affect;
        danger = j.danger || null;
      }
    } catch {}
    return {affect: L.voice || "", danger};
  }

  // Send one fireside turn to Speaking (framing + window + stats + reason).
  async _firesideAsk(L, action, verdict = null) {
    if (this._listen !== L || L.asking) return;
    const asked = action === "respond" || action === "manual" || !!(verdict && verdict.asked);
    if (L.safety && action !== "open") { action = "safety"; verdict = L.safety; }   // it was only waiting for quiet
    const win = tableWindow(L.lines.filter(l => !l.echo || firesideAddressed(l.text)),
      L.lines.slice(0, L.sentUpto).filter(l => !l.echo || firesideAddressed(l.text)).length,
      {max: FIRESIDE_WINDOW_LINES, context: action === "safety" ? FIRESIDE_SAFETY_CONTEXT : 4});
    if (action !== "open" && !win.length) return;
    const fromIdx = L.sentUpto;
    const marked = win.map(l => ({...l, fresh: L.lines.indexOf(l) >= fromIdx}));
    clearTimeout(L.classifyTimer);
    L.sentUpto = L.lines.length;
    L.newSince = 0;
    L.lastAskAt = performance.now();
    L.askedAt = Date.now() / 1000;
    if (action !== "open") L.interventions += 1;
    L.asking = true;
    this._tableRenderLive(L);
    this._firesidePaint();
    let quiet = "", dominant = "";
    if (action === "rebalance") {
      const t = firesideTalk(marked.filter(l => l.fresh), L.names);
      const sorted = [...L.names].sort((x, y) => t.per[y].ms - t.per[x].ms);
      [dominant, quiet] = sorted;
    }
    let voice = verdict && typeof verdict.affect === "string" ? verdict.affect : null;
    if (voice === null && action === "open") voice = "";
    if (voice === null) {
      const read = await this._firesideVoice(L, marked);
      voice = read.affect;
      if (read.danger && action !== "safety") { action = "safety"; verdict = {danger: read.danger}; }
    }
    if (action === "safety") {
      L.safety = null;
      clearTimeout(L.safetyTimer);
      L.safetyUpto = L.sentUpto;
      const kinds = verdict.danger ? [verdict.danger.kind, ...(verdict.danger.also || [])] : [];
      if (L.mode !== "solo" && kinds.some(k => k === "partner" || k === "child")) L.stopped = true;
    }
    const text = firesideMessage({
      action, danger: verdict && verdict.danger, asked, reason: (verdict && verdict.reason) || "", names: L.names, lines: marked,
      sessionLines: L.lines.filter(l => !l.echo), quiet, dominant, voice: voice || "",
      mode: L.mode, background: L.background,
    });
    try {
      await this._firesideSend(L, text);
    } finally {
      L.asking = false;
      this._firesidePaint();
    }
  }

  // Every fireside send goes through here so the talk's first row is
  // known (Discard rewinds the chat + Alice's context back to just before it).
  async _firesideSend(S, text) {
    const clientId = newClientId();
    if (!S.firstClientId) {
      S.firstClientId = clientId;
      try {
        globalThis.localStorage?.setItem(FIRESIDE_OPEN_KEY,
          JSON.stringify({client_id: clientId, names: S.names, at: Date.now()}));
      } catch {}
    }
    await this._doSend(text, {clientId, reply: null, about: null, voiceMode: "fireside"});
  }

  _firesideOnReply(row, S) {
    if (!row || row.from !== "alice" || !S) return;
    const dir = firesideDirective(row.text);
    if (dir && S === this._listen) { S.mode = dir; this._firesidePaint(); }
    if (S.aliceRecent) S.aliceRecent = [...S.aliceRecent, stripFiresideDirectives(row.text).slice(0, 300)].slice(-2);
    if (!S.tts) { this._spoken.add(spokenKey(row)); return; }
    if (!shouldSpeakRow(row, {speakOn: true, voiceSentAt: S.askedAt, spoken: this._spoken, slackSec: 0})) return;
    this._spoken.add(spokenKey(row));
    this._speakMessage(row.text, spokenKey(row));
    if (S === this._firesideDone) S.awaitReply = false;
  }

  // Wrap up: stop listening, one closing pass over the talk, then the
  // Save summary / Discard choice.
  async _firesideWrap(L) {
    if (!L || L.kind !== "fireside" || L.wrapping) return;
    L.wrapping = true;
    const all = L.lines.filter(l => !l.echo);
    this._lsnStop("wrap");
    this._firesideDone = L;
    L.awaitReply = true;
    L.askedAt = Date.now() / 1000;
    this._firesideCloseSheet(L, "closing");
    if (all.length || L.firstClientId) {
      await this._firesideSend(L, firesideMessage({
        action: "closing", names: L.names, mode: L.mode, background: L.background,
        lines: all.slice(-FIRESIDE_CLOSE_LINES).map(l => ({...l, fresh: true})), sessionLines: all,
      }));
    }
    if (this._firesideDone === L && L.closeState === "closing") this._firesideCloseSheet(L, "choose");
  }

  _firesideEnded(L, reason) {
    const bar = this._tableBar;
    bar.hidden = true;
    bar.dataset.state = "";
    bar.dataset.kind = "";
    bar.querySelector(".tb-pill").hidden = true;
    // The live block was never stored; drop it from the page too.
    if (L.box) L.box.remove();
    L.box = null;
    if (reason !== "wrap") {
      this._firesideDone = L;
      L.awaitReply = false;
      const msg = {ptt: "The talk ended (push-to-talk).",
                   conv: "The talk ended (conversation mode)."}[reason];
      this._setVoiceStatus(msg || "");
      if (L.firstClientId) this._firesideCloseSheet(L, "choose");
    }
  }

  _firesideCloseSheet(S, state, msg = "") {
    if (state !== "confirm" && state !== "busy" && state !== "error") S.backState = state;
    S.closeState = state;
    if (this._sheetEl) this._sheetEl.classList.remove("selected");
    this._sheetEl = null;
    this._sheetRow = null;
    // The reload offer and the Discard confirm need an answer: a stray tap
    // on the backdrop / Escape doesn't dismiss them.
    this._sheetSticky = state === "recover" || state === "confirm";
    this._shadow.querySelector(".sheet-excerpt").textContent = "Fireside";
    const items = [];
    let focus = null;
    if (state === "closing") items.push(this._note("Alice is wrapping up the talk…"));
    if (state === "closing" || state === "choose") {
      items.push(this._note("Save summary: Alice keeps a short summary (needs, agreements, next "
        + "step), no transcript. Discard: the talk is removed from this chat and from Alice's "
        + "context; nothing is kept."));
      items.push(this._btn("Save summary", "primary", () => this._firesideSave(S), "fireside-save"));
      items.push(this._btn("Discard the talk", "danger", () => this._firesideDiscard(S), "fireside-discard"));
    } else if (state === "saved") {
      items.push(this._note(msg || "Summary saved. Remove the talk's messages from this chat too?"));
      items.push(this._btn("Remove from chat", "", () => this._firesideDiscard(S, {afterSave: true}), "fireside-remove"));
      items.push(this._btn("Keep in chat", "", () => this._firesideForget(S), "fireside-keep"));
    } else if (state === "busy") {
      items.push(this._note(msg));
    } else if (state === "error") {
      items.push(this._note(msg, "sheet-err"));
      items.push(this._btn("Try again", "", () => this._firesideDiscard(S), "fireside-discard"));
      items.push(this._btn("Keep it for now", "", () => { this._closeMenu(); }, "cancel"));
    } else if (state === "confirm") {
      items.push(this._note("Discard the talk?", "sheet-head"));
      items.push(this._note(msg, "sheet-warn"));
      focus = this._btn("Discard anyway", "primary danger",
        () => this._firesideDiscard(S, {afterSave: S.afterSave, confirmed: true}), "fireside-discard-confirm");
      items.push(focus);
      items.push(this._btn("Back", "", () => this._firesideCloseSheet(S, S.backState || "choose"), "back"));
    } else if (state === "recover") {
      // Tab closed / reloaded without choosing: Discard is the default
      // (privacy first) but it still asks; nothing is removed unasked.
      const t = firesideRecoverText(S.open, Date.now());
      items.push(this._note(t.head, "sheet-head"));
      items.push(this._note(t.body));
      focus = this._btn("Discard the talk (recommended)", "primary danger",
        () => this._firesideDiscard(S), "fireside-discard");
      items.push(focus);
      items.push(this._btn("Keep it in chat", "", () => this._firesideForget(S), "fireside-keep"));
    }
    this._sheetBody(...items);
    this._sheetBackdrop.hidden = false;
    if (focus) focus.focus({preventScroll: true});
  }

  async _firesideWaitIdle(maxMs = 180000) {
    const t0 = performance.now();
    while ((this._working || this._sending) && performance.now() - t0 < maxMs) {
      await new Promise(r => setTimeout(r, 500));
    }
  }

  async _firesideSave(S) {
    this._firesideCloseSheet(S, "busy", "Waiting for Alice to finish, then saving the summary…");
    await this._firesideWaitIdle();
    S.awaitReply = true;
    S.askedAt = Date.now() / 1000;
    await this._firesideSend(S, firesideMessage({action: "save", names: S.names, mode: S.mode,
      background: S.background, sessionLines: S.lines.filter(l => !l.echo)}));
    await this._firesideWaitIdle();
    this._firesideCloseSheet(S, "saved");
  }

  // Rewind the chat (display log + Alice's real context) to just before the
  // talk's first message. Without a mutate-url the rows can't be removed.
  async _firesideDiscard(S, {afterSave = false, confirmed = false} = {}) {
    if (!S || !S.firstClientId) { this._firesideForget(S); return; }
    if (!this._mutateUrl) {
      this._firesideCloseSheet(S, "error", "This chat can't remove messages, so the talk stays in it.");
      return;
    }
    this._stopSpeaking();
    S.awaitReply = false;
    S.afterSave = afterSave;
    this._firesideCloseSheet(S, "busy", "Waiting for Alice to finish…");
    await this._firesideWaitIdle();
    const target = {client_id: S.firstClientId, from: "jason"};
    if (!confirmed) {
      // The rewind cuts Alice's context at the start of the talk: say what else
      // that takes with it (Signal etc. turns since then) before doing it.
      this._firesideCloseSheet(S, "busy", "Checking what Discard removes…");
      let preview = null;
      try {
        const r = await fetch(this._mutateUrl, {
          method: "POST", credentials: "same-origin", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({action: "preview", op: "rewind", target}),
        });
        if (r.ok) preview = await r.json().catch(() => null);
      } catch {}
      const impact = firesideDiscardImpact(preview);
      S.otherTurns = impact.others;
      if (impact.confirm) { this._firesideCloseSheet(S, "confirm", impact.text); return; }
    }
    this._firesideCloseSheet(S, "busy", afterSave ? "Removing the talk from the chat…" : "Discarding the talk…");
    let ok = false, err = "";
    for (let i = 0; i < 4 && !ok; i++) {
      try {
        const r = await fetch(this._mutateUrl, {
          method: "POST", credentials: "same-origin", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({action: "rewind", target}),
        });
        const data = await r.json().catch(() => ({}));
        if (r.ok) { ok = true; break; }
        err = data.detail || data.error || ("HTTP " + r.status);
        if (r.status !== 409) break;
      } catch (e) { err = String((e && e.message) || e); }
      await new Promise(r => setTimeout(r, 2000));
    }
    if (!ok) { this._firesideCloseSheet(S, "error", `Couldn't discard the talk: ${err}`); return; }
    this._firesideForget(S);
    this._emit("alice-chat-fireside-discarded", {});
    await this._reloadAll();
    this._setVoiceStatus("The talk was discarded.");
  }

  _firesideForget(S) {
    try {
      for (const t of openTalks(globalThis.localStorage)) {
        if (t.client_id === S.firstClientId) globalThis.localStorage.removeItem(t.key);
      }
    } catch {}
    if (this._firesideDone === S) this._firesideDone = null;
    this._closeMenu();
  }

  // A talk left open by a reload / closed tab: offer to discard it.
  _firesideRecover() {
    if (this._listen || this._firesideDone) return;
    let st = null;
    try { st = openTalks(globalThis.localStorage)[0] || null; } catch {}
    if (!st || !st.client_id) return;
    const S = {kind: "fireside", names: st.names || [], firstClientId: st.client_id, tts: false, open: st};
    this._firesideDone = S;
    this._firesideCloseSheet(S, "recover");
  }

  _firesidePaint() {
    const L = this._listen;
    const bar = this._tableBar;
    if (!bar || !L || L.kind !== "fireside") return;
    let st = this._lsnState(L);
    if (st === "listening" && (L.asking || (this._working && L.askedAt))) st = "thinking";
    bar.dataset.state = st;
    const who = L.names.join(" & ");
    const txt = {
      starting: "Starting mic…",
      listening: L.nameWait ? "Go on, I'm listening" : "Listening",
      hearing: "Listening",
      thinking: "Alice is thinking…",
      speaking: "Alice is speaking",
      paused: L.err ? `Mic paused (${L.err})` : L.note ? `Mic paused (${L.note})` : "Mic paused",
    }[st] || "";
    bar.querySelector(".tb-pill").textContent = st === "paused" ? "Mic off" : "● Mic on · private";
    bar.querySelector(".table-label").textContent =
      `Fireside · ${L.mode === "solo" ? "1:1" : "group"} · ${who} · ${txt}`;
    bar.querySelector(".table-resume").hidden = st !== "paused";
    bar.querySelector(".table-ask").disabled = !!L.asking;
    this._setVoiceStatus("");
  }

  // ── transcript mode (a separate view: a running document, not chat) ──
  _txPick() {
    if (this._tx && this._tx.doc && this._tx.doc.status === "live") { this._txOpenView(); return; }
    this._txStartNew();
  }

  _txOpenView() {
    this._shell.classList.add("tx-mode");
    this._txView.hidden = false;
    this._txSessionsEl.hidden = true;
    this._txDocEl.hidden = false;
  }

  _txCloseView() {
    if (this._listen && this._listen.kind === "transcript") this._lsnPauseMic({user: true});
    this._shell.classList.remove("tx-mode");
    this._txView.hidden = true;
    this._repin();
  }

  async _txStartNew() {
    this._txOpenView();
    const tx = {doc: null, pending: [], uploading: false, cleaning: false, speechSince: 0, view: this._txViewMode || "clean"};
    this._tx = tx;
    this._txStartListening(tx);    // inside the tap (iOS): the mic first, the session in parallel
    this._txRender();
    await this._txEnsureDoc(tx);
    this._txRender();
  }

  async _txEnsureDoc(tx) {
    if (tx.doc) return true;
    if (tx.creating) return tx.creating;
    tx.creating = (async () => {
      try {
        const r = await fetch(this._voiceUrl + "/transcripts", {
          method: "POST", credentials: "same-origin", headers: {"Content-Type": "application/json"}, body: "{}"});
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        tx.doc = await r.json();
        tx.err = "";
        return true;
      } catch (err) {
        tx.err = `Couldn't create the session yet (${err.message || err}); lines are kept and retried.`;
        return false;
      } finally {
        tx.creating = null;
      }
    })();
    return tx.creating;
  }

  _txStartListening(tx) {
    const L = this._lsnStart("transcript");
    if (!L) return;
    L.sink = (lines) => this._txAdd(tx, lines);
    tx.listen = L;
    clearInterval(this._txTimer);
    this._txTimer = setInterval(() => this._txTick(), 1000);
    this._emit("alice-chat-listen", {kind: "transcript", on: true});
    this._txPaint();
  }

  _txAdd(tx, lines) {
    for (const l of lines) {
      tx.pending.push({cid: newClientId().slice(0, 32), at: l.at, speaker: l.speaker, text: l.text});
    }
    if (tx.listen) tx.speechSince = tx.listen.speechMs;
    this._txSavePending(tx);
    if (this._tx === tx) this._txRender({tail: true});
    this._txFlush(tx);
  }

  // Lines not yet acknowledged by the server survive a reload / crash.
  _txSavePending(tx) {
    try {
      if (tx.pending.length) {
        globalThis.localStorage?.setItem(TX_PENDING_KEY, JSON.stringify({id: tx.doc ? tx.doc.id : null, lines: tx.pending}));
      } else {
        globalThis.localStorage?.removeItem(TX_PENDING_KEY);
      }
    } catch {}
  }

  async _txFlush(tx) {
    if (tx.uploading || !tx.pending.length) return;
    tx.uploading = true;
    try {
      if (!(await this._txEnsureDoc(tx))) throw new Error("no session");
      const batch = tx.pending.slice(0, 200);
      const r = await fetch(`${this._voiceUrl}/transcripts/${encodeURIComponent(tx.doc.id)}/lines`, {
        method: "POST", credentials: "same-origin", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({lines: batch})});
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const j = await r.json();
      const n0 = tx.doc.raw.length;
      batch.forEach((l, i) => tx.doc.raw.push({n: n0 + i, ...l}));
      if (j.n !== tx.doc.raw.length) await this._txReload(tx);   // drift: trust the server
      tx.pending = tx.pending.slice(batch.length);
      if (tx.doc.status === "done" && j.added) tx.doc.status = "live";
      tx.err = "";
    } catch (err) {
      tx.err = `Saving lines failed (${err.message || err}); retrying.`;
      tx.retry = Date.now() + 3000;
    } finally {
      tx.uploading = false;
    }
    this._txSavePending(tx);
    if (this._tx === tx) this._txRender({tail: true});
    if (tx.pending.length && !tx.retry) this._txFlush(tx);
  }

  async _txReload(tx) {
    try {
      const r = await fetch(`${this._voiceUrl}/transcripts/${encodeURIComponent(tx.doc.id)}`, {credentials: "same-origin"});
      if (r.ok) tx.doc = await r.json();
    } catch {}
  }

  _txTick() {
    const tx = this._tx;
    if (!tx) { clearInterval(this._txTimer); return; }
    if (tx.retry && Date.now() >= tx.retry) { tx.retry = 0; this._txFlush(tx); }
    const L = tx.listen && this._listen === tx.listen ? tx.listen : null;
    if (!tx.doc || tx.finishing) return;
    const uncleaned = tx.doc.raw.length - cleanedUpto(tx.doc);
    const speech = L ? L.speechMs - (tx.cleanedAtSpeech || 0) : 0;
    const quiet = L ? performance.now() - L.lastSpeechEnd : Infinity;
    if (txShouldCleanup({speechMs: speech, quietMs: quiet, uncleaned, inflight: tx.cleaning,
                         hearing: !!(L && (L.utter || L.inflight))})) {
      tx.cleanedAtSpeech = L ? L.speechMs : 0;
      this._txCleanup(tx, false);
    }
    if (this._tx === tx) this._txPaint();
  }

  async _txCleanup(tx, final) {
    if (!tx.doc) return false;
    tx.cleaning = true;
    this._txPaint();
    let ok = false;
    try {
      const r = await fetch(`${this._voiceUrl}/transcripts/${encodeURIComponent(tx.doc.id)}/cleanup`, {
        method: "POST", credentials: "same-origin", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({final: !!final})});
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const doc = await r.json();
      const known = tx.doc.raw.length;
      tx.doc = doc;
      // Lines saved while the pass ran may postdate the copy it returned.
      if (doc.raw.length < known) await this._txReload(tx);
      ok = true;
    } catch (err) {
      tx.err = `Cleanup failed (${err.message || err}); the raw transcript is safe.`;
    } finally {
      tx.cleaning = false;
    }
    if (this._tx === tx) this._txRender();
    this._emit("alice-chat-transcript", {id: tx.doc && tx.doc.id, final: !!final, ok});
    return ok;
  }

  async _txStop() {
    const tx = this._tx;
    if (!tx || tx.finishing) return;
    tx.finishing = true;
    const L = tx.listen;
    if (L && this._listen === L) this._lsnStop("off");
    this._txPaint();
    // Everything heard is transcribed and saved before the final pass.
    const t0 = Date.now();
    while (L && (L.inflight || L.ready.size) && Date.now() - t0 < 30000) await new Promise(r => setTimeout(r, 200));
    while (tx.pending.length && Date.now() - t0 < 60000) {
      tx.retry = 0;
      await this._txFlush(tx);
      if (tx.pending.length) await new Promise(r => setTimeout(r, 1000));
    }
    const ok = tx.doc ? await this._txCleanup(tx, true) : false;
    tx.finishing = false;
    tx.listen = null;
    if (ok) tx.err = "";
    else if (!tx.err) tx.err = "Couldn't finish the session; the raw transcript is kept. Tap Stop & save to retry.";
    this._txRender();
  }

  async _txShowSessions() {
    this._txOpenView();
    this._txDocEl.hidden = true;
    this._txPaint();
    const box = this._txSessionsEl;
    box.hidden = false;
    const list = box.querySelector(".tx-list");
    list.replaceChildren(this._note("Loading…"));
    let rows = [];
    try {
      const r = await fetch(this._voiceUrl + "/transcripts", {credentials: "same-origin"});
      if (r.ok) rows = (await r.json()).sessions || [];
    } catch {}
    if (!rows.length) { list.replaceChildren(this._note("No transcripts yet.")); return; }
    list.replaceChildren(...rows.map(s => {
      const li = document.createElement("li");
      li.className = "tx-item";
      const t = document.createElement("div");
      t.className = "tx-item-title";
      t.textContent = s.title;
      const m = document.createElement("div");
      m.className = "tx-item-meta";
      m.textContent = `${fmtWhen(s.started)} · ${s.lines} line${s.lines === 1 ? "" : "s"}`
        + (s.status === "live" ? " · not finished" : "");
      const sm = document.createElement("div");
      sm.className = "tx-item-summary";
      sm.textContent = s.summary || "";
      const open = document.createElement("button");
      open.type = "button";
      open.className = "tx-btn";
      open.textContent = "Open";
      open.addEventListener("click", () => this._txOpenSession(s.id));
      const dl = document.createElement("a");
      dl.className = "tx-btn";
      dl.textContent = "Download .md";
      dl.href = `${this._voiceUrl}/transcripts/${encodeURIComponent(s.id)}/markdown?download=1`;
      dl.setAttribute("download", `${s.id}.md`);
      const acts = document.createElement("div");
      acts.className = "tx-item-acts";
      acts.append(open, dl);
      li.append(t, m, sm, acts);
      return li;
    }));
  }

  async _txOpenSession(id) {
    if (this._tx && this._tx.doc && this._tx.doc.id === id) { this._txOpenView(); this._txRender(); return; }
    if (this._listen && this._listen.kind === "transcript") this._lsnPauseMic({user: true});
    try {
      const r = await fetch(`${this._voiceUrl}/transcripts/${encodeURIComponent(id)}`, {credentials: "same-origin"});
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const doc = await r.json();
      if (this._listen && this._listen.kind === "transcript") this._lsnStop("");
      this._tx = {doc, pending: [], uploading: false, cleaning: false, speechSince: 0, view: this._txViewMode || "clean"};
    } catch (err) {
      this._txStateEl.textContent = `Couldn't open it (${err.message || err}).`;
      return;
    }
    this._txOpenView();
    this._txRender();
  }

  // Pause / Resume on the bar: resume reopens the mic (the tap is the gesture).
  _txToggleRec() {
    const tx = this._tx;
    if (!tx) return;
    const L = tx.listen && this._listen === tx.listen ? tx.listen : null;
    if (L && !L.paused) { this._lsnPauseMic({user: true}); L.note = ""; return; }
    if (L) { L.note = ""; this._lsnResume(); return; }
    this._txStartListening(tx);     // an opened unfinished session: carry on recording into it
  }

  _txPaint() {
    const tx = this._tx;
    if (!this._txView) return;
    if (!tx) {
      this._txView.querySelector(".tx-rec").hidden = true;
      this._txView.querySelector(".tx-stop").hidden = true;
      this._txStateEl.textContent = "";
      this._txBar.dataset.state = "";
      return;
    }
    const L = tx.listen && this._listen === tx.listen ? tx.listen : null;
    let st = L ? this._lsnState(L) : (tx.finishing ? "finishing" : "");
    if (tx.finishing) st = "finishing";
    this._txBar.dataset.state = st;
    const done = tx.doc && tx.doc.status === "done";
    const label = {
      starting: "Starting mic…",
      listening: "Recording",
      hearing: "Hearing…",
      speaking: "Recording",
      paused: L && L.err ? `Paused (${L.err})` : `Paused${L && L.note ? ` (${L.note})` : ""}`,
      finishing: "Finishing: last lines, cleanup, summary…",
    }[st] || (done ? "Saved" : "Not recording");
    const bits = [label];
    if (tx.cleaning && !tx.finishing) bits.push("cleaning up…");
    if (L && L.inflight) bits.push("transcribing…");
    if (tx.pending.length) bits.push(`${tx.pending.length} line${tx.pending.length === 1 ? "" : "s"} unsaved`);
    this._txStateEl.textContent = bits.join(" · ") + (tx.err ? ` · ${tx.err}` : "");
    const rec = this._txView.querySelector(".tx-rec");
    rec.textContent = L && !L.paused ? "Pause" : "Resume";
    rec.hidden = !!tx.finishing || (!L && done);
    const stop = this._txView.querySelector(".tx-stop");
    stop.hidden = !!tx.finishing || (done && !L);
    stop.disabled = !tx.doc && !tx.pending.length;
  }

  _txRender({tail = false} = {}) {
    const tx = this._tx;
    if (!this._txView || !tx) return;
    this._txPaint();
    const doc = tx.doc || {raw: [], chunks: [], summary: "", title: ""};
    const scroller = this._txView.querySelector(".tx-scroll");
    const stick = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 60;
    this._txView.querySelector(".tx-title").textContent = doc.title
      || (doc.started ? `Transcript · ${fmtWhen(doc.started)}` : "New transcript");
    const dl = this._txView.querySelector(".tx-dl");
    dl.hidden = !doc.id;
    if (doc.id) {
      dl.href = `${this._voiceUrl}/transcripts/${encodeURIComponent(doc.id)}/markdown?download=1`;
      dl.setAttribute("download", `${doc.id}.md`);
    }
    const view = tx.view || "clean";
    this._txView.querySelectorAll(".tx-seg button").forEach(b => b.setAttribute("aria-pressed", b.dataset.v === view ? "true" : "false"));
    const sum = this._txView.querySelector(".tx-summary-body");
    if (doc.summary) sum.innerHTML = renderBody(doc.summary, this._marked);
    else sum.textContent = "A summary appears here after the first cleanup pass (about every 30 s of speech, or when it goes quiet).";
    const body = this._txView.querySelector(".tx-body");
    const sig = `${view}|${(doc.chunks || []).length}|${doc.id || ""}|${view === "raw" ? doc.raw.length : ""}`;
    if (!tail || body.dataset.sig !== sig) {
      body.dataset.sig = sig;
      const main = document.createElement("div");
      main.className = "tx-main";
      if (view === "raw") {
        main.append(...doc.raw.map(r => this._txLineEl(r)));
      } else {
        for (const c of doc.chunks || []) {
          const el = document.createElement("div");
          el.className = "tx-chunk" + (c.fallback ? " fallback" : "");
          const t = document.createElement("div");
          t.className = "tx-text";
          t.innerHTML = renderBody(c.text || "", this._marked);
          if (c.fallback) {
            const tag = document.createElement("div");
            tag.className = "tx-fallback-tag";
            tag.textContent = "raw text (cleanup unavailable)";
            t.prepend(tag);
          }
          const m = document.createElement("aside");
          m.className = "tx-margin";
          m.append(...(c.notes || []).map(n => {
            const d = document.createElement("div");
            d.className = "tx-note";
            d.dataset.kind = n.kind;
            const k = document.createElement("b");
            k.textContent = (TX_NOTE_LABELS[n.kind] || n.kind) + ": ";
            d.append(k, document.createTextNode(n.text));
            return d;
          }));
          el.append(t, m);
          main.appendChild(el);
        }
      }
      body.replaceChildren(main, document.createElement("div"));
      body.lastChild.className = "tx-tail";
    }
    const tailEl = body.querySelector(".tx-tail");
    const uncleaned = view === "raw" ? [] : doc.raw.slice(cleanedUpto(doc));
    const live = [...uncleaned, ...tx.pending];
    if (view === "raw") tailEl.replaceChildren(...tx.pending.map(r => this._txLineEl(r, true)));
    else if (live.length) {
      const h = document.createElement("div");
      h.className = "tx-tail-head";
      h.textContent = "Live · not cleaned up yet";
      tailEl.replaceChildren(h, ...live.map(r => this._txLineEl(r, tx.pending.includes(r))));
    } else tailEl.replaceChildren();
    const L = tx.listen && this._listen === tx.listen ? tx.listen : null;
    if (L && (L.utter || L.inflight)) {
      const d = document.createElement("div");
      d.className = "tx-line tx-hearing";
      d.textContent = L.utter ? "… hearing" : "… transcribing";
      tailEl.appendChild(d);
    }
    if (!doc.raw.length && !tx.pending.length && !(doc.chunks || []).length && !(L && (L.utter || L.inflight))) {
      tailEl.replaceChildren(this._note(L ? "Listening. Start talking; lines appear here as they're heard."
        : "Nothing recorded in this session."));
    }
    if (stick) scroller.scrollTop = scroller.scrollHeight;
  }

  _txLineEl(r, unsaved = false) {
    const d = document.createElement("div");
    d.className = "tx-line" + (unsaved ? " unsaved" : "");
    const t = document.createElement("time");
    t.textContent = fmtClock(r.at);
    const b = document.createElement("b");
    b.textContent = (r.speaker || "Speaker") + ": ";
    d.append(t, b, document.createTextNode(r.text));
    return d;
  }

  // A reload / crash mid-session: lines the server never acknowledged are
  // still in localStorage. Send them to their session (or a new one).
  async _txRecoverPending() {
    let saved = null;
    try { saved = JSON.parse(globalThis.localStorage?.getItem(TX_PENDING_KEY) || "null"); } catch {}
    if (!saved || !Array.isArray(saved.lines) || !saved.lines.length || !this._voiceUrl) return;
    const tx = {doc: null, pending: saved.lines, uploading: false, cleaning: false};
    if (saved.id) {
      try {
        const r = await fetch(`${this._voiceUrl}/transcripts/${encodeURIComponent(saved.id)}`, {credentials: "same-origin"});
        if (r.ok) tx.doc = await r.json();
      } catch {}
    }
    if (this._tx) return;      // a new session started meanwhile; keep the old lines for next load
    await this._txFlush(tx);
  }

  _emit(name, detail) {
    this.dispatchEvent(new CustomEvent(name, {
      detail, bubbles: true, composed: true,
    }));
  }
}

// Thought-bubble glyph (static markup; no emoji font needed).
const TRACE_ICON_SVG = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" '
  + 'stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round">'
  + '<path d="M4.5 10.5a3.25 3.25 0 0 1-.4-6.47A3.6 3.6 0 0 1 10.9 3a3 3 0 0 1 1.1 5.8 2.6 2.6 0 0 1-2.9 1.7H4.5z"/>'
  + '<circle cx="4.2" cy="13" r="1"/><circle cx="1.9" cy="14.9" r="0.5"/></svg>';

function draftKey(p) {
  if (!p || p.turn_id == null || p.reply_index == null) return "";
  return String(p.turn_id) + ":" + String(p.reply_index);
}

function micErrorText(err) {
  const denied = err && (err.name === "NotAllowedError" || err.name === "SecurityError");
  return denied
    ? "Microphone permission denied. Allow it for this site to talk to Alice."
    : `Couldn't start the microphone (${(err && err.name) || "error"}).`;
}

function draftKeyOf(row) {
  return row && row.from === "alice" ? draftKey(row) : "";
}

function _esc(s) {
  return String(s || "").replace(/[&<>"]/g,
    c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
}

function _fmtDuration(s) {
  s = Number(s) || 0;
  if (s < 60) return s.toFixed(1) + " s";
  const m = Math.floor(Math.round(s) / 60);
  const sec = Math.round(s) % 60;
  return m + ":" + String(sec).padStart(2, "0");
}

const _IMAGE_EXT_RE = /\.(png|jpe?g|gif|webp|bmp|svg)$/i;
// One unsent push-to-talk clip per channel, kept across the sign-in page
// navigation (Float32Array PCM is structured-cloneable).
function _unsentClipDb() {
  return new Promise((res, rej) => {
    if (!globalThis.indexedDB) { rej(new Error("no indexedDB")); return; }
    const q = indexedDB.open("alice-chat-unsent", 1);
    q.onupgradeneeded = () => q.result.createObjectStore("clips");
    q.onsuccess = () => res(q.result);
    q.onerror = () => rej(q.error);
  });
}
async function _unsentClipOp(mode, fn) {
  const db = await _unsentClipDb();
  try {
    return await new Promise((res, rej) => {
      const tx = db.transaction("clips", mode);
      const q = fn(tx.objectStore("clips"));
      tx.oncomplete = () => res(q ? q.result : undefined);
      tx.onerror = () => rej(tx.error);
    });
  } finally { db.close(); }
}
const _unsentClipPut = (key, v) => _unsentClipOp("readwrite", st => st.put(v, key));
const _unsentClipGet = (key) => _unsentClipOp("readonly", st => st.get(key));
const _unsentClipDel = (key) => _unsentClipOp("readwrite", st => st.delete(key));

function _isTouchScreen() {
  try { return window.matchMedia("(hover: none) and (pointer: coarse)").matches; } catch { return false; }
}

function _looksLikeImageName(name) {
  return _IMAGE_EXT_RE.test(String(name || ""));
}

// ── fit-viewport: page-level app layout ──
// One manager for every <alice-chat fit-viewport> on the page. The lock
// is on while at least one of them is rendered; a ResizeObserver per
// element notices display:none tab switches (its box goes to 0×0).
const FIT_CLASS = "ac-fit-viewport";
const KB_CLASS = "ac-keyboard-open";
const KB_MIN_PX = 120;  // smaller visual-viewport losses are browser chrome
// iOS animates the keyboard for ~250-500ms after focusout / the first
// visualViewport resize and often sends no final "settled" event, so
// re-measure a few times after each one to catch the end of the animation.
const FIT_SETTLE_MS = [100, 350, 700];
const _fit = {els: new Set(), ro: null, on: false, timer: 0, listening: false,
              w: 0, fullH: 0, settle: [], kb: false};

function _fitRegister(el) {
  if (typeof document === "undefined") return;
  _fit.els.add(el);
  if (!_fit.ro && typeof ResizeObserver === "function") {
    _fit.ro = new ResizeObserver(() => _fitSchedule());
  }
  if (_fit.ro) _fit.ro.observe(el);
  _fitSync();  // lock before first paint — no page-scroll flash
}

function _fitUnregister(el) {
  _fit.els.delete(el);
  if (_fit.ro) _fit.ro.unobserve(el);
  el.removeAttribute("keyboard-open");
  _fitSync();  // synchronous: a route change must free the page now
}

// setTimeout, not rAF: rAF is throttled in background / headless tabs,
// and the ResizeObserver path must not re-layout inside its own callback.
function _fitSchedule() {
  if (_fit.timer) return;
  _fit.timer = setTimeout(() => { _fit.timer = 0; _fitSync(); }, 0);
}

function _fitSettleClear() {
  for (const t of _fit.settle) clearTimeout(t);
  _fit.settle = [];
}

// focusout / visualViewport resize: measure now, then again while the
// keyboard animation settles (each new event restarts the series).
function _fitSettle() {
  _fitSchedule();
  _fitSettleClear();
  _fit.settle = FIT_SETTLE_MS.map((ms) => setTimeout(_fitSync, ms));
}

function _fitWanted() {
  for (const el of _fit.els) {
    if (el.isConnected && el.hasAttribute("fit-viewport")
        && el.getClientRects().length) return true;
  }
  return false;
}

function _fitListen(on) {
  if (on === _fit.listening) return;
  _fit.listening = on;
  const m = on ? "addEventListener" : "removeEventListener";
  const vv = window.visualViewport;
  if (vv) { vv[m]("resize", _fitSettle); vv[m]("scroll", _fitSchedule); }
  window[m]("resize", _fitSchedule);
  window[m]("orientationchange", _fitSchedule);
  window[m]("scroll", _fitSchedule, {passive: true});
  document[m]("focusin", _fitSchedule);
  document[m]("focusout", _fitSettle);
  if (!on) _fitSettleClear();
}

// A soft keyboard is up when a text field inside one of our chats has
// focus and the visual viewport lost more than KB_MIN_PX against the
// tallest height seen at this width. (iOS keeps innerHeight and shrinks
// only the visual viewport; Android "resizes-content" shrinks both — the
// remembered full height covers both.)
function _fitTyping() {
  for (const el of _fit.els) {
    const a = el.shadowRoot && el.shadowRoot.activeElement;
    if (a && (a.tagName === "TEXTAREA" || a.tagName === "INPUT")) return true;
  }
  return false;
}

function _fitSync() {
  const root = document.documentElement;
  const want = _fitWanted();
  if (want !== _fit.on) {
    _fit.on = want;
    root.classList.toggle(FIT_CLASS, want);
    _fitListen(want);
    if (!want) {
      _fit.kb = false;
      root.classList.remove(KB_CLASS);
      for (const el of _fit.els) el.removeAttribute("keyboard-open");
      root.style.removeProperty("--ac-vvh");
      root.style.removeProperty("--ac-vv-top");
    }
  }
  if (want) _fitMeasure(root);
}

function _fitMeasure(root) {
  const vv = window.visualViewport;
  // Pinch-zoomed: the visual viewport is a magnifier, not free space —
  // keep the last layout instead of shrinking the page to the zoom box.
  const zoomed = vv && Math.abs((vv.scale || 1) - 1) > 0.01;
  const typing = _fitTyping();
  // ...unless that last layout was the keyboard-up one and the keyboard is
  // gone: then the page must come back to full height regardless.
  if (zoomed && root.style.getPropertyValue("--ac-vvh")
      && !(_fit.kb && !typing)) return;
  if (_fit.w !== window.innerWidth) { _fit.w = window.innerWidth; _fit.fullH = 0; }
  // No chat field focused → no keyboard, so the visual viewport is not
  // trusted: on iOS it is still mid-close-animation (shrunk + offset) at
  // focusout and may never report the settled size. innerHeight is the
  // full layout height on iOS (and the already-resized one on Android).
  const useVV = vv && !zoomed && typing;
  const h = useVV ? vv.height
    : (zoomed && _fit.fullH) || window.innerHeight;  // zoomed: innerHeight = zoom box
  const top = useVV ? Math.max(0, vv.offsetTop) : 0;
  root.style.setProperty("--ac-vvh", Math.round(h) + "px");
  root.style.setProperty("--ac-vv-top", Math.round(top) + "px");
  _fit.fullH = Math.max(_fit.fullH, window.innerHeight, h);
  const kb = typing && _fit.fullH - h > KB_MIN_PX;
  _fit.kb = kb;
  root.classList.toggle(KB_CLASS, kb);
  for (const el of _fit.els) el.toggleAttribute("keyboard-open", kb);
  // The layout is exactly one screen tall, so any document scroll (iOS
  // revealing a focused field) is pure displacement — undo it.
  const se = document.scrollingElement || root;
  if (se.scrollTop) se.scrollTop = 0;
  if (window.scrollY) window.scrollTo(0, 0);
}

if (!customElements.get("alice-chat")) {
  customElements.define("alice-chat", AliceChatElement);
}

export default AliceChatElement;
