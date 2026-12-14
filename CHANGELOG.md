# Changelog

All notable changes to the Muse–Telegram Bridge are recorded here.
The project follows a simple version scheme while it is young:
`0.x` betas until the install experience has been exercised by
more users.

## [0.4.3] - 2026-12-14

### Fixed
- Version metadata, CI on tags, hook-failure cause documented.
- End-to-end live benchmark (document/voice) published.

## [0.4.2] - 2026-12-14

### Added
- Live verification results (hook watch, inbox load).

## [0.4.1] - 2026-12-14

### Fixed
- Docs accuracy: duplicate-suppressed (not exactly-once) delivery,
  default vs tuned crash recovery, interface vs voice languages.
- CI runs three parallel test shards; Python 3.10/3.11/3.12 matrix.
- Live verification numbers published in
  `bench/results/live-verification-2026-12-14.json` (hook watch,
  inbox scan load 10/25/50).

## [0.4.0] - 2026-12-14

### Added
- **`telegram.py doctor`** (`poller/doctor.py`): offline self-diagnosis
  for installations that do not answer. One line per check with a level
  (OK/WARN/FAIL/INFO) and a fix hint: Python and tools, runtime directory
  and its permissions, config and chat id, token availability, poller
  (running, hung, error rate), hook activity, oldest unanswered message,
  dropped messages, scan failures, risky combinations of the optional
  `BRIDGE_*` settings, and the relay socket. `--online` adds two
  read-only Bot API calls (`getMe`, `getWebhookInfo`: a leftover webhook
  makes `getUpdates` fail with 409). `--json` for scripts; exit code 1 on
  a problem. It never prints the token, chat ids or message text, never
  writes, and never takes a lock.
- `tests/run_tests.py --shard I/N` runs a deterministic slice made of
  whole test classes; CI runs three slices in parallel (about a minute
  each instead of ~2.5 minutes serial).
- **Duplicate-suppressed final delivery.** Finalizing a turn's draft
  (`send_rich --draft-id`, `reply`) now takes a claim in
  `runtime/final-send.json` under a flock, so a second worker for
  the same turn (a late redelivery, a replaced server) cannot send a
  second copy. A second worker waits for an in-flight send and is
  suppressed once it lands; a failed send releases the claim; a
  claim held by a killed worker expires after 90 s so the answer is
  delayed, never lost. The claim store failing open keeps a
  duplicate preferable to silence.
- **Crash-recovery tunables** (all default to the old behaviour):
  `BRIDGE_RETRY_AFTER`, `BRIDGE_ACK_TTL_SECS`,
  `BRIDGE_MAX_RETRY_ATTEMPTS` and an opt-in ack keeper
  (`BRIDGE_ACK_KEEPER=1`, `poller/ack_keeper.py`) that re-acks a turn
  while the machine lives, so a short ack TTL can re-wake a message
  within ~30-75 s after a server replacement instead of 10-30 min.
- **Hook watch window** (`BRIDGE_HOOK_WATCH_SECS`, default off): an
  idle hook run stays alive and re-scans the moment the inbox
  changes, cutting the 0-5 s wait for the next hook tick.
- **Fast delivery, opt-in:** `BRIDGE_HTTP_KEEPALIVE=1` (pooled warm
  connections to the Bot API in the poller, pre-opened when an owner
  message is claimed) and `BRIDGE_RELAY=1` (the poller executes the
  worker's `turn_begin`/`reply`/`mark_handled`/`ack` over a private
  0600 unix socket, same-uid only, falling back to the local path on
  any problem). `bin/telegram.py net_probe` measures fresh vs pooled
  latency on the target machine. See `docs/performance-tuning.md`.
- `bench/` scripts (hook cost, wake latency under a simulated 5 s
  scheduler, claim path, recovery, delivery) and
  `docs/performance-tuning.md`.

### Fixed
- The poller now sends the 👀 reaction and the thinking draft
  concurrently (the draft lands one round trip sooner).
- The heartbeat is written without an fsync (it is rewritten every few
  seconds); the offset and inbox writes stay durable.
- The hook starts fewer Python interpreters per 5 s run (chat id and
  heartbeat staleness in one call; the new-message count comes from
  the scan via `--print-count`).

### Changed
- **Worker prompt split into a core plus on-demand sections
  (round 17).** `docs/worker-prompt.md` was one 52,943-byte
  file the worker read in full on every wake. It is now an
  18,063-byte core holding only what every wake needs (the
  payload shape, ack/handled discipline, the fast-lane and
  settings rules, the payload state-flags rule, the trust
  boundary, the reply flow, the command gate table, the
  Current-chat line, normal-message handling) plus a section
  index, and seven section files under
  `docs/worker-sections/` (chat-access, commands,
  confirmations, approvals, files-and-albums, media,
  formatting) that the worker reads in full only when the
  index's trigger for that file matches the current wake.
  No rule was dropped or reworded: every paragraph of the
  old file survives verbatim in the core or in exactly one
  section (eleven cross-reference pointers were re-aimed at
  the new homes, e.g. "the sections below" now names the
  chat-access section file), and the same-wake exception
  wording is intact at all three flag call sites — the
  State flags paragraph and the Current-chat line in the
  core, Forwarding and Rename in the chat-access section.
  Pinned by the prompt anchors (now checked against the
  core-plus-sections union, with an always-read subset
  checked against the core alone), new split tests (index
  completeness in both directions, per-file size caps, the
  core's size against the pre-split monolith), and two new
  mutation entries.

### Fixed
- **Split-prompt reachability gaps (round-17 review,
  B1–B4).** The round-17 split was faithful, but four
  wakes could not reach the section holding the rule they
  needed. (B1) A wake whose only signal was
  `rename_pending: true` never triggered the chat-access
  section: the core's index now names "`rename_pending`
  flag is true or absent" in the chat-access trigger, and
  the State flags paragraph says a `true` flag means read
  the chat-access section file. (B2) The minimal execution
  turn after `confirm_begin` did not know which section
  owns the action in the returned payload: the
  confirmations trigger now says to also read the owning
  section — commands for `note`, `progress`, `done`,
  `cancelreminder` and `remind`; chat-access for
  `chat_rename`. (B3) No trigger covered a returned
  handoff from a routed chat or a forwards-watcher cycle;
  both are now in the chat-access trigger. (B4) The
  escape-before-embedding rule applies to every send but
  lived only in the formatting section: the sentence now
  sits in the core ("Escape before you embed"), the
  formatting section keeps a pointer, and media.md names
  `--strip-urls` for photo, document and transcript
  replies. Smaller trigger/pointer fixes from the same
  review: the formatting trigger names `/chat`, `/search`
  and `/chats` entries; the commands trigger covers
  pagination (`ui:<id>:next`) and quiz-reveal
  (`ui:<id>:reveal`) callbacks; the `/chats` bullet in
  commands.md carries `--strip-urls`; Forwarding and
  Rename in chat-access.md point at "the State flags
  paragraph in the core". One deliberate doc-accuracy
  fix, not a behaviour change: the confirm-set list in
  confirmations.md now includes `remind`, matching the
  helper's `CONFIRM_COMMANDS`, which has always gated
  `/remind` through the confirm flow. All new triggers
  are pinned by split tests with anchors and mutation
  entries; the core is 19,015 bytes (caps: under 20,000
  and under 40% of the pre-split 52,943).
- **Mixed-wake flag staleness (round-13 review, B1).** The
  wake payload's `route_active` / `rename_pending` flags are
  values read once at scan time, but the worker prompts
  presented a `false` flag as settling its turn-start check
  outright. In a mixed wake — a `pick:<n>` or `rename:<n>`
  callback followed by a free typed message in the same wake,
  which happens when the owner taps and then types while the
  worker is busy — the worker's own `chat_route_set` or
  `chat_rename_pending_set` write lands before the typed
  message is handled, and the stale `false` flag then
  misroutes it: the message is answered locally instead of
  forwarded, or a typed new name is taken as chat and the
  pending record swallows the following message. Both worker
  prompts now state the rule explicitly: the flags describe
  the state at scan time only, and after any of
  `chat_route_set`, `chat_route_clear`,
  `chat_rename_pending_set` or `chat_rename_pending_clear`
  earlier in the same wake — or when a callback entry came
  before a free message in the same wake — the flags are
  ignored and the helper reads settle the check. The slim
  prompt's note now also says why both flags are always
  false on a slim wake (the scan's own eligibility check
  never stamps such a wake slim) and why they cannot go
  stale there. Pinned by prompt anchors, a mixed-wake test
  at prompt and scan level, and one mutation entry per
  prompt.
- **Current-chat line kept the unconditional flag rule
  (round-14 review, B1′).** The line `/menu` and `/status`
  print naming the current chat still said a present
  `false` `route_active` flag settles it as the Telegram
  default with no helper call, with no same-wake exception:
  in a mixed wake (`pick:2` callback, then a typed
  `/status`) the worker set the route for the callback and
  then reported "Telegram default" while messages already
  went to the picked chat. Only the report was wrong —
  nothing was misrouted — but the local unconditional
  sentence overrode the general rule. The line now carries
  the same exception: unless the same-wake exception in
  the State flags paragraph applies, in which case
  `chat_route_get` settles it. Both flag rules also now
  state the no-overlap premise they rest on (wakes arrive
  as turns in the single worker chat, and a turn does not
  start until the previous turn has ended). Pinned by
  prompt anchors and one mutation entry per statement.
- **Forwarding and Rename kept the unconditional flag rule
  (round-15 review, B2).** The same bug class as B1/B1′ at
  the two remaining call sites: the Forwarding paragraph
  said the payload's `route_active` flag settles whether a
  route is active, and the Rename paragraph said the
  payload's `rename_pending` flag settles whether a rename
  is pending — with no same-wake exception. In a mixed wake
  (a `pick:2` callback followed by a free message, or a
  `rename:<n>` callback followed by a typed name) the
  worker's own `chat_route_set` or
  `chat_rename_pending_set` write lands before the free
  message is handled, and the stale `false` flag then
  misroutes it: the message is answered locally instead of
  forwarded, or the typed name is taken as small talk while
  the pending rename record swallows a later message. Both
  sentences now carry the same-wake exception explicitly —
  unless the same-wake exception in the State flags
  paragraph applies, in which case the matching helper
  read settles the check. Pinned by prompt anchors and one
  mutation entry per sentence.

### Notes
- **`docs/hook-prompt.md` is a reference text only.** No
  install or update path applies it automatically: neither
  `setup.sh` nor `update.sh` reads it. When setting up or
  updating a bridge, the hook's prompt text must be applied
  to the live hook definition by hand (with the placeholders
  substituted); otherwise the running hook keeps whatever
  prompt it already has.

## [0.3.0] — 2026-12-04 (beta)

### Added
- **Groq fast lane (bridge-side, opt-in).** A new poller
  module (`poller/fast_lane.py`) can answer plain typed owner
  messages at claim time, before any wake: a small Groq model
  (settings `fast_lane_model_small`, default
  `openai/gpt-oss-20b`) triages each message — answering simple
  questions itself, escalating harder ones to the big model
  (`fast_lane_model_big`, default `openai/gpt-oss-120b`) via
  a `[[USE_BIG]]` control token, and escalating anything that
  needs memory, files, tools or an action to the normal wake
  via `[[ESCALATE]]`. Any Groq failure falls back silently to
  the wake path; a 429 parks the lane for an hour. Answered
  messages are marked handled and recorded in the inbox as
  `groq_lane` entries, so they are never woken or answered
  twice. The owner's new `/fast` control command (toggle, or
  `/fast on|off`) switches the lane; the flag lives in
  settings (default off) and both model ids are settings too,
  never hard-coded.
- **Chat access: enter an app chat from Telegram.** `/chats`
  is now a selectable, paginated button list of the owner's
  Muse chats (name, type label, status, last activity; the
  current chat is marked, the first row is the Telegram
  default). Tapping a chat routes the owner's later free
  messages — text, photo, file, voice, albums — to that
  chat's agent, and its replies are delivered back to
  Telegram as replies to the original messages. The
  bridge-side state is metadata only, in the mirror's
  flock + atomic-write pattern: `runtime/chat-routing.json`
  (the current route), `runtime/chat-forwards.json` (the
  forwards ledger — one open forward per destination chat,
  further messages queue, a watcher expires a forward after
  24 h and warns once at 30 min) and
  `runtime/chat-rename-pending.json`, all exposed to the
  worker through new `chat_route_*`, `chat_forward_*` and
  `chat_rename_*` helper subcommands. A route changes ONLY
  through a valid bound callback or a typed `/chats`
  command — never from message text, a caption, a forward, a
  transcript or a file — and slash/control commands always
  act on the bridge itself, never on the destination chat.
  While a route is active, neither fast lane is stamped or
  entered (the scan skips the slim stamp; the Groq lane's
  eligibility refuses), so a routed message always reaches
  the full worker for forwarding. Chats can be renamed from
  the list, but only through the bridge's existing
  preview/confirm gate, with name validation (empty,
  over-80-character and control-character names refused,
  never truncated) and an audit record of old and new names
  (`runtime/chat-renames.jsonl`). `/menu` and `/status` show
  the current chat. Routing grants nothing: a forwarded
  message is the owner's own text delivered to the agent of
  a chat the owner already has — no approval path is added
  or touched. WhatsApp chats are listed but stay view-only
  (no entry button) until the return-path spike passes.


### Changed
- **The fast lane is provider-agnostic.** The lane no
  longer assumes Groq: two new settings choose the provider
  — `fast_lane_api_base` (default
  `https://api.groq.com/openai/v1`) and
  `fast_lane_connection` (default `custom.groq`). The chat
  URL is built from the base, the credential surrogate is
  taken from the named connection, and the surrogate's
  allowed hosts are derived from the base URL's host, so any
  OpenAI-compatible provider can serve the lane with one API
  key and no code change. An unusable base or connection
  fails the lane's calls like any other provider error —
  the message falls back to the normal wake, never a silent
  call to the default provider. With the defaults untouched,
  behaviour is exactly as before.
- **The fast lane speaks with one voice, on the worker's
  surface (unification).** Lane answers used to arrive as
  bare plain messages in a generic assistant voice — no
  rich formatting, no thinking draft, and a tone that
  drifted between the two models (one played the persona,
  the other answered as a support bot that had never met
  the owner). Now: a shared style pack and a shared set of
  integrity rules are injected identically into both
  models' prompts (warm, short, informal; the generic
  clichés are banned by pattern and never quoted, so the
  models cannot parrot them); identity questions, jokes
  and meta-talk about the conversation always escalate to
  the agent, as does anything that would contradict the
  persona; the poller starts the claim ceremony (reaction,
  thinking draft, typing keeper, watchdog) the moment the
  lane engages, in parallel with the provider call; and
  the answer is delivered as a rich message finalizing
  that draft — or as an edit of the claim placeholder when
  the draft failed — with the plain HTML send kept as the
  fallback when the rich path fails. An escalation hands
  the message back with its ceremony already running, so
  the worker wakes into the same streaming draft the
  normal signal path would have started, just earlier.

### Fixed (round-10 follow-ups)
- **A tailed `USE_BIG` behind a preamble routes up.** The
  last leaking shape from round 10: `Sure! [[USE_BIG:
  complex]]` — the full-token regex wants the closing
  brackets right after the word, and the reduced letters
  do not start with `usebig` once a preamble stands in
  front. A bracket-anchored `use[\W_]*big` match anywhere
  in the (NFKC-normalised) reply now catches it.
- **The lookalike fold knows Cyrillic т and в.** The
  round-9 fold map missed the two commonest Cyrillic
  lookalikes of t and b, so `[[ESCALAТE]]` with a Cyrillic
  Т reduced to `escalaтe` and leaked. т→t and в→b are
  folded now, and the prefix cap is pinned by boundary
  tests at exactly 40 and 41 reduced letters.

### Fixed (round-8 review)
- **Mangled control tokens are still decisions (R8-2).**
  Round 7's anywhere-search caught the well-formed shapes,
  but models mangle tokens further — unclosed or
  bracketless, re-separated (`[[USE BIG]]`, `[[USE-BIG]]`,
  `[[USEBIG]]`), decorated, suffixed with a reason,
  fullwidth, zero-width-split, or HTML-escaped — and those
  were still delivered to the owner as answer text.
  Decision parsing now also reduces the reply to bare
  letters (entities unescaped, NFKC, case-folded,
  non-letters dropped): `escalate` anywhere in the reduced
  text escalates, and a reply that is nothing but `usebig`
  routes to the big model. An ordinary answer that merely
  uses the words "use" and "big" is untouched.
- **The persona neutrality check is a property, not a
  probe (R8-1).** The round-7 regression test probed for
  the owner's name and field built from fragments —
  obfuscation, not removal. The probes are gone; the
  shipped persona is pinned by SHA-256 digest instead, so
  any edit to it goes red until a human re-pins, and no
  form of the real strings exists in the repo. The local
  history of the fast-lane commits was squashed for the
  same reason, so no retained tree carries the old
  hard-coded persona.
- **A 429 restarts the failure streak.** `note_rate_limited`
  kept the consecutive-failure count, so one failure right
  after the hour-long cooldown could trip the breaker
  early; parking for a rate limit now resets the streak.

### Fixed (round-9 review)
- **A `USE_BIG` with a trailing reason routes up too.**
  Round 9 approved the lane but spotted the asymmetric
  tail: `[[ESCALATE: needs memory]]` was caught by the
  reduced-letters anywhere-match, while `[[USE BIG:
  complex]]`, `USE BIG\nbecause hard` and
  `[[USE_BIG_MODEL]]` still leaked to the owner, because
  the fallback accepted only a reply that was exactly
  `usebig`. A short reply whose reduced letters start with
  `usebig` now routes to the big model as well; a long
  genuine answer that merely opens with the words stays an
  answer.
- **Homoglyph tokens escalate.** A Cyrillic or Greek
  lookalike letter inside a token (`[[ESCАLATE]]` with a
  Cyrillic А) survived NFKC — it folds width, not script —
  so the reduced letters never spelled the token word.
  The reduction now folds the common Cyrillic/Greek
  lookalikes to Latin before matching; the answer path
  still sends the original text untouched.

### Fixed (round-7 review)
- **A `[[USE_BIG]]` from the big model no longer sends
  "None" (B1).** The tier loop handled only escalate and
  error after the big call, so a big-model `[[USE_BIG]]`
  fell through to the send with a `None` text and marked
  the turn handled — the message was lost. Any outcome that
  is not an answer with text now falls back to the wake.
- **Control tokens are decisions anywhere in a reply
  (B2).** Token detection was prefix-only, so a token after
  a preamble, or wrapped in backticks, bold or HTML, or
  lowercased, was sent to the owner as answer text while
  the message that needed the agent never woke it. A
  tolerant case-insensitive search now finds a token
  anywhere, `[[ESCALATE]]` wins when both appear, and a
  mangled single-bracket token escalates too.
- **The fast-lane persona carries no personal data (B3).**
  The shipped persona hard-coded the owner's real name and
  field of study in a public repo. The persona is now the
  `fast_lane_persona` setting with a deliberately neutral
  default; the owner's own wording is runtime config only.
- **The lane keeps the poller's progress promise (B4).**
  The synchronous lane could block the claim path for up to
  40 s per message with the heartbeat deadline untouched.
  The poller now passes a progress callback (refreshed
  before every Groq call) and one 25 s budget shared by the
  whole batch; past the budget the rest of the batch takes
  the normal path.
- **The fast-lane tests are hermetic (B5).** Eight tests
  silently depended on the host's Muse credential helpers
  and failed on any machine without them (CI included);
  the flag is now patched in the test setup.
- **Round-7 follow-ups.** Lane records are flagged
  `groq_lane`, not `fast_lane` (the scan's slim-wake stamp
  owns that name; pre-rename records are still read).
  Replies to earlier messages never enter the lane. A
  truncated Groq reply (`finish_reason: "length"`) falls
  back whole instead of sending a fragment. A failed
  handled-mark is logged instead of swallowed. `/fast`
  reads the current state through the poll loop's own
  config path. And a circuit breaker parks the lane for
  ten minutes after three consecutive Groq failures, so a
  stalled Groq cannot tax every message with a doomed call.

### Fixed (round-6 review)
- **The `reply` fallback keeps the rich send's flags.** The
  one plain-text fallback send in `reply` dropped the rich
  send's `protect_content` / `strip_urls` flags, so a
  protected, URL-stripped answer lost both protections
  exactly when it fell back; it carries them now. The worker
  prompt's relay rule also names the helper's known
  plain-text fallbacks (this one, plus `send_text`'s
  over-4096 stripped split and its entity-parse retry) as
  failure modes, noting mirror messages never reach the two
  send fallbacks because their fields are capped.
- **Prompt wording matches rich-everywhere.** Normal
  answers and the `/start` welcome are described as going
  through the rich path (the README table matches), and
  `approvals_format` output is sent with
  `send --parse-mode HTML` — never embedded in a rich
  message, which may collapse its line breaks.
- **Control replies and the stuck hint use the sanitized
  send path.** The poller's `_send_control_reply` and the
  stuck watchdog's hint called the Bot API directly,
  bypassing `send_text`'s sanitizing and its entity-parse
  plain-text retry (a raw `STUCK_HINT` override could break
  the hint's HTML parse and lose it). Both now go through
  `telegram.send_text`.

### Fixed (round-5 review)
- **A failed send's error body survives the re-raise.** The
  error body of a failed `sendMediaGroup` (and of
  `sendMessage`, `sendPhoto`, `sendDocument`, `sendVoice`
  and `editMessageText`) is a stream: reading it drained
  the original, so a caller that needed the body after the
  re-raise — the CLI's error printer — saw nothing. The
  body is now read only for 400s and the re-raise carries
  a rebuilt error whose body is still readable; non-400s
  are re-raised untouched. `http_retry_after` restores the
  429 body on the error as well.
- **A send threaded to a late album item honours the stop.**
  The item's key was never recorded (it arrived after the
  stop), so the entry check let it through. The check is
  now group-aware: the stop marker's `media_group_ids`
  suppress sends threaded to any item of the stopped group.
- **A /stop landing between the first attempt and the retry
  suppresses the retry.** The caption/dimensions retries in
  `send_album` and the caption retries in `send_photo`,
  `send_document` and `send_voice` now re-check the stop
  marker first; on a stopped turn the outbox file is kept,
  not deleted.
- **Multipart uploads stream from a scratch file.** The
  body still accumulated the whole group in RAM (up to the
  100 MB per-group cap) even though the file bytes were
  already read in 1 MiB chunks. Bodies now spool to a temp
  file (1 MiB in memory, larger ones on disk) with an
  explicit Content-Length, so an upload never holds more
  than one chunk in RAM.
- **The per-group cap comment says per-group.** The old cap
  comment (capital A) survived the case-sensitive wording
  check; it now reads "Per-group cap", and the wording test
  is case-insensitive.

### Fixed (round-4 review)
- **Album caption retries work again.** The error body of a
  failed `sendMediaGroup` is a stream: the dimensions check
  used to read it first, so the HTML-caption plain-text
  retry always saw an empty body and never fired. The body
  is now read once and both retry conditions test the cached
  text.
- **Several late album items are one update, not a second
  turn.** When two or more items of an album arrive in one
  scan after the primary was already woken, they no longer
  merge among themselves into a second album turn — they
  all attach to the pending primary and arrive in a single
  album-update wake.
- **No second stop notice for a late album sibling.** The
  stop-notice group claim now covers only keys the stop
  marker recorded, so a sibling that arrived after the stop
  cannot earn the helper a second notice for the same album.
- **Later album groups carry the reply, too.** A /stop
  landing between groups now suppresses the rest as well.
  Multipart uploads read files in 1 MiB chunks instead of
  holding a whole-file copy, the 100 MB limit is worded as
  a per-group cap everywhere, and test teardowns can no
  longer fail the suite on a flaky temp-dir cleanup.

### Fixed (round-3 review)
- **Files over 100 MB send again.** Album grouping is now
  by count AND total bytes (a group is 2-10 items and at
  most 100 MB — the single, per-send cap, which exists
  because the upload body is built in memory), and the
  default split part size is 32 MB so split parts always
  pack into valid groups. A `PHOTO_INVALID_DIMENSIONS`
  rejection now retries the group as documents instead of
  failing the album.
- **Late album items are no longer lost.** A redelivered
  primary keeps its recorded items when a sibling joins in
  the same scan, and a sibling arriving after the primary's
  wake is delivered to the worker as an album-update wake
  (`media_group_update`/`media_group_new_items`) instead of
  being silently attached and dropped. A sibling of a
  STOPPED album is never woken: the stop marker records
  media group ids and the scan skips the whole group.
- **Stop-notice claims are group-wide and never released
  by a non-owner.** Both sides claim a stopped album's
  whole group, so an album gets exactly one notice; a claim
  that itself failed is never "released" afterwards, and
  the placeholder delete in `edit_rich` is best-effort.
- **The sent-message registry is race-free.** Appends hold
  an flock and the trim rewrites atomically (temp file +
  rename); multipart upload bodies are no longer copied.

### Added
- **Albums (media groups) for multi-file answers.** New
  `send_album` helper command (Bot API `sendMediaGroup`, 2-10
  photo/document items, caption on the first item) and a
  `split_file` command that splits an over-cap file inside the
  bridge; the worker prompt now requires one album for the
  files of one answer and for split parts, with progress kept
  in a single editable status message. The scan also merges an
  inbound owner album into one wake entry
  (`media_group_items`/`media_group_keys`).
- **`delete_message` helper command**. The stuck watchdog
  calls the helper's `delete_message` function directly to
  delete its "still working" hint once the turn is handled
  instead of leaving it in the chat forever (best-effort: a
  failed delete is logged, and Telegram refuses deletes of
  messages older than 48 hours). The CLI form is confined to
  messages the bridge itself sent and recorded in
  `runtime/sent_messages.jsonl`, so it cannot delete the
  owner's own messages by id.

### Fixed
- **Mixed albums are no longer rejected by Telegram.** A
  media group must be homogeneous (documents only group with
  documents), so `send_album` now sends every item as a
  document whenever any item must travel as one; only an
  all-photo group goes as photos, and an image over the
  10 MB photo cap degrades to a document instead of failing
  the album.
- **The stop marker can no longer lose a stop.** stop.json
  has two writers (poller and helper); all of its
  read-modify-writes now run under an flock on
  `runtime/stop.lock`, and the one-stop-notice dedupe claims
  a key atomically under that lock before sending (releasing
  the claim when the send fails), closing the race that
  could un-cancel a turn or deliver two notices.
- **Inbound albums are one turn across scans too.** An album
  item arriving in a later scan attaches to the group's
  pending primary instead of waking alone; /stop on any one
  album item stops and handles the whole group; the poller
  spawns the typing keeper and stuck watchdog once per
  album, not once per item; and album siblings now leave
  pending when their primary is dropped (not only when it
  is handled).
- **Album and split hardening.** More than 10 files are
  sent as balanced album groups (6+5, never 10+1); a media
  group's total size is capped (100 MB) because the upload
  body is built in memory; captions over Telegram's 1024
  visible-character limit are refused before sending;
  `split_file` refuses part sizes under 1 MB, caps the part
  count, and removes stale parts before a re-split.
- **Exactly one stop notice per cancelled turn.** The poller
  and the delivery path used to each send "⏹ stopped" (1+N
  messages per stop); the stop marker now records which keys
  were already notified and both sides honour it. A stopped
  turn's placeholder is deleted when the notice already went
  out, instead of becoming a second copy.
- **Split plain-text answers are numbered.** When a plain
  send must be split, every chunk is prefixed "(i/n)" (the
  split reserves room for the prefix, so no chunk exceeds
  Telegram's limit).
- **update.sh rolls back on a failed test suite.** Parts of
  the bridge execute straight from the checkout (the scan on
  every hook tick, keeper/watchdog per turn, the helper per
  call), so the old "tests failed → poller not restarted → old
  version keeps running" behaviour was wrong: the new code was
  live either way. A failed suite now triggers an automatic
  `git reset --hard` to the pre-update commit.
- **update.sh restart is verified, never assumed.** The pid
  from `poller-state.json` is killed only after
  `/proc/<pid>/cmdline` proves it really runs `poller.py` (a
  stale pid can belong to an unrelated process); a poller that
  ignores SIGTERM fails the update loudly; and success is
  printed only after the poller heartbeat advances.
- **/stop could cancel nothing and still say "stopped".** The
  thinking placeholder is created asynchronously; /stop now
  falls back to the newest unhandled inbox turn when no
  placeholder exists yet, and sends a distinct
  nothing-to-stop notice when there is genuinely nothing to
  cancel.
- **The stop guard now covers every delivery path.**
  `send_text` (with `reply_to`), `send_photo`,
  `send_document`, `send_voice` and `voice_reply` all honour
  the stop marker, not just `reply`/`send_rich`/drafts.
- **The scan skips control commands itself.** A hook-driven
  scan can no longer wake /stop, /language or /version as a
  worker turn in the window before the poller marks them
  handled; stale control entries in pending are dropped.

## [0.2.0] — 2026-12-03 (beta)

### Added
- **Bot language system.** Every fixed string the bot sends
  (thinking status lines, the stop notice, command-menu
  descriptions, menu button labels, the stuck hint, and the
  `/language` / `/version` replies) now lives in locale files
  under `locales/`; Persian (`fa`) and English (`en`) ship
  complete. `setup.sh` asks for the language at install time
  and writes it to `runtime/config.json`; `/language [code]`
  shows or switches it at any moment (stored in
  `runtime/settings.json`, effective immediately, never
  blocked by locked mode). Missing keys fall back en → fa, and
  adding a language is just adding a locale file — Muse can
  generate one from `en.json` during install.
- **Owner stop controls:** `/stop` cancels the work in
  progress, `/stopall` cancels everything in progress and
  queued (poller stop marker, delivery suppression in the
  helper, scan guard; only the localized stop notice is
  delivered).
- **`/version`** reports the running bridge version (from the
  new `VERSION` file; also in `bridge_status`).
- **`update.sh`**: one-command updates — runtime backup to
  `backups/update-<timestamp>/`, `git pull --ff-only` (refuses
  loudly on a dirty tree or diverged history), the test suite
  as a gate, poller restart, and an old → new version report.

### Fixed
- The `/start` entry in the registered bot command menu now
  matches the plain-welcome behaviour.

### Tests
- 381 tests, all passing offline
  (`python3 tests/run_tests.py`), including the mutation
  harness (67 mutations).

## [0.1.0] — 2026-12-03 (beta)

First public beta. The bridge is feature-complete for a single
owner on Meta Muse (Linux) and has been running live against the
real Telegram API.

### Added
- Rich Messages flow (Bot API 10.1): the poller opens a live
  thinking draft with rotating status lines the moment a message
  is claimed; the worker streams the answer into the same draft
  and finalizes it as one rich message (headings, real tables,
  spoilers, math). A transport-level activity log coordinates the
  draft animator's keepalive, so long tasks never lose the
  preview.
- Fast lane for plain chat turns: scan-decided eligibility,
  `turn_begin` / `reply` helper calls, mandatory escalation to
  the full path for anything that needs tools or writes.
- Preview/confirm writes with single-use UI-state confirmations
  (`/remind`, `/note`, `/progress`, `/done`, `/cancelreminder`),
  locked mode (`/lock`, `/unlock`) and reply modes (`/mode`).
- Configurable thinking status lines via the `thinking_lines`
  key in `config.json` (Persian defaults; the project is
  Persian-first).
- Docs: threat-model section, prerequisites and "Requires Meta
  Muse" notes in both READMEs, `docs/connector-setup.md`,
  `SECURITY.md`, this changelog, and a demo image.

### Fixed
- Draft coordination races found in review: finalization is now
  scoped to the exact draft (`--draft-id`), a shared lock
  serializes rich sends against animator frames, the wake scan
  stamps `thinking_draft_id` by construction, and the activity
  log no longer stores message text (metadata only).
- Fast-lane edge cases: no fast lane when a fallback placeholder
  exists or in group chats, and the `fast_lane` stamp can no
  longer persist into `pending.json` or survive a redelivery.
- The poller pins `BRIDGE_DIR` to its resolved runtime dir, so
  the activity log and draft lock can never split across
  directories after a manual restart.
- `reply` reports `ok: false` (and exits non-zero) when nothing
  was delivered, instead of claiming success.

### Tests
- 339 tests, all passing offline (`python3 tests/run_tests.py`),
  including a mutation harness. The suite now runs with
  `BRIDGE_DIR` pointed at a temp directory, so test runs never
  touch a real bridge runtime.
