#!/usr/bin/env python3
"""Cost of one worker call (turn_begin) as a local process vs through the
in-poller relay, plus the modelled send time at several RTTs.

turn_begin needs no network, so its wall time is the pure process cost
(interpreter + imports + argparse) that the relay removes. The send model
adds network time: a fresh HTTPS call = 3 round trips (TCP + TLS 1.3 +
HTTP); a pooled warm connection = 1 round trip. Measure your real RTT
(and the real pooled/fresh gap) with `bin/telegram.py net_probe`.

Usage: bench_delivery.py REPO_DIR
"""
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time

repo = os.path.abspath(sys.argv[1])
sys.path.insert(0, os.path.join(repo, "poller"))
sys.path.insert(0, os.path.join(repo, "bin"))
import relay  # noqa: E402
import telegram  # noqa: E402

OWNER = 12345
rt = tempfile.mkdtemp()
cfg = os.path.join(rt, "config.json")
json.dump({"chat_id": OWNER}, open(cfg, "w"))
env = dict(os.environ, BRIDGE_DIR=rt, TELEGRAM_CONFIG_FILE=cfg,
           TELEGRAM_HANDLED_FILE=os.path.join(rt, "handled.txt"),
           TELEGRAM_ACK_FILE=os.path.join(rt, "handled.txt.ack"),
           TELEGRAM_SETTINGS_FILE=os.path.join(rt, "settings.json"))
os.environ.update({k: v for k, v in env.items() if k.startswith(
    ("BRIDGE_", "TELEGRAM_"))})
cli = [sys.executable, os.path.join(repo, "bin", "telegram.py"),
       "turn_begin", "%d:1" % OWNER]


def timed(relay_on, n=25):
    e = dict(env, BRIDGE_RELAY="1" if relay_on else "0")
    xs = []
    for _ in range(n):
        t0 = time.perf_counter()
        r = subprocess.run(cli, env=e, capture_output=True)
        assert r.returncode == 0, r.stderr
        xs.append((time.perf_counter() - t0) * 1000)
    xs.sort()
    return {"p50": round(xs[len(xs) // 2], 1),
            "p95": round(xs[int(len(xs) * 0.95) - 1], 1)}


local = timed(False)
server = relay.start(rt, telegram)
via = timed(True)
relay.stop(server, rt)
rows = []
for rtt in (30, 80, 150):
    rows.append({"rtt_ms": rtt,
                 "send_local_ms": round(local["p50"] + 3 * rtt),
                 "send_relay_keepalive_ms": round(via["p50"] + 1 * rtt)})
print(json.dumps({"turn_begin_local": local, "turn_begin_relay": via,
                  "send_model": rows}))
