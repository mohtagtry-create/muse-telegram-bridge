#!/usr/bin/env python3
"""Keep a turn's ack fresh while the machine is alive.

The scan postpones a re-wake while an agent ack is fresh
(bridge_common.ACK_TTL_SECS, 30 minutes by default, tunable with
BRIDGE_ACK_TTL_SECS). A long default exists because the agent
cannot be asked to re-ack every minute. The price is slow crash
recovery: if the server is replaced right after `turn_begin`, the
message sits un-answered for the whole TTL.

This keeper removes the trade-off. It is started detached by
`turn_begin` / `ack` (only when BRIDGE_ACK_KEEPER=1) and re-acks the
key every few seconds until the key is handled or stopped, or a
time budget runs out. Run it together with a SHORT TTL (for
example BRIDGE_ACK_TTL_SECS=75): while the machine lives, the ack
never goes stale; when it dies the keeper dies with it, the ack
expires within the TTL, and the scan re-wakes the message at once.

Usage: ack_keeper.py [--runtime-dir DIR] [--ack-file F]
       [--handled-file F] [--interval 20] [--max-secs 1800] -- <key>

Best-effort and silent: never raises. One keeper per key (flock
singleton under <runtime>/locks). Imports only bridge_common, so
it starts in ~20 ms.
"""

import argparse
import os
import sys
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)
import bridge_common  # noqa: E402


def main(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="Telegram ack keeper")
    parser.add_argument("key", help="handled key, e.g. 123:456")
    parser.add_argument("--runtime-dir", default=None)
    parser.add_argument("--ack-file", default=None)
    parser.add_argument("--handled-file", default=None)
    parser.add_argument("--interval", type=float, default=20.0)
    parser.add_argument("--max-secs", type=float, default=1800.0)
    args = parser.parse_args(argv)

    runtime_dir = os.path.abspath(args.runtime_dir or SCRIPT_DIR)
    handled_path = args.handled_file or os.path.join(
        runtime_dir, "handled.txt")
    ack_path = args.ack_file or handled_path + ".ack"
    handled = bridge_common.HandledSet(handled_path)

    lock = bridge_common.acquire_singleton(
        os.path.join(runtime_dir, "locks"), "ack:" + args.key)
    if lock is None:
        return 0  # another keeper already runs for this key

    deadline = time.time() + args.max_secs
    while time.time() < deadline:
        try:
            if handled.contains(args.key) or bridge_common.is_key_stopped(
                    runtime_dir, args.key):
                return 0
            bridge_common.append_ack(ack_path, args.key)
        except Exception:  # noqa: BLE001 - keeper is best-effort
            pass
        end = time.time() + args.interval
        while time.time() < end:
            if handled.contains(args.key):
                return 0
            time.sleep(0.5)
    return 0


if __name__ == "__main__":
    sys.exit(main())
