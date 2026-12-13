# WhatsApp routing — operator notes (not read on wakes)

Status: the return-path spike has NOT passed (assumption per
Claude's T11 review, 2026-12-09). The live WhatsApp rule stays
in `docs/worker-sections/chat-access.md` — WhatsApp is view-only
for now, with NO entry button, and nothing is ever forwarded to
WhatsApp on a guess. This file holds only the guards that apply
once the spike has passed; do not load it into any wake prompt.

Once the spike has passed, routing to WhatsApp works like any
chat PLUS these guards:

1. Entering WhatsApp takes an extra confirmation step (a warning
   message with its own confirm button before `chat_route_set`).
2. The instruction template additionally states that the message
   arrived via Telegram.
3. Every forward status message repeats the destination's full
   name with the WhatsApp label.
