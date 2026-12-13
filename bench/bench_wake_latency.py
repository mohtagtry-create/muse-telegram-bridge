#!/usr/bin/env python3
"""Wake latency of the REAL hook-script.sh under a simulated Muse
scheduler that starts the hook every TICK seconds (fixed rate).

A message is appended to inbox.jsonl at a random instant (what the
poller does after getUpdates returns); the latency is the time until
the hook calls wake() for it. This isolates the "hook tick" term of
the end-to-end equation. It does NOT include Telegram network time,
Muse's agent start-up or the model.

Usage: bench_wake_latency.py REPO_DIR [WATCH_SECS] [DURATION_SECS] [TICK]
  WATCH_SECS=0 runs the original behaviour (env var ignored by old hooks).
Env BENCH_GAP="lo,hi" sets the spacing between messages (default 3,6).
Prints one JSON line with n, mean, p50, p95, p99, max (seconds).
"""
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time

REPO = os.path.abspath(sys.argv[1])
WATCH = sys.argv[2] if len(sys.argv) > 2 else "0"
DURATION = float(sys.argv[3]) if len(sys.argv) > 3 else 100.0
TICK = float(sys.argv[4]) if len(sys.argv) > 4 else 5.0
OWNER = 12345
# Spacing between injected messages, seconds (env BENCH_GAP="lo,hi").
# 3,6 = back-to-back chatter; 8,14 = a message after a quiet spell.
GAP_LO, GAP_HI = (float(x) for x in
                  os.environ.get("BENCH_GAP", "3,6").split(","))

FAKE_RUNTIME = '''
log() { :; }
silent() { :; }
wake() { printf '%s %s\\n' "$(date +%s.%N)" "$2" >> "$HOOK_WAKES"; }
'''
STUB_POLLER = '''
import fcntl, json, os, sys, time
args = sys.argv[1:]
rt = args[args.index('--runtime-dir') + 1]
lock = open(os.path.join(rt, 'poller.lock'), 'a')
fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
while True:
    with open(os.path.join(rt, 'poller-state.json'), 'w') as f:
        json.dump({'beat_at': time.time(), 'pid': os.getpid()}, f)
    time.sleep(1)
'''


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


def main():
    tmp = tempfile.mkdtemp()
    bridge = os.path.join(tmp, "bridge")
    shutil.copytree(REPO, bridge, ignore=shutil.ignore_patterns(
        "tests", "__pycache__", "runtime", ".git", "bench"))
    rt = os.path.join(bridge, "runtime")
    os.makedirs(rt)
    with open(os.path.join(bridge, "poller", "poller.py"), "w") as f:
        f.write(STUB_POLLER)
    with open(os.path.join(rt, "config.json"), "w") as f:
        json.dump({"chat_id": OWNER}, f)
    inbox = os.path.join(rt, "inbox.jsonl")
    open(inbox, "w").close()
    open(os.path.join(rt, "handled.txt"), "w").close()
    wakes = os.path.join(tmp, "wakes.log")
    fr = os.path.join(tmp, "runtime.sh")
    with open(fr, "w") as f:
        f.write(FAKE_RUNTIME)
    env = dict(os.environ, HATCH_HOOK_RUNTIME=fr, HOOK_WAKES=wakes,
               BRIDGE_DIR=rt, BRIDGE_ROOT=bridge, HOME=tmp,
               BRIDGE_HOOK_WATCH_SECS=str(WATCH))
    hook = os.path.join(bridge, "poller", "hook-script.sh")
    subprocess.run(["bash", hook], env=env, capture_output=True)  # start poller
    time.sleep(1.5)

    stop = threading.Event()
    procs = []

    def scheduler():
        nxt = time.monotonic()
        while not stop.is_set():
            procs.append(subprocess.Popen(
                ["bash", hook], env=env, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL))
            nxt += TICK
            stop.wait(max(0.0, nxt - time.monotonic()))

    rng = random.Random(20261211)
    injected = {}
    th = threading.Thread(target=scheduler, daemon=True)
    t_sched0 = time.time()
    th.start()
    t_end = time.monotonic() + DURATION
    uid = 0
    time.sleep(rng.uniform(0.5, 3.0))
    while time.monotonic() < t_end:
        uid += 1
        now = time.time()
        upd = {"update_id": uid, "received_at": now,
               "message": {"message_id": uid, "date": int(now),
                           "from": {"id": OWNER, "is_bot": False},
                           "chat": {"id": OWNER, "type": "private"},
                           "text": "bench %d" % uid}}
        injected[uid] = now
        with open(inbox, "a") as f:
            f.write(json.dumps(upd) + "\n")
        time.sleep(rng.uniform(GAP_LO, GAP_HI))
    time.sleep(TICK + 1.0)  # let the last wake land
    stop.set()
    for p in procs:
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()

    lat = {}
    with open(wakes) as f:
        for line in f:
            ts, _, payload = line.partition(" ")
            try:
                data = json.loads(payload)
            except ValueError:
                continue
            for m in data.get("new_messages", []):
                u = m.get("update_id")
                if u in injected and u not in lat:
                    lat[u] = float(ts) - injected[u]
    xs = list(lat.values())
    if os.environ.get("BENCH_VERBOSE"):
        for u in sorted(lat):
            print("uid=%d inject_phase=%.2f latency=%.2f" % (
                u, (injected[u] - t_sched0) % TICK, lat[u]), file=sys.stderr)
    try:
        with open(os.path.join(rt, "poller-state.json")) as f:
            os.kill(json.load(f)["pid"], 9)
    except Exception:  # noqa: BLE001
        pass
    shutil.rmtree(tmp, ignore_errors=True)
    out = {"repo": os.path.basename(REPO), "watch_secs": WATCH,
           "tick": TICK, "gap": [GAP_LO, GAP_HI], "injected": len(injected), "woken": len(xs)}
    if xs:
        out.update({"mean": round(sum(xs) / len(xs), 3),
                    "p50": round(pct(xs, 50), 3),
                    "p95": round(pct(xs, 95), 3),
                    "p99": round(pct(xs, 99), 3),
                    "max": round(max(xs), 3)})
    print(json.dumps(out))


if __name__ == "__main__":
    main()
