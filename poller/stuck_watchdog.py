#!/usr/bin/env python3
"""Watch one Telegram message and hint in chat if handling stalls.

Started detached by the poller alongside typing_keeper.py whenever a
message from the owner is claimed. The agent handling the message can
stall for a long time, most confusingly when one of its tool calls is
waiting on a user approval prompt that only exists in the host app:
the agent's turn is frozen, so from the chat it looks like the bot
read the message, typed for a while, then vanished. This watchdog is
the out-of-band observer for exactly that case: it polls handled.txt,
and if the message is still unhandled after --threshold seconds it
posts ONE hint into the same chat (replying to the stalled message)
saying it is still being worked on and that an approval prompt in the
host app may be waiting. It then keeps watching and exits as soon as
the message is marked handled, or when --max-secs expires.

It deliberately does not claim to know WHY handling stalled. A
genuinely long task trips the same hint, so the wording stays
conditional. Pure script: no agent turn, no tokens.

Usage: stuck_watchdog.py <chat_id> <chat_id:message_id>
       [--threshold 300] [--interval 15] [--max-secs 7200]
       [--runtime-dir DIR]

Best-effort like typing_keeper.py: never raises, logs start/stop and
the hint to stuck_watchdog.log, and a second watchdog for the same
message exits at once (flock on a lock file under the runtime dir,
named by a hash of the key — no predictable /tmp pidfiles).

The hint cleanup is best-effort too, and deliberately documented
as such: once the turn is handled the watchdog deletes its hint
via the helper's delete_message, but the delete can still fail —
Telegram refuses deletes of messages older than 48 hours, the
API call can error, or this process can be killed first — and
then the hint simply stays in the chat. A failed delete is
logged, never retried forever and never fatal.

The handled.txt check is mtime-cached. The runtime dir is passed
explicitly (--runtime-dir) so the watchdog always watches the same
handled.txt the agent writes, wherever the scripts live. The hint
sets allow_sending_without_reply so a deleted original message
cannot fail the hint.
"""

import argparse
import os
import sys
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(SCRIPT_DIR, "..", "bin"))
sys.path.insert(0, SCRIPT_DIR)
import bridge_common  # noqa: E402
import telegram  # noqa: E402

HINT = os.environ.get("STUCK_HINT")


def hint_text(runtime_dir):
    """The stuck hint: the STUCK_HINT env override when set,
    else the active language's locale string (read when the
    hint is about to be sent, so it follows /language)."""
    if HINT:
        return HINT
    return bridge_common.get_string(
        "stuck_hint", runtime_dir=runtime_dir)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="Telegram stuck watchdog")
    parser.add_argument("chat_id")
    parser.add_argument("key", help="chat_id:message_id")
    parser.add_argument("--threshold", type=float, default=300.0)
    parser.add_argument("--interval", type=float, default=15.0)
    parser.add_argument("--max-secs", type=float, default=7200.0)
    parser.add_argument("--runtime-dir", default=None,
                        help="Runtime dir for handled.txt, logs, locks "
                             "(default: the script's directory)")
    args = parser.parse_args()

    try:
        message_id = int(args.key.split(":", 1)[1])
    except (IndexError, ValueError):
        return 2

    runtime_dir = os.path.abspath(args.runtime_dir or SCRIPT_DIR)
    handled = bridge_common.HandledSet(
        os.path.join(runtime_dir, "handled.txt"))
    log_path = os.path.join(runtime_dir, "stuck_watchdog.log")

    def log(msg):
        try:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%dT%H:%M:%S%z") + " " + msg + "\n")
        except OSError:
            pass

    lock = bridge_common.acquire_singleton(
        os.path.join(runtime_dir, "locks"), "stuck:" + args.key)
    if lock is None:
        log("skip %s watchdog already running" % args.key)
        return 0
    log("start %s chat=%s" % (args.key, args.chat_id))
    def delete_hint():
        """Best-effort hint cleanup through the helper's
        delete_message (the same function the CLI exposes):
        failures are logged, never raised (see the module
        docstring for why a hint can legitimately survive)."""
        if hint_message_id is None:
            return
        try:
            telegram.delete_message(args.chat_id, hint_message_id)
            log("hint deleted for %s" % args.key)
        except Exception as exc:  # noqa: BLE001 - best-effort
            log("hint delete failed for %s: %s" % (args.key, exc))

    deadline = time.time() + args.max_secs
    hint_at = time.time() + args.threshold
    hint_sent = False
    hint_message_id = None
    while time.time() < deadline:
        if handled.contains(args.key):
            # The turn finished: the hint has served its
            # purpose, so delete it instead of leaving a stale
            # "still working" message in the chat forever
            # (multi-message audit item 7).
            delete_hint()
            log("stop %s handled" % args.key)
            return 0
        if not hint_sent and time.time() >= hint_at:
            try:
                # Through the helper's send_text, not a bare
                # telegram.call (round-6 review suggestion 4):
                # the text is sanitized first and an
                # entity-parse rejection retries once as
                # stripped plain text, so a raw < or & in the
                # STUCK_HINT override can no longer break the
                # parse and lose the hint. The stop check is
                # skipped — the hint is the bridge's own
                # notice, not a turn answer.
                results = telegram.send_text(
                    args.chat_id, hint_text(runtime_dir),
                    reply_to=message_id, parse_mode="HTML",
                    skip_stop_check=True)
                sent = results[0].get("result") \
                    if results else None
                if isinstance(sent, dict) \
                        and isinstance(sent.get("message_id"), int):
                    hint_message_id = sent["message_id"]
                log("hint sent for %s" % args.key)
            except Exception as exc:  # noqa: BLE001 - watchdog is best-effort
                log("hint failed for %s: %s" % (args.key, exc))
            hint_sent = True
        time.sleep(args.interval)
    # Final check before giving up: a turn handled in the last
    # interval still gets its hint cleaned up, instead of the
    # cleanup depending on the loop happening to poll again.
    if hint_message_id is not None and handled.contains(args.key):
        delete_hint()
        log("stop %s handled" % args.key)
        return 0
    log("stop %s timeout %.0fs" % (args.key, args.max_secs))
    return 0


if __name__ == "__main__":
    sys.exit(main())
