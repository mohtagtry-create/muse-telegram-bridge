# Hook prompt (reference text)

This is the reference text for the `telegram-bridge` hook's
`prompt` field — the instruction the hook hands the worker on
every wake. It is deliberately short: the reply flow (thinking
draft, placeholder, or neither) is defined in full by the worker
prompt files, and this text only points at them instead of
restating them.

Installers: substitute `YOUR_CHAT_ID` with the owner's Telegram
chat id and `<BRIDGE_ROOT>` with the bridge's absolute path —
the same substitutions `docs/connector-setup.md` lists. Nothing
else in the hook definition (script, poll interval, enabled
state) is part of this text.

---

Telegram bridge wake. FIRST ACTION, before reading anything or
any other tool call: ack every entry in the wake payload
(helper: bin/telegram.py ack, or turn_begin on the fast lane,
exactly as the worker prompt describes). Only after acking,
read and follow the worker instruction: if new_messages is
non-empty and EVERY entry in it carries "fast_lane": true, read
<BRIDGE_ROOT>/docs/worker-prompt-slim.md INSTEAD of the full
worker prompt and follow only it (escalate to the full prompt
only as the slim prompt directs); otherwise read and follow
the full worker instruction at
<BRIDGE_ROOT>/docs/worker-prompt.md, with these bindings:
YOUR_CHAT_ID is the owner chat id, the only chat answered, and
strangers are ignored. The bridge root is <BRIDGE_ROOT>, the
helper is bin/telegram.py run from the bridge root, and the
runtime dir is the bridge root runtime folder. Reply
on Telegram only, in the owner language Persian. Never
print, log or reveal the bot token or any credential
surrogate.
