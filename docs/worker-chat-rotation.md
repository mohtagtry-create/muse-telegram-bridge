# Rotating the Telegram worker chat

The bridge hook (`telegram-bridge`) delivers its wakes to a dedicated
side chat ("Telegram worker") instead of the main chat, so a wake never
queues behind the main chat's long turns. That chat is a conversation
like any other: over weeks of wakes it accumulates history, and every
new turn there pays a growing context-prefill cost — the same cost that
made the main chat slow. Rotating to a fresh worker chat resets that
accumulated-history part to zero. (The fixed standing context and the
worker prompt are re-read on every turn either way; rotation does not
change those.)

Rotation is a manual, operator-run procedure — deliberately NOT
automated: creating a chat and repointing a live hook are both steps
where a human/agent should confirm the target before the switch.

## When to rotate

- The worker chat has accumulated a long history (rule of thumb: a few
  hundred wake turns), or
- measured wake→ack times have crept back up while the bridge
  transport (received → wake issued) is still fast, or
- roughly monthly, whichever comes first.

## Steps

1. **Create the new chat.** With the chat tools, create a fresh side
   chat named `Telegram worker` (fresh context, no fork). Note its
   `chat_id`.
2. **Repoint the hook.** Update the `telegram-bridge` hook definition
   so `delivery` is `[{"surface": "side_chat", "to": "<new chat_id>"}]`.
   Change nothing else: script, prompt (including the ack-first rule
   and the slim-prompt selection), poll interval and enabled state all
   stay as they are. (Via the hooks tools: `hooks.update` with only
   `id` and `delivery` set — an update preserves the enabled state.)
3. **Verify the definition.** Read the hook back (`hooks.view`) and
   confirm the delivery target is the new chat id and the hook is
   still enabled.
4. **Dry-run.** Run `hooks.dry_run` for `telegram-bridge`: the script
   must complete with a normal silent/wake decision and no error.
5. **Watch the first real wake.** On the owner's next Telegram
   message, check that the wake lands in the NEW chat (its first turn
   reads the worker prompt there) and that the reply reaches Telegram
   as usual. Measure wake→ack from `runtime/inbox.jsonl`
   (`received_at`) against `runtime/handled.txt.ack` and compare with
   the pre-rotation baseline.
6. **Retire the old chat.** Once the new chat has taken a wake
   successfully, archive the old worker chat (do not delete it — its
   history is the audit trail of past Telegram turns).

## Rollback

If anything looks wrong after step 2, repoint `delivery` back to the
previous chat id (or to `{"surface": "main"}`) with the same
`hooks.update` call and dry-run again. The bridge itself (poller,
inbox, runtime state) is untouched by rotation: no message is lost,
because pending/unhandled entries simply re-wake into whichever chat
the hook currently targets.
