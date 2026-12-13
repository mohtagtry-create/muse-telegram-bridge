#!/usr/bin/env python3
"""Re-wake delay after a server replacement, with a mocked clock.

Scenario A: the worker dies BEFORE it acks (no ack on file).
Scenario B: the worker acks (turn_begin) and then dies / the server is
            replaced; with the keeper the last ack is <= 20 s old.
Delay = seconds from the crash (A: from the wake; B: from the last ack)
until the scan hands the message out again. Add the hook tick (0-5 s)
and the agent start-up for the real figure.

Usage: bench_recovery.py REPO_DIR   (prints one JSON line)
"""
import json
import os
import sys
import tempfile
from unittest import mock

repo = os.path.abspath(sys.argv[1])
sys.path.insert(0, os.path.join(repo, "poller"))
import bridge_common  # noqa: E402
import scan_inbox  # noqa: E402

OWNER = 12345


def run(ttl, retry_after, ack_at=None):
    with tempfile.TemporaryDirectory() as d:
        clock = [1_800_000_000.0]
        t0 = clock[0]
        upd = {"update_id": 1, "received_at": t0 - 1,
               "message": {"message_id": 1, "date": int(t0 - 1),
                           "from": {"id": OWNER, "is_bot": False},
                           "chat": {"id": OWNER, "type": "private"},
                           "text": "hi"}}
        with open(os.path.join(d, "inbox.jsonl"), "w") as f:
            f.write(json.dumps(upd) + "\n")
        open(os.path.join(d, "handled.txt"), "w").close()
        ack = os.path.join(d, "handled.txt.ack")

        def scan_at(t):
            clock[0] = t
            with mock.patch("time.time", lambda: clock[0]), \
                    mock.patch.object(bridge_common, "ACK_TTL_SECS", ttl):
                p, _ = scan_inbox.scan(
                    os.path.join(d, "inbox.jsonl"),
                    os.path.join(d, "seen.json"),
                    os.path.join(d, "pending.json"),
                    os.path.join(d, "handled.txt"), OWNER, ack_path=ack,
                    settings_path=os.path.join(d, "settings.json"),
                    retry_after=retry_after)
            return p

        assert len(scan_at(t0)["new_messages"]) == 1
        base = t0
        if ack_at is not None:
            base = t0 + ack_at
            bridge_common.append_ack(ack, "%d:1" % OWNER, now=base)
        t = base
        while t < base + 5000:
            t += 1
            if scan_at(t)["new_messages"]:
                return round(t - base)
    return None


out = {"repo": os.path.basename(repo), "scenarios": {
    "A_crash_before_ack": {"retry_after_600": run(1800, 600),
                           "retry_after_90": run(75, 90),
                           "retry_after_30": run(30, 30)},
    "B_crash_after_ack": {"ack_ttl_1800": run(1800, 600, ack_at=2),
                          "ack_ttl_75_with_keeper": run(75, 90, ack_at=2),
                          "ack_ttl_30_with_keeper": run(30, 30, ack_at=2)},
}}
print(json.dumps(out))
