# Performance and recovery tuning

Everything below is **opt-in**; with no variable set the bridge behaves
as before. The always-on changes (parallel claim signals, no-fsync
heartbeat, one fewer Python start per hook run, duplicate-suppressed final delivery)
need no configuration.

## Where the reply time goes

```
T_reply = T_net_in            Telegram -> poller          (network)
        + T_claim             inbox append + offset save  (this repo, ms)
        + T_tick              hook scheduler wait         (Muse, 0..5 s)
        + T_hook              scan + wake                 (this repo, ~0.1 s)
        + T_agent_start       Muse starts the agent       (Muse)
        + T_prompt + T_model  reading prompt + generation (Muse / model)
        + T_helper_calls      turn_begin, reply, ...      (this repo, ~90 ms each + network)
```

The owner sees the 👀 reaction and the thinking draft at
`T_net_in + T_claim + (one Bot API call)`, long before the answer.

`T_tick` is uniform on 0..5 s for a 5-second hook: mean 2.5 s,
p95 4.75 s, p99 4.95 s. It is the largest in-pipeline term and it is
owned by the Muse scheduler, not by this repository. The watch window
below is the only in-repo lever on it.

## Hook watch window (`BRIDGE_HOOK_WATCH_SECS`)

Default `0` (off). With e.g. `4`, an idle hook run stays alive for up
to 4 s, still holding the hook lock, and re-scans as soon as
`inbox.jsonl` changes (poll interval `BRIDGE_HOOK_WATCH_POLL`, default
`0.1` s, minimum `0.02`).

* Keep it **below the scheduler interval minus a margin** (4 for a 5 s
  hook). A run that is still going when the next tick fires makes that
  tick exit at the lock.
* The run still exits right after a wake, so a message arriving within
  one tick after a previous wake is not helped (same as today).
* Needs GNU `stat`; without it the window is skipped silently.
* Verified live inside Muse (maintainer install, 2026-12-13/14):
  8,713 hook runs at a 5 s tick with `BRIDGE_HOOK_WATCH_SECS=4`,
  median run 4.27 s, p95 4.30 s, 3 wakes, 2 failures, no overlap
  errors. Raw numbers: `bench/results/live-verification-2026-12-14.json`.
  On a new install still start with `3`, watch `hook.log`, then raise.
* Rollback: unset the variable.

## Crash recovery

Defaults: a woken message nobody acks is re-woken after **600 s**
(`DEFAULT_RETRY_AFTER`); once the worker acks (`turn_begin` / `ack`),
redelivery is postponed for **1800 s** (`ACK_TTL_SECS`). If the server
is replaced in between, the owner waits that long.

| Variable | Default | Effect |
|---|---|---|
| `BRIDGE_RETRY_AFTER` | 600 | First re-wake delay for an un-acked message (floor 15 s, doubles per attempt). Recommended: `90`. |
| `BRIDGE_ACK_TTL_SECS` | 1800 | How long an ack postpones redelivery (floor 30 s). Recommended: `75`, **only together with the keeper**. |
| `BRIDGE_MAX_RETRY_ATTEMPTS` | 4 | Re-wakes before a pending message is dropped (1..20). A short `BRIDGE_RETRY_AFTER` doubles per attempt, so 30 s x 4 attempts persists only ~7 minutes: pair `30` with `8` (~1.8 h). |
| `BRIDGE_ACK_KEEPER` | off | `1` starts `poller/ack_keeper.py` from `turn_begin`/`ack`: it re-acks every 20 s until the key is handled or stopped (max 30 min). |

Set them in the environment of the Muse hook (the hook exports its
environment to the worker). The keeper keeps a live worker from being
re-woken during a long turn; if the machine dies the keeper dies with it
and the ack expires within the TTL. It cannot detect an agent that died
while the machine is alive (the ack then lasts as before).

Measured with a mocked clock (`bench/bench_recovery.py`):

| Crash | Default | Tuned | Tightest |
|---|---|---|---|
| before the ack | 600 s | 90 s | 30 s (`BRIDGE_RETRY_AFTER=30`, `BRIDGE_MAX_RETRY_ATTEMPTS=8`) |
| after the ack (from the last ack) | 1800 s | 75 s | 30 s (`BRIDGE_ACK_TTL_SECS=30` + keeper; it re-acks every 10 s) |

The tightest column trades spurious re-wakes for speed: an agent that
needs more than 30 s to start gets woken twice. The duplicate-suppression claim
keeps that from producing a duplicate answer (the second worker waits
for the first and is then suppressed), it only wastes an agent run. If
you see double wakes in `hook.log`, move back to 60-90 s.

Add the hook tick and the agent start-up for the real figure.

## Fast delivery (opt-in): warm connections and the in-poller relay

Why a reply can still feel slow after the model is done: the worker's
`reply` is a NEW process (~90 ms of start-up) that opens a NEW TLS
connection (3 round trips: TCP + TLS + HTTP) before the message is
sent. Two switches remove most of that:

| Variable | Effect |
|---|---|
| `BRIDGE_HTTP_KEEPALIVE=1` | Pooled keep-alive connections to the Bot API inside long-lived processes (the poller). A send becomes 1 round trip. The poller pre-opens 2 connections the moment an owner message is claimed (in parallel with the hook tick and agent start) and keeps 2 warm for 10 minutes after the owner's last message. An idle quiet bridge makes no extra calls. |
| `BRIDGE_RELAY=1` | The poller executes the worker's `turn_begin`, `reply`, `mark_handled` and `ack` through a private unix socket (`runtime/relay.sock`, mode 0600, same-uid only) using the very same code path, so output, exit codes, duplicate-suppression claims and stop checks are identical. `bin/telegram.py` falls back to running locally whenever the socket is missing, rejects the request or does not answer. |

Set BOTH in the environment of the hook (the poller inherits it, the
worker reads it). Keep-alive alone helps only the poller's own calls;
the relay is what moves the worker's final send onto a warm connection.

**Before enabling keep-alive, run `python3 bin/telegram.py net_probe`
inside Muse.** It prints fresh vs pooled `getMe` latency from that
machine. Pooled should be clearly lower (about one round trip). It
honours `https_proxy`/`no_proxy` like urllib, but a Muse egress proxy
could not be exercised from the development sandbox. If `pooled_ms` is
not clearly below `fresh_ms`, leave keep-alive off; the relay still
saves the process start-up.

Safety of the pool: a connection is reused only if it was used less
than 20 s ago and is verifiably still open; a SEND is never retried by
the transport (only getUpdates/getMe/reaction/draft-style calls are, once,
on a dead reused connection).

Rollback: unset the two variables (the poller removes nothing else; a
leftover `relay.sock` is replaced at the next poller start).

## Duplicate-suppressed final delivery

Finalizing a turn's draft (`send_rich ... --draft-id`, and `reply`) now
takes a claim in `runtime/final-send.json` under a flock:

* second worker while the first is sending: it WAITS (it does not
  assume the turn is covered); when the first finishes it is suppressed
  (`sent`), when the first fails or its claim expires after 90 s the
  waiter sends, so a worker killed mid-send delays the answer by at most
  ~90 s and never loses it;
* second worker after the first delivered: suppressed (`sent`) and the
  key is marked handled;
* the first send fails: the claim is released so its own retry works;
* the claim store unusable: the send proceeds (a duplicate beats silence);
* an in-flight claim expires after 90 s, so a killed worker never blocks
  the retry.

Irreducible window: the process dies between Telegram accepting the send
and the `sent` record landing. The Bot API has no idempotency key.

## Benchmarks

`bench/` holds runnable scripts (`python3 bench/<script> REPO_DIR`):

* `bench_hook.py` - idle hook run cost vs inbox size;
* `bench_wake_latency.py` - hook-tick wake latency under a simulated
  5 s scheduler (`BENCH_GAP="lo,hi"` sets message spacing);
* `bench_claim_path.py` - time to the thinking draft under a modelled
  per-call latency (3 round trips per fresh HTTPS call);
* `bench_recovery.py` - re-wake delay after a crash, mocked clock;
* `bench_delivery.py` - worker-call process cost, local vs relay, and
  the modelled send time (3 round trips fresh vs 1 pooled).

All of them measure this repository's code only. They do not include
Telegram's network time, Muse's agent start-up or the model.
