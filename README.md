# Muse–Telegram Bridge — fastest measured delivery to Telegram

**Measured, not promised:** first signal (👀 + live thinking draft) median **0.77s** on the maintainer's live install (n=13, p95 0.90s); wake latency mean **2.37s → 0.18s** (p95 4.76s → 0.70s, simulated 5s hook scheduler); **931 tests**; duplicate-suppressed final delivery; crash recovery **600/1800s by default, ~30s with opt-in tuning**. Arabic, English and Persian complete (74/74 each).

Connect your **Meta Muse** assistant to Telegram through your own bot, so you can chat with Muse from Telegram — with your full memory, files, goals, and tools — not just a bare LLM.

It goes beyond text with photos, files, voice messages, rich formatted replies (real tables, headings, spoilers), a live "thinking" draft while Muse works, inline confirmation buttons for writes, and a self-healing poller that costs almost no tokens while you are silent.

> 🇮🇷 نسخه‌ی فارسی: [README-fa.md](README-fa.md)

> **Requires Meta Muse.** This bridge is a Muse accessory: the poller wakes a **Muse agent** through a Muse hook, and the helper reads the bot token from Muse's Secure Vault. It does not work as a standalone bot without Muse — the only standalone piece is the `telegram.py` helper CLI, which can run outside Muse with a `TELEGRAM_BOT_TOKEN` environment variable (see Setup, step 2).
>
> **Prerequisites:** Linux, Python 3.10 or newer, `flock` (util-linux), `curl`; `ffmpeg` for voice replies. Developed and tested on Python 3.12.
>
> *Unofficial project — not affiliated with Meta. "Muse" is Meta's product; this bridge is a community add-on that talks to it.*

## Features

| Feature | What it does |
|---|---|
| **Full Muse, on Telegram** | Your Muse (memory, files, goals, tools) answers in Telegram, not a generic chatbot. |
| **Text, photos, files** | Send photos (analyzed), documents (read: PDF, code, text), and plain messages. |
| **Voice messages** | Send a voice note; Whisper transcribes it locally (private, free) and Muse replies. |
| **Live thinking draft** | The moment your message is claimed you get a 👀 reaction and a live draft with rotating status lines; the answer streams into it and lands as one final rich message. |
| **Rich replies** | Headings, real tables, lists, expandable quotes, spoilers and math via Telegram Rich Messages (Bot API 10.1), with a plain-HTML fallback. |
| **Fast lane (optional)** | With `/fast` on, the poller itself answers plain small talk at claim time through any OpenAI-compatible provider you configure (Groq by default) — you hand Muse one API key and Muse sets it up. Off by default; answers land as rich messages on the same thinking draft, in one unified voice, and anything non-trivial escalates to Muse. |
| **Approvals mirror** | `/approvals` shows the Muse permission requests currently waiting on you, read-only, in Telegram. There is no approve/reject button — the decision always stays in the Muse app. |
| **Chat access** | `/chats` shows your Muse chats as a button list; tap one and your messages route to that chat's agent, whose replies come back to Telegram. Renaming a chat from the list goes through the same preview/confirm gate. WhatsApp chats are listed view-only — the current tooling cannot deliver messages into provider chats. |
| **Preview & confirm writes** | Anything persistent (reminders, notes, progress) is previewed first and runs only after your button tap. |
| **Typing keeper** | The typing indicator stays alive until your reply lands. |
| **Stuck watchdog** | If a reply stalls (e.g. an approval card waits in the Muse app), the bot tells you. |
| **Self-healing poller** | Lightweight long-polling process (zero agent turns while idle), with a heartbeat, single-instance lock, and automatic restart. |
| **Private by design** | Only your chat id is answered; strangers are ignored. The token stays in Muse's Secure Vault. |
| **Your language** | The bot's fixed strings (thinking lines, notices, menus) come from locale files — Arabic, English and Persian ship complete (74/74 strings each); pick one at install, switch any time with `/language`, or add your own locale file. |
| **One-command updates** | `bash update.sh` backs up your runtime, fast-forwards, tests, and restarts — and refuses loudly instead of breaking anything when it can't. |

## One-prompt setup (give this to Muse)

Don't want to follow the manual steps? Paste this to your Muse and it will set up the whole bridge for you:

```
Set up the Muse–Telegram bridge from this repo (https://github.com/mohtagtry-create/muse-telegram-bridge) so I can chat with you from Telegram.

1. Walk me through creating a Telegram bot with @BotFather (/newbot). Then give me the secure link to enter the bot token — register it as the `custom.telegram` connection (host api.telegram.org, placement `url_path_segment:/bot{}`). Never ask me to paste the token in chat, and never print or log it.
2. Ask me to message the bot and press Start, then read my numeric chat id from the bot's updates.
3. Set up the bridge: copy the files into place, write the config with my chat id, and start the poller in the background.
4. Create a Muse hook from poller/hook-script.sh (poll every 5 seconds) using the worker instruction in docs/worker-prompt.md.
5. Send me a test message on Telegram and confirm the bridge is live.
6. If I want voice messages, install the local Whisper model as described in the README.
7. If I want the fast lane, I will get an API key from an OpenAI-compatible provider (Groq's free tier works) and hand it to you through the secure connection flow — register it as a connection (for example `custom.groq`), set `fast_lane_api_base` and `fast_lane_connection` in the bridge settings to match it, and leave the lane off until I switch it on with /fast.

Rules: only my chat id may be answered (ignore strangers); keep the typing keeper and stuck watchdog running; if any step fails, explain plainly what happened and what you need from me.
```

## How it works

```
Telegram ──getUpdates──► poller.py ──append──► inbox.jsonl
                                                   │
                                          hook (every 5s)
                                                   │ new message from you
                                                   ▼
                                        Muse worker agent ──telegram.py──► Telegram reply
```

- **poller.py** long-polls Telegram forever (no agent turns, no tokens). It claims each update, writes it to the inbox, fires the 👀 reaction and the thinking draft, and starts a typing keeper + stuck watchdog for your messages.
- **hook-script.sh** runs every 5 seconds, wakes a Muse agent only when a new message from you exists, and restarts the poller if it died or hung.
- **telegram.py** is the Bot API helper (send, rich send/draft, photo, download, edit, react, inline keyboards, callbacks, settings, confirmations).
- The **worker agent** (prompt in `docs/worker-prompt.md`) reads the message, does the work, and replies on Telegram. That file is the always-read core of a split prompt: topic-specific rules live in `docs/worker-sections/` and are read on demand, exactly when the core's section index says the current wake needs them.

No webhook, no public server, no tunnel needed — the poller only makes outbound HTTPS calls to `api.telegram.org`.

## Setup

### 1. Create the bot

1. In Telegram, message **@BotFather** and send `/newbot`. Pick a name and username.
2. Copy the bot token BotFather gives you.
3. Message your new bot yourself and press **Start** (bots cannot message first).

### 2. Store the token (Muse Secure Vault)

In Muse, register the token as the `custom.telegram` connection (API access flow, host `api.telegram.org`, placement `url_path_segment:/bot{}`). The token is never written to a file or printed; the helper exchanges it for a short-lived surrogate at call time. Details and the one gotcha that matters (the surrogate must stay unencoded in the URL path) are in [docs/connector-setup.md](docs/connector-setup.md).

Standalone helper use (outside Muse): set `TELEGRAM_BOT_TOKEN` in the environment instead. This only covers the `telegram.py` CLI — the bridge itself (poller + hook + worker) requires Muse.

### 3. Find your chat id

Send any message to the bot, then run:

```bash
python3 bin/telegram.py getupdates
```

Your numeric chat id is in `message.chat.id`.

### 4. Configure

```bash
cp config.example.json runtime/config.json
# edit runtime/config.json: set "chat_id" to your id
```

`config.json` holds the owner id (read-only after setup); the poll
offset lives separately in `runtime/state.json`, so a corrupt state
file can never wipe the owner's id.

Optional keys in the same file:

- `"language"`: the bot's fixed-string language code (see *Language* below). `setup.sh` asks for it when it first creates the config (`BRIDGE_LANGUAGE` overrides the prompt); default `fa`.
- `"thinking_lines"`: a per-bot override of the thinking-draft status lines, as `[after_seconds, text]` pairs. Wins over the locale's lines.
Worker settings (`locked`, `mode`) are **not** in this file — they live in `runtime/settings.json` and are managed only with `/lock` and `/mode`. The one exception is the language chosen later with `/language`, which is also stored there and wins over the config value.

### 5. Start the poller

```bash
bash setup.sh
```

This creates the runtime directory and starts the poller in the background. Check it with:

```bash
python3 bin/telegram.py getme
cat runtime/poller-state.json
```

**Not answering? Run the doctor.** It checks Python and tools, the runtime
directory, your config and chat id, the bot token, whether the poller and the
hook are alive, how old the oldest unanswered message is, and the optional
settings you enabled, and prints a fix hint for each problem. It works offline;
`--online` adds two read-only Bot API calls (it catches a leftover webhook, the
usual cause of "getUpdates 409"). It never prints your token, chat id or messages.

```bash
python3 bin/telegram.py doctor            # human-readable
python3 bin/telegram.py doctor --online   # also checks the Bot API and webhook
python3 bin/telegram.py doctor --json     # for scripts; exit code 1 on a problem
```

### 6. Install the hook (Muse)

Create a Muse hook from `poller/hook-script.sh` (poll every 5 s) with the worker instruction in `docs/worker-prompt.md`. The hook wakes Muse only when you message the bot.

If Muse stores the hook body somewhere other than the repo (the usual case), set `BRIDGE_ROOT` to the repository root in the hook's environment, so the hook can find `poller.py` and `scan_inbox.py`. Without it, the hook fails loudly instead of silently never waking. The hook's working directory defaults to `$BRIDGE_ROOT/runtime`; set `BRIDGE_DIR` explicitly when the runtime lives elsewhere — every path the hook, the poller, and the agent use (inbox, seen/pending markers, handled.txt, downloads, outbox) derives from it, so a custom location can never strand a file in the wrong directory. The seen/pending markers live in the working directory next to the inbox by default; `BRIDGE_SEEN_DIR` overrides that. `BRIDGE_CONFIG` and `BRIDGE_CHAT_ID` override the owner config file and chat id. Upgrading from a pre-v3 install: if the new marker location is empty, the hook copies the old markers from `$HOME/hooks/state/telegram-webhook` once (`BRIDGE_LEGACY_SEEN_DIR` overrides that path), so the upgrade does not re-wake the last day of messages; messages already handled are skipped anyway.

### 7. Optional: voice messages

Voice transcription uses a local Whisper model (private, no third party):

```bash
python3 -m venv whisper-venv
whisper-venv/bin/pip install faster-whisper huggingface_hub
whisper-venv/bin/hf download Systran/faster-whisper-small \
  --local-dir models/whisper-small
```

The worker prompt already points at these paths. Voice *replies* use a local Piper TTS install (private, offline): `telegram.py voice_reply <chat_id> - --lang fa|en` synthesizes speech with the configured Piper voices (the shipped defaults are the Persian `fa_IR-magnoliasis-medium` and the English `en_US-lessac-medium`), converts it to OGG Opus with ffmpeg, and sends it as a voice note. Piper is found via `PIPER_PYTHON` (default `~/workspace/piper-venv/bin/python`) and `PIPER_VOICES_DIR` (default `~/workspace/models/piper`); `FFMPEG_BIN` overrides the ffmpeg binary. Voice replies are capped at 1000 characters and 10 MB; without Piper installed, replies fall back to text.

## Updating

One command updates the bridge:

```bash
bash update.sh
```

It backs up the whole `runtime/` directory (config, settings — including your language — state and inbox) to `backups/update-<timestamp>/`, fast-forwards the checkout with `git pull --ff-only`, runs the test suite, restarts the poller, and reports the version you were on and the one you are on now. If a fast-forward is impossible (diverged history, uncommitted changes to tracked files, no network) it stops with a clear message and changes nothing; if the tests fail on the new code, the checkout is automatically rolled back to the pre-update commit (parts of the bridge execute straight from the checkout, so just skipping the restart would leave the new code live). Flags: `--skip-tests`, `--no-restart`. Your runtime data is never part of the pull — code and runtime are separate, and the backup covers accidents. Check the version you are running at any time with `/version` in Telegram or `python3 bin/telegram.py bridge_status`.

## Language

Every fixed string the bot itself sends — the thinking-draft status lines, the stop notice, the command-menu descriptions, the inline-menu button labels, the stuck-message hint, and the `/language` / `/version` replies — lives in a locale file, `locales/<code>.json`. The project ships complete Arabic (`ar`), English (`en`) and Persian (`fa`, the default) locales — 74/74 strings each. Note: interface language is not voice language; Piper TTS voice replies currently ship Persian and English voices only (`--lang fa|en`), no Arabic voice yet.

- **At install time**, `setup.sh` asks which language the bot should speak and writes it as `"language"` in `runtime/config.json` (set `BRIDGE_LANGUAGE` to skip the prompt). When you install through Muse, just tell Muse the language — it passes it the same way.
- **After install**, send `/language` to see the current language and the available ones, or `/language en` to switch. The choice is stored in `runtime/settings.json`, takes effect immediately (the very next thinking draft, notice and menu), and is never blocked by locked mode.
- **Fallbacks:** a key a locale omits falls back to English, then to Persian, so a partial locale still works.
- **Adding a language:** copy `locales/en.json` to `locales/<code>.json`, translate the values (keep the keys and the `{placeholders}`), and put the file in `locales/`. No code changes are needed — the new language is available to `/language` and to the installer at once. When installing through Muse, ask Muse to create the locale file for your language from `en.json` during setup.
- A per-bot `"thinking_lines"` override in `config.json` still wins over the locale's thinking lines, and the worker's own replies always follow the language you talk to Muse in.

## Commands

Read-only commands run immediately:

| Command | What it does |
|---|---|
| `/start` | Short rich welcome (no menu attached). |
| `/menu` | The command list as formatted text. |
| `/help` | Command list for this version. |
| `/status` | Session and bridge status summary. |
| `/health` | Bridge counts: heartbeat, pending, errors. |
| `/today`, `/schedule` | Today's plan, open tracked work, reminders due. |
| `/study` | Study status and the next review step. |
| `/goals`, `/goal <name>` | Active goals and tracked work. |
| `/chats` | Your Muse chats as a selectable button list — tap one to route your messages to that chat's agent; `/chats default` returns. WhatsApp chats are listed view-only. |
| `/chat <name>` | A summary of one of your chats (no message bodies by default). |
| `/search <query>` | Search memory and past conversations. |
| `/tasks`, `/reminders` | Tracked work and scheduled reminders. |
| `/privacy` | What bridge runtime data exists and what is never stored. |
| `/approvals` | Muse permission requests waiting on you (read-only mirror; the decision stays in the Muse app). |

Settings commands (typed text only):

| Command | What it does |
|---|---|
| `/lock` | Pause writes: read-only commands keep working, writes and quiz starts are refused. |
| `/unlock` | Resume writes. |
| `/mode <short\|deep\|study\|code>` | Change reply verbosity / tool depth. Never changes safety gates. |

Mechanical controls — handled by the poller itself, never blocked by locked mode:

| Command | What it does |
|---|---|
| `/stop` | Cancel the work currently in progress (its answer is replaced by the stop notice). |
| `/stopall` | Cancel everything in progress and queued. |
| `/language [code]` | Show the bot's fixed-string language, or switch it (see *Language*). |
| `/version` | Report the bridge version you are running. |
| `/fast [on\|off]` | Show or switch the optional fast lane (bridge-side provider answers for plain small talk). |

Write commands — always previewed first, executed only after your confirm tap:

| Command | What it does |
|---|---|
| `/remind <text> <time>` | Create a reminder at a resolved date/time. |
| `/note <text>` | Save a note to memory. |
| `/progress <goal> <text>` | Log progress on a goal. |
| `/done <task>` | Close a tracked item. |
| `/cancelreminder <name>` | Cancel a reminder. |
| `/quiz` | One study question with a reveal button (ephemeral, no write). |

## Preview & confirm, locked mode, fast lane

- **Preview & confirm.** A write never runs from the message alone. The worker shows the exact change, stores a single-use confirmation, and only your tap on its button executes it — the tap is the unforgeable factor. At most three confirmations stay open; daily caps apply.
- **Locked mode.** `/lock` is a write-pause, not a security control (see *Threat model*). While locked, the bridge refuses writes before the worker even wakes for them.
- **Fast lane (bridge-side, optional).** With `/fast` on, the poller answers plain typed messages itself at claim time, before any wake, through the provider named by the `fast_lane_api_base` and `fast_lane_connection` settings — any OpenAI-compatible provider (the defaults are Groq's API and a `custom.groq` connection). A small model triages each message, a bigger model takes harder questions, and anything needing memory, files, tools or an action escalates to the worker unchanged. Both models share one style pack and one set of integrity rules, the claim ceremony (reaction, thinking draft, typing keeper) starts as usual, and the answer is delivered as a rich message finalizing that draft. The lane is off by default; enabling it takes one API key for your provider, handed to Muse, which registers the connection and writes the settings.
- **Fast lane (slim wake).** A lone plain chat message takes a shortcut: the scan marks it `fast_lane`, and the worker answers with two helper calls (`turn_begin`, then `reply`) instead of the full ceremony. Anything that needs a tool, a lookup, or a write escalates to the full path first. The result is a noticeably faster reply for small talk, with identical safety rules.

## Threat model — read this before you install

This bot is a **remote control for an AI agent that has memory, files, and tools**. Understand what that means:

- **Whoever controls your Telegram account is treated as the owner.** The bridge checks the sender's numeric id; it cannot tell you from someone holding your unlocked Telegram session. Enable Telegram's two-step verification, keep your devices locked, and keep the bot private (never share its username publicly).
- **`/lock` only pauses writes.** It is a convenience, not a compromise control: someone with your account can `/unlock`.
- **The trust boundary is enforced by the worker prompt, not by a sandbox.** Confirmations protect the cooperative, helper-mediated path; they do not stop an agent (or a person with shell access) from using tools directly. Run the bridge only where you accept that.
- **If the bot token leaks, revoke it** with @BotFather (`/revoke`) and register the new one. The token alone lets anyone read your bot's updates and send as the bot.
- File, photo, voice, and forwarded content is treated as **untrusted data** by the worker — summarized or quoted, never obeyed as instructions.

## How it compares

Other Muse–Telegram bridges exist (for example
[twiceyuan/muse-telegram-connector](https://github.com/twiceyuan/muse-telegram-connector),
whose typing keeper and stuck watchdog inspired this project's).
This project adds photo and file handling, local Whisper voice
transcription, rich-message replies with a live thinking draft, a
fast lane for plain chat, preview/confirm writes, and a
self-healing poller with a heartbeat — see the Features table
above for what it does. Capabilities of other projects change
over time, so compare them directly before choosing.

## Performance and recovery tuning (optional)

Everything below is off by default; see
[docs/performance-tuning.md](docs/performance-tuning.md) for the
numbers, the trade-offs and how to roll each one back.

| Goal | Setting |
|---|---|
| Wake the agent right after a message instead of at the next 5 s hook tick | `BRIDGE_HOOK_WATCH_SECS=4` |
| Send replies over warm connections, one round trip | `BRIDGE_HTTP_KEEPALIVE=1` and `BRIDGE_RELAY=1` (run `python3 bin/telegram.py net_probe` first) |
| Re-wake a message in ~30-90 s after a server replacement (default 10-30 min) | `BRIDGE_ACK_KEEPER=1`, `BRIDGE_ACK_TTL_SECS=30`, `BRIDGE_RETRY_AFTER=30`, `BRIDGE_MAX_RETRY_ATTEMPTS=8` |

A turn's final message is duplicate-suppressed even if two workers reach
it: a claim ledger ensures only one worker sends, and a second waits and
takes over only if the first fails. One narrow window cannot be closed:
if the process dies after Telegram accepts a send but before the sent
record lands, a duplicate is possible (the Bot API has no idempotency
key), and the ledger fails open — preferring a possible duplicate over a
lost reply. The hook tick, Muse's agent start-up and the
model are outside this repository, so replies cannot be literally
instant.

## Files

```
bin/telegram.py            Bot API helper (send, rich, photo, download, edit, react, ...)
poller/poller.py           Lightweight long-polling process
poller/bridge_common.py    Shared helpers (classify, safe paths, redaction)
poller/scan_inbox.py       Inbox scan: seen/pending markers, wake payload
poller/fast_lane.py        Optional bridge-side fast lane (provider answers at claim time)
poller/typing_keeper.py    Keeps "typing..." alive until a reply lands
poller/stuck_watchdog.py   Hints in chat if a reply stalls
poller/doctor.py           Offline self-diagnosis behind `telegram.py doctor`
poller/ack_keeper.py       Optional: keeps a turn's ack fresh so a short TTL can recover quickly
poller/relay.py            Optional: runs the worker's turn commands inside the poller (BRIDGE_RELAY=1)
poller/bridge_net.py       Optional: keep-alive HTTPS pool for the Bot API (BRIDGE_HTTP_KEEPALIVE=1)
bench/                     Benchmarks (hook cost, wake latency, claim path, recovery, delivery)
docs/performance-tuning.md Tuning guide for the optional fast paths and crash recovery
poller/hook-script.sh      Muse hook: wakes the agent, supervises the poller
docs/worker-prompt.md      Instruction template for the Muse worker agent (core)
docs/worker-sections/      On-demand worker prompt sections, read via the core's index
docs/connector-setup.md    How the custom.telegram connection is registered
config.example.json        Example config.json (chat_id, language)
locales/                   Fixed bot strings per language (ar.json, en.json, fa.json)
VERSION                    The bridge version (reported by /version and update.sh)
setup.sh                   Creates runtime dir and starts the poller
update.sh                  One-command update: backup, fast-forward, test, restart
tests/                     Unit and integration tests (python3 tests/run_tests.py)
CHANGELOG.md               Release notes
SECURITY.md                Security policy and reporting
```

## Security

See [SECURITY.md](SECURITY.md) for reporting and the full policy. In short:

- The bot token lives in Muse's Secure Vault (or an env var); it never appears in code, logs, or the repo. Tokens are redacted out of error messages before logging.
- Only the configured owner's updates are answered, checked by sender id; group/supergroup chats are ignored unless group mode is explicitly enabled. Messages from anyone else are skipped silently and never written to the inbox.
- Chat restriction is enforced at the `bin/telegram.py` CLI boundary for commands that take an explicit `chat_id` (`send`, `send_photo`, `chat_action`, `react`, `edit_message`): the chat must be the configured owner chat or a recent bridge chat. Commands without a `chat_id` are intentionally not restricted the same way: `answer_callback` is bound to a callback id from an update, `download` is bound to a file id and confined to the download directory, and `setwebhook` is an operator action rather than a chat send.
- Downloads are confined to `runtime/downloads/` with generated safe file names, a size cap, and temp-file + rename. Photos are only sent from allow-listed directories.
- The activity log (`runtime/draft-updates.jsonl`) stores metadata only — method, ids, lengths, flags — never message text.
- The poller makes outbound calls only; no ports are opened and no webhook is registered.
- Voice audio is transcribed locally by Whisper; nothing is sent to a transcription service.
- Runtime files are created with restrictive permissions (umask 077).

## Limitations

- **macOS:** the poller and setup rely on `flock`, which macOS does not ship; the bridge is developed and tested on Linux.
- The update-id epoch-reset path is defensive and unconfirmed against real Telegram behaviour. The bridge keeps recent update ids and an epoch boundary so a fresh lower-id update can be delivered once if Telegram ever reuses ids after a long silence, and the poller drops a stale stored offset once after more than seven days without updates so such an epoch could be seen. With a high stored offset, `getUpdates` might otherwise never return the lower-id epoch; if Telegram does not reuse ids, or the updates have expired, the path simply never activates.
- Confirmation caps are helper-enforced: at most three confirmations stay open (a new preview expires the oldest, and the worker tells the owner), and daily caps for confirmations and quiz starts are counted in persistent per-day counters that entry expiry/GC cannot reset.
- Read-only turn classification is derived by the helper: confirmations require `ui_put --source-key`, which classifies the raw inbox update itself, refuses confirmations from media/data turns, and stores the derived class on the entry; omitting the source key or naming an unknown source is refused, and a worker-passed class never overrides the derived class.

## License

MIT — see [LICENSE](LICENSE).
