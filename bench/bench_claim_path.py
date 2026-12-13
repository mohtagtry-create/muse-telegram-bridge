#!/usr/bin/env python3
"""Time until the owner sees the thinking draft after the poller claims
a message (signal_message), under a MODELLED Bot API latency.

Real threads and the real signal_message of the repo given as argv[1];
only the network is simulated: each Bot API call sleeps
CALL_RTTS * RTT (a fresh HTTPS request = TCP + TLS 1.3 + HTTP
= 3 round trips; DNS excluded). The numbers therefore scale with the
RTT you assume - measure your real RTT to api.telegram.org.

Usage: bench_claim_path.py REPO_DIR   (prints one JSON line)
"""
import json
import os
import sys
import tempfile
import threading
import time
from unittest import mock

repo = os.path.abspath(sys.argv[1])
sys.path.insert(0, os.path.join(repo, "poller"))
sys.path.insert(0, os.path.join(repo, "bin"))
import poller  # noqa: E402
import telegram  # noqa: E402

CALL_RTTS = 3
result = {"repo": os.path.basename(repo), "call_rtts": CALL_RTTS, "rows": []}
for rtt_ms in (30, 80, 150):
    done = {}

    def fake_call(method, params=None, timeout=30, finalizes=None):
        time.sleep(CALL_RTTS * rtt_ms / 1000.0)
        done[method] = time.monotonic()
        return {"ok": True, "result": {}}

    with tempfile.TemporaryDirectory() as rt, \
            mock.patch.object(telegram, "call", fake_call), \
            mock.patch.object(poller, "start_detached", return_value=None), \
            mock.patch.object(poller, "_animate_thinking",
                              lambda *a, **k: None):
        t0 = time.monotonic()
        poller.signal_message(12345, 7, rt, os.path.join(rt, "p.log"),
                              with_placeholder=True)
    result["rows"].append({
        "rtt_ms": rtt_ms,
        "draft_visible_ms": round((done["sendRichMessageDraft"] - t0) * 1000),
        "reaction_visible_ms": round((done["setMessageReaction"] - t0) * 1000),
    })
print(json.dumps(result))
