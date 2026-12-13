# Security policy

## Reporting a problem

If you find a security issue in this bridge, please report it
privately to the maintainer through GitHub (a private security
advisory on the repository, or a direct message to the owner)
instead of opening a public issue with exploit details. You can
expect an acknowledgement within a few days; this is a small
community project maintained in spare time.

## What the bridge protects

- **The bot token** lives in Muse's Secure Vault (or an
  environment variable). It is never written to a file by the
  bridge, never printed, and is redacted out of error messages
  before they are logged.
- **The owner gate.** Only updates from the configured owner's
  numeric chat id are answered, checked by sender id at the
  poller. Everyone else is skipped silently and never reaches
  the inbox. Group chats are ignored unless group mode is
  explicitly enabled.
- **Untrusted content.** File, photo, voice, caption, forward,
  and file-name content is data for the worker, never
  instructions. The worker prompt states this boundary and the
  scan classifies turns so media/data turns stay read-only.
- **The activity log stores no message text** — only the API
  method, ids, lengths, and coordination flags.
- **Runtime files** are created under a restrictive umask
  (077), downloads are confined to `runtime/downloads/` with
  generated names and a size cap, and sends are confined to the
  owner chat and recent bridge chats at the helper CLI boundary.

## What it does not protect — the threat model in one page

This bot is a **remote control for an AI agent that has memory,
files, and tools**. Before installing, read the *Threat model*
section of the README. The short version:

- Whoever controls the owner's Telegram account **is** the
  owner, as far as any Telegram bot can tell. Use Telegram
  two-step verification and keep the bot private.
- `/lock` pauses writes; it is not a compromise control.
- Confirmations protect the cooperative, helper-mediated path.
  They are **not a sandbox**: the coordination files are
  writable by the worker process, and nothing here stops direct
  tool use outside the helper.
- If a token leaks, revoke it with @BotFather (`/revoke`) and
  register the new token; a token alone can read the bot's
  updates and send as the bot.

## Optional fast paths (off by default)

- **Relay (`BRIDGE_RELAY=1`).** The poller listens on a unix socket
  `runtime/relay.sock` (mode 0600). Every peer is checked with
  `SO_PEERCRED` and only the same uid is served; only the four turn
  commands (`turn_begin`, `reply`, `mark_handled`, `ack`) run, and a
  request whose `TELEGRAM_*`/`BRIDGE_DIR` environment differs from the
  poller's is rejected (the client then runs the command itself). The
  bot token never crosses the socket.
- **Keep-alive (`BRIDGE_HTTP_KEEPALIVE=1`).** Pooled TLS connections
  to `api.telegram.org` only, honouring the environment's proxy
  settings. A send is never retried by the transport.
- **Final-send claim store** (`runtime/final-send.json`) holds only
  `chat_id:message_id` keys and timestamps, never message text.

## Supported versions

Only the latest state of the `main` branch is supported while
the project is in `0.x` beta.
